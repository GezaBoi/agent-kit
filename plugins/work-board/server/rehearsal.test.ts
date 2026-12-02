import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdir, mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { delimiter, join } from "node:path";
import { test, type TestContext } from "node:test";
import { fileURLToPath } from "node:url";
import type { PluginRpcContract } from "@getpaseo/plugin";
import type { PluginServerContext } from "@getpaseo/plugin/server";
import type { input, output, ZodType } from "zod";
import contribute from "../index.server";
import {
  boardActionRpc,
  boardChatRpc,
  boardListRpc,
  boardPreviewRpc,
  boardRepository,
  boardShowRpc,
} from "../shared/board";

const kit = fileURLToPath(new URL("../../../", import.meta.url));
const parentLabel = "paseo.parent-agent-id";
const title = "Milestone 6 — staging rollout";
const question = "Should the rate limit apply per-IP or per-account?";

type Agent = {
  id: string;
  title: string;
  workspaceId: string;
  cwd: string;
  status: "closed" | "idle";
  archivedAt: string | null;
  labels: Record<string, string>;
};

async function fixture(t: TestContext) {
  const base = await realpath(await mkdtemp(join(tmpdir(), "work-board-rehearsal-")));
  const bin = join(base, "bin");
  await mkdir(bin);
  // CLI attribution may probe Paseo when creating an item. Keep that probe offline too.
  await writeFile(join(bin, "paseo"), "#!/bin/sh\nexit 99\n", { mode: 0o700 });
  const environment = {
    HOME: base,
    XDG_STATE_HOME: join(base, "state"),
    AGENT_KIT_CONFIG_HOME: join(base, "config"),
    AGENT_KIT_DATA_HOME: join(base, "data"),
    PASEO_HOME: join(base, "paseo"),
    PASEO_AGENT_ID: "",
    PYTHONDONTWRITEBYTECODE: "1",
    GIT_CONFIG_GLOBAL: "/dev/null",
    GIT_CONFIG_NOSYSTEM: "1",
    PATH: [bin, kit, process.env.PATH].join(delimiter),
  };
  const saved = new Map(Object.keys(environment).map((key) => [key, process.env[key]]));
  Object.assign(process.env, environment);
  t.after(async () => {
    for (const [key, value] of saved) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    await rm(base, { recursive: true, force: true });
  });

  function execute(command: string, cwd: string, ...args: string[]) {
    return execFileSync(command, args, { cwd, encoding: "utf8", timeout: 5000, stdio: ["ignore", "pipe", "pipe"] });
  }

  async function makeRepo(name: string) {
    const cwd = join(base, name);
    await mkdir(cwd);
    execute("git", cwd, "init", "-q");
    execute("git", cwd, "-c", "user.name=Test", "-c", "user.email=test@example.test",
      "commit", "-qm", "Fixture", "--allow-empty");
    return cwd;
  }

  const repo = await makeRepo("repo");
  const foreign = await makeRepo("foreign");
  const linked = join(base, "linked tree");
  execute("git", repo, "worktree", "add", "-qb", "feature", linked);
  function cli(cwd: string, ...args: string[]): unknown {
    return JSON.parse(execute(join(kit, "agent-kit"), cwd, "board", ...args, "--json"));
  }
  cli(linked, "add", title, "--deliverable", "work", "--owner", "lead");
  cli(repo, "ask", "work", question, "--id", "q-rate", "--by", "reviewer",
    "--choice", "Per-IP", "--choice", "Per-account");
  cli(foreign, "add", "Foreign item", "--deliverable", "work", "--owner", "foreign");
  const { repository_key: repositoryKey } = boardRepository.parse(cli(repo, "list"));
  const target = { scope: { kind: "workspace", workspaceId: "linked" } as const, repositoryKey, deliverable: "work" };

  const workspaces = new Map([
    ["linked", { id: "linked", projectId: "project", workspaceDirectory: linked, projectKind: "git" }],
    ["main", { id: "main", projectId: "project", workspaceDirectory: repo, projectKind: "git" }],
    ["foreign", { id: "foreign", projectId: "foreign", workspaceDirectory: foreign, projectKind: "git" }],
  ]);
  const agents = new Map<string, Agent>([
    ["lead", {
      id: "lead", title: "Lead-Sample-Milestone", workspaceId: "linked", cwd: linked,
      status: "closed", archivedAt: null, labels: { [parentLabel]: "parent", role: "Lead" },
    }],
    ["reviewer", {
      id: "reviewer", title: "Lead-Forum", workspaceId: "linked", cwd: linked,
      status: "closed", archivedAt: null, labels: {},
    }],
    ["parent", {
      id: "parent", title: "PO-project-b", workspaceId: "main", cwd: repo,
      status: "idle", archivedAt: null, labels: { role: "Orchestrator" },
    }],
    ["foreign", {
      id: "foreign", title: "Unrelated agent", workspaceId: "foreign", cwd: foreign,
      status: "idle", archivedAt: null, labels: {},
    }],
  ]);

  const messages: [string, string][] = [];
  const sendFailures = new Set<string>();
  const hooks = { onRefresh: (_id: string) => {} };
  const paseo = {
    agents: {
      list: async ({ filter }: { filter: { projectKeys: string[]; labels: Record<string, string> } }) => ({
        entries: [...agents.values()].filter((agent) => !agent.archivedAt
          && filter.projectKeys.includes(workspaces.get(agent.workspaceId)?.projectId ?? "")
          && Object.entries(filter.labels).every(([key, value]) => agent.labels[key] === value)
        ).map((agent) => ({ agent })),
        pageInfo: { hasMore: false },
      }),
      ref: (id: string) => ({
        address: { serverId: "fixture", agentId: id },
        refresh: async () => {
          hooks.onRefresh(id);
          const agent = agents.get(id);
          if (!agent) return null;
          return {
            agent,
            project: {
              projectKey: id === "foreign" ? "foreign" : "project",
              checkout: { isGit: true, worktreeRoot: agent.cwd, mainRepoRoot: id === "foreign" ? foreign : repo },
            },
          };
        },
        send: async (message: string) => {
          messages.push([id, message]);
          if (sendFailures.has(id)) throw new Error("Uncertain send acknowledgement");
        },
      }),
    },
    workspaces: { ref: (id: string) => ({ refresh: async () => workspaces.get(id) ?? null }) },
    projects: {
      list: async () => ({
        projects: [
          { projectId: "project", projectRootPath: repo, projectKind: "git" },
          { projectId: "foreign", projectRootPath: foreign, projectKind: "git" },
        ],
      }),
    },
  };
  type Handler = (value: unknown, context: { paseo: typeof paseo }) => unknown;
  const registered = new Map<string, Handler>();
  const stub = {
    handle(contract: { name: string }, handler: Handler) {
      registered.set(contract.name, handler);
    },
  };
  const cleanup = contribute(stub as unknown as PluginServerContext);
  t.after(cleanup);
  async function rpc<I extends ZodType, O extends ZodType>(
    contract: PluginRpcContract<I, O>, value: input<I>,
  ): Promise<output<O>> {
    const handler = registered.get(contract.name);
    assert.ok(handler);
    return contract.output.parse(await handler(contract.input.parse(value), { paseo }));
  }
  async function actionTarget() {
    const { item } = await rpc(boardShowRpc, target);
    return { ...target, revision: item.updated_at };
  }

  return { repo, linked, foreign, cli, agents, workspaces, messages, hooks, sendFailures, rpc, target, actionTarget };
}

test("scoped reads and exact answer, claim and resume sends", async (t) => {
  const f = await fixture(t);
  const global = await f.rpc(boardListRpc, { scope: { kind: "global" } });
  assert.equal(global.repositories.length, 2);
  assert.equal(global.repositories.find((row) => row.repository_key === f.target.repositoryKey)?.projectId, "project");
  const project = await f.rpc(boardListRpc, { scope: { kind: "project", projectId: "project" }, deliverable: "work" });
  const workspace = await f.rpc(boardListRpc, { scope: f.target.scope, deliverable: "work" });
  assert.equal(project.repositories[0].repository_key, workspace.repositories[0].repository_key);
  assert.equal(workspace.repositories[0].workspace_root, f.linked);
  assert.equal(project.repositories[0].items[0].derived.open_question_count, 1);

  const answer = { ...await f.actionTarget(), kind: "answer", questionId: "q-rate" } as const;
  const preview = await f.rpc(boardPreviewRpc, answer);
  assert.deepEqual(preview.recipients.map((row) => row.agentId), ["reviewer"]);
  assert.equal(f.messages.length, 0);
  const answered = await f.rpc(boardActionRpc, { ...answer, text: "Per-account" });
  assert.equal(answered.item.questions[0].answer?.by, "Casey");
  assert.deepEqual(answered.deliveries, [{ ...preview.recipients[0], status: "accepted" }]);
  assert.deepEqual(f.messages.splice(0), [
    ["reviewer", 'Board answer — work: "Should the rate limit apply per-IP or per-account?" → Casey: "Per-account". Resume from here.'],
  ]);

  const claim = { ...await f.actionTarget(), kind: "claim" } as const;
  const claimPreview = await f.rpc(boardPreviewRpc, claim);
  assert.deepEqual(claimPreview.recipients.map((row) => row.agentId), ["lead", "parent"]);
  const claimed = await f.rpc(boardActionRpc, { ...claim, note: "reviewing soak-test logs myself today" });
  assert.deepEqual(claimed.deliveries, claimPreview.recipients.map((row) => ({ ...row, status: "accepted" })));
  assert.deepEqual(f.messages.splice(0), [
    ["lead", 'Casey is handling "Milestone 6 — staging rollout" himself. Pause or work around it — don\'t ask again until he resumes it. Note: "reviewing soak-test logs myself today".'],
    ["parent", 'FYI — Casey claimed "Milestone 6 — staging rollout" directly (owner: Lead-Sample-Milestone). No action needed from you unless he asks.'],
  ]);
  const resumed = await f.rpc(boardActionRpc, { ...await f.actionTarget(), kind: "resume", note: "logs checked" });
  assert.equal(resumed.item.claim, null);
  assert.equal(resumed.item.activity[0].text, "Resumed work: logs checked");
  assert.deepEqual(f.messages.splice(0), [
    ["lead", 'Casey is done handling "Milestone 6 — staging rollout". Please resume. Note: "logs checked".'],
    ["parent", 'FYI — Casey finished handling "Milestone 6 — staging rollout" directly (owner: Lead-Sample-Milestone). No action needed from you unless he asks.'],
  ]);
  await assert.rejects(f.rpc(boardActionRpc, claim), /deliverable changed/);
  assert.equal(f.messages.length, 0);
});

test("archived owner follows persisted project placement and sends one message to the live orchestrator", async (t) => {
  const f = await fixture(t);
  f.agents.get("lead")!.archivedAt = "2026-01-01T00:00:00Z";
  f.workspaces.delete("linked");
  execFileSync("git", ["worktree", "remove", f.linked], { cwd: f.repo, stdio: "pipe" });
  const scope = { kind: "project", projectId: "project" } as const;
  assert.equal((await f.rpc(boardChatRpc, { ...f.target, scope, destination: { kind: "owner" } })).agentId, "parent");
  const { item } = await f.rpc(boardShowRpc, { ...f.target, scope });
  const claim = { ...f.target, scope, revision: item.updated_at, kind: "claim" } as const;
  const preview = await f.rpc(boardPreviewRpc, claim);
  assert.deepEqual(preview.recipients.map((row) => [row.kind, row.agentId]), [["primary", "parent"]]);
  const claimed = await f.rpc(boardActionRpc, claim);
  await f.rpc(boardActionRpc, { ...claim, kind: "resume", revision: claimed.item.updated_at });
  assert.deepEqual(f.messages, [
    ["parent", 'Casey is handling "Milestone 6 — staging rollout" himself. Pause or work around it — don\'t ask again until he resumes it.'],
    ["parent", 'Casey is done handling "Milestone 6 — staging rollout". Please resume.'],
  ]);
});

test("board chat resolves the owner, unassigned fallback and same-deliverable designer without sending", async (t) => {
  const f = await fixture(t);
  const owner = { kind: "owner" } as const;
  assert.equal((await f.rpc(boardChatRpc, { ...f.target, destination: owner })).agentId, "lead");
  f.cli(f.repo, "add", "Unassigned", "--deliverable", "unassigned");
  assert.equal((await f.rpc(boardChatRpc, { ...f.target, deliverable: "unassigned", destination: owner })).agentId, "parent");

  const directory = join(f.linked, "design");
  await mkdir(directory);
  await writeFile(join(directory, "canvas.json"), JSON.stringify({ slug: "work", artboards: ["Queue list"] }));
  const designer = { kind: "designer" } as const;
  await assert.rejects(f.rpc(boardChatRpc, { ...f.target, destination: designer }), /No unique Designer/);
  f.agents.get("reviewer")!.labels = { role: "Designer", deliverable: "work" };
  assert.equal((await f.rpc(boardChatRpc, { ...f.target, destination: designer })).agentId, "reviewer");
  assert.equal(f.messages.length, 0);
});

test("guards scope, exact agent identity, action fields and recipients before mutation", async (t) => {
  const f = await fixture(t);
  const answer = { ...await f.actionTarget(), kind: "answer", questionId: "q-rate", text: "Per-IP" } as const;
  const claim = { ...await f.actionTarget(), kind: "claim" } as const;
  const spoofed = { ...claim, cwd: f.foreign, argv: ["done"], by: "Spoofed", recipient: "foreign" };
  await assert.rejects(f.rpc(boardActionRpc, spoofed), /Unrecognized keys/);
  await assert.rejects(f.rpc(boardActionRpc, { ...claim, scope: { kind: "project", projectId: "foreign" } }), /does not belong/);
  await assert.rejects(f.rpc(boardActionRpc, { ...claim, scope: { kind: "workspace", workspaceId: "unknown" } }), /required/);
  await assert.rejects(f.rpc(boardActionRpc, { ...answer, text: "Neither" }), /recorded answers/);
  await assert.rejects(f.rpc(boardActionRpc, { ...claim, kind: "resume" }), /no claim/);

  const reviewer = f.agents.get("reviewer")!;
  f.agents.delete("reviewer");
  await assert.rejects(f.rpc(boardActionRpc, answer), /unavailable/);
  f.agents.set("reviewer", { ...reviewer, id: "reviewer-longer-id" });
  await assert.rejects(f.rpc(boardActionRpc, answer), /unavailable/);
  f.agents.set("reviewer", { ...reviewer, workspaceId: "foreign", cwd: f.foreign });
  await assert.rejects(f.rpc(boardActionRpc, answer), /outside this Paseo project/);
  f.workspaces.get("foreign")!.projectId = "project";
  await assert.rejects(f.rpc(boardActionRpc, answer), /outside this board repository/);
  f.agents.get("lead")!.labels["paseo.parent-server-id"] = "remote";
  await assert.rejects(f.rpc(boardActionRpc, claim), /different Paseo host/);
  assert.equal((await f.actionTarget()).revision, claim.revision);
  assert.equal(f.messages.length, 0);
});

test("locked CLI rejects an intervening write and a send failure is explicit and never replayed", async (t) => {
  const f = await fixture(t);
  const claim = { ...await f.actionTarget(), kind: "claim" } as const;
  f.hooks.onRefresh = (id) => {
    if (id === "parent") f.cli(f.repo, "log", "work", "--text", "Concurrent write");
  };
  await assert.rejects(f.rpc(boardActionRpc, claim), /could not be confirmed.*No messages were sent/);
  const intervened = await f.rpc(boardShowRpc, f.target);
  assert.equal(intervened.item.claim, null);
  assert.equal(intervened.item.activity[0].text, "Concurrent write");
  assert.equal(f.messages.length, 0);

  f.hooks.onRefresh = () => {};
  f.sendFailures.add("parent");
  const attempt = { ...claim, revision: intervened.item.updated_at, note: "--example" };
  const attempts = await Promise.allSettled([f.rpc(boardActionRpc, attempt), f.rpc(boardActionRpc, attempt)]);
  assert.equal(attempts.filter(({ status }) => status === "fulfilled").length, 1);
  const completed = attempts.find((result) => result.status === "fulfilled");
  assert.ok(completed);
  assert.equal(completed.value.item.claim?.note, "--example");
  assert.deepEqual(completed.value.deliveries.map((row) => [row.agentId, row.status]), [
    ["lead", "accepted"], ["parent", "unconfirmed"],
  ]);
  assert.deepEqual(f.messages.map(([id]) => id), ["lead", "parent"]);
  await assert.rejects(f.rpc(boardActionRpc, attempt), /deliverable changed/);
  assert.equal(f.messages.length, 2);
});
