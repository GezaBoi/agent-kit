import { createHash, randomBytes } from "node:crypto";
import { once } from "node:events";
import { createServer } from "node:http";
import { registerHooks } from "node:module";
import assert from "node:assert/strict";
import { execFile, execFileSync } from "node:child_process";
import { mkdir, mkdtemp, readFile, realpath, rename, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { delimiter, join } from "node:path";
import { test, type TestContext } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import type { PluginRpcContract, RpcInput } from "@getpaseo/plugin";
import type { PluginAgentCommandContext, PluginClientContext, PluginOpenScreenInput, PluginScreenProps, PluginWorkspaceCommandContext } from "@getpaseo/plugin/client";
import type { PluginServerContext } from "@getpaseo/plugin/server";
import { MutationObserver, QueryClient } from "@tanstack/react-query";
import type { input, output, ZodType } from "zod";
import { timelineQuestions } from "../shared/question-timeline";
import { submitOnModifiedEnter } from "../client/web-keyboard";
import { boardFileRpc } from "../shared/file-preview";
import { collectPages } from "../shared/pages";
import {
  answerFeedback, hasCurrentWork, laterRows, ownerQuestions, overdueThreads, overviewAnswerMutationKey, projectItems,
  questionKey, questionState, questionThreads, recentlyDone, visibleOwnerWait,
} from "../client/view-data";
import { boardPillLabel, canOpenAgentBoard, isOrchestrator, resolveAgentBoard } from "../client/scope";
import { registerBoardCommands } from "../client/commands";
import {
  mergeQueue, projectQueue, questionCopy, queueAttention, queueConnectionState, queueRequestCopy, queueSourceModel,
  queueToday, queueTurn, requestedApprovalCard,
} from "../client/queue-data";
import { linkedDesignReview, openDesignReview, reviewWorkspaceFromParams } from "../client/design-review";
import { liveCards } from "../client/live-questions";
import { messageIdentity } from "./answer-delivery";
import { BoardCli, runBoardProcess } from "./cli";
import { registerBoardHandlers } from "./handlers";
import contribute from "../index.server";
import {
  boardActionRpc,
  boardAttentionRpc,
  boardChatRpc,
  boardDiscussionRpc,
  boardGoalListRpc,
  boardItem,
  boardListRpc,
  goalRepository,
  boardPreviewRpc,
  boardQuestion,
  boardQueueActionRpc,
  boardRepository,
  boardShowRpc,
  boardMergeApprovalsRpc,
  boardMergeApproveRpc,
  mergeApprovalKey,
  type GoalRepository,
} from "../shared/board";

const kit = fileURLToPath(new URL("../../../", import.meta.url));
const parentLabel = "paseo.parent-agent-id";
const title = "Milestone 6 — staging rollout";
const question = "Should the rate limit apply per-IP or per-account?";

test("the plugin can read an older board CLI's question history without routing it", () => {
  const at = "2026-01-01T00:00:00Z";
  const legacy = { id: "q-old", text: question, choices: [], free_text_allowed: true,
    asked_by: "reviewer", asked_at: at, answer: null };
  assert.equal(boardQuestion.parse(legacy).state, "open");
  const answered = { ...legacy, answer: { text: "Per-IP", by: "Casey", at } };
  assert.equal(boardQuestion.parse(answered).state, "answered");
  assert.equal(boardQuestion.parse({ ...answered, resolution: { note: "Applied", at } }).state, "resolved");
});

test("Work Board retains a structured answer attribution", () => {
  const at = "2026-01-01T00:00:00Z";
  const by_identity = {
    kind: "agent", id: "example-agent", host: "example-host",
    on_behalf_of: { kind: "person", id: "example-person" },
  };
  const question = boardQuestion.parse({
    id: "q-old", text: "Approve?", choices: [], free_text_allowed: true,
    asked_by: "example-agent", asked_at: at,
    answer: { text: "Yes", by: "Example owner", at, by_identity },
  });
  assert.deepEqual(question.answer?.by_identity, by_identity);
});

test("Work Board preserves valid extensions and rejects credential-like keys at any depth", () => {
  const legacy = { id: "q-old", text: question, choices: [], free_text_allowed: true,
    asked_by: "example-agent", asked_at: "2026-01-01T00:00:00Z", answer: null };
  const ext = { "v2.example": [1, { enabled: true }, null], "x-alpha": { note: "Keep me" } };
  assert.deepEqual(boardQuestion.parse({ ...legacy, ext }).ext, ext);
  for (const invalid of [
    { untagged: true },
    { "v2.AccessToken": "placeholder" },
    { "x-alpha": [{ api_key: "placeholder" }] },
    { "x-alpha": { nest: { PassWord: "placeholder" } } },
  ]) {
    assert.equal(boardQuestion.safeParse({ ...legacy, ext: invalid }).success, false);
  }
});

test("the legacy question identity fallback only permits a missing agent ID", () => {
  const legacy = {
    id: "q-old", text: "Approve?", choices: [], free_text_allowed: true,
    asked_by: "example-agent", asked_at: "2026-01-01T00:00:00Z", answer: null,
  };
  assert.equal(boardQuestion.safeParse({ ...legacy, asker_identity: { kind: "agent", id: null } }).success, true);
  assert.equal(boardQuestion.safeParse({
    ...legacy, asker_identity: { kind: "agent", id: "example-agent", on_behalf_of: 42 },
  }).success, false);
});

test("the workspace command opens project goals and /board reveals the scoped agent panel", async () => {
  const opened: PluginOpenScreenInput[] = [];
  type Layout = ReturnType<PluginClientContext["workspaceLayout"]>;
  const layoutCalls: Parameters<Layout["open"]>[] = [];
  const workspace = { id: "current-workspace", projectKind: "git", projectId: "current-project" };
  const agent = { id: "orchestrator", labels: { role: "Main Orchestrator" } };
  const paseo = { agents: { ref: () => ({ address: { serverId: "current-host" } }) } };
  const openScreen = (input: PluginOpenScreenInput) => { opened.push(input); };
  let chatPane: string | null = "chat";
  let canSplit = true;
  const workspaceLayout = {
    open(...args: Parameters<Layout["open"]>) {
      layoutCalls.push(args);
      if (!canSplit && args[1]?.placement?.type === "split") throw new Error("Cannot split pane");
      return { tabId: "tab", paneId: chatPane };
    },
  };
  const capabilities = { workspace, paseo, openScreen, workspaceLayout };
  const handlers: Promise<void>[] = [];
  const client = {
    addCommandCenterItem: (command) => {
      assert.ok("context" in command);
      assert.equal(command.context, "workspace");
      handlers.push(Promise.resolve(command.onSelect({
        ...capabilities, context: "workspace",
      } as unknown as PluginWorkspaceCommandContext)));
      return () => {};
    },
    addSlashCommand: (command) => {
      assert.equal(command.context, "agent");
      assert.equal(command.name, "board");
      handlers.push((async () => {
        const submit = () => command.onSubmit({
          ...capabilities, context: "agent", agent, args: "",
        } as unknown as PluginAgentCommandContext & { args: string });
        await submit();
        canSplit = false;
        await submit();
        chatPane = null;
        await submit();
      })());
      return () => {};
    },
  } satisfies Pick<PluginClientContext, "addCommandCenterItem" | "addSlashCommand">;
  registerBoardCommands(client);
  await Promise.all(handlers);
  assert.deepEqual(opened, [{ screenId: "board-goal", params: { workspaceId: workspace.id } }]);
  const chat = { panelId: "paseo/agent", params: { agentId: agent.id } };
  const board = { panelId: "agent-board", params: { agentId: agent.id } };
  const split = { type: "split", paneId: "chat", side: "right", size: 0.38 };
  assert.deepEqual(layoutCalls, [
    [chat], [board, { placement: split }],
    [chat], [board, { placement: split }], [board],
    [chat], [board],
  ]);
});

test("an orchestrator gets a Board pill before and after a v2 board has deliverables", async (t) => {
  const f = await fixture(t);
  const scope = await resolveAgentBoard(
    f.paseo as unknown as PluginClientContext["paseo"], { role: "Main Orchestrator" }, "fixture", "project",
  );
  assert.ok(scope);
  assert.equal(boardPillLabel(scope), "Board");

  const empty = await f.makeRepo("empty");
  f.workspaces.set("empty", { id: "empty", projectId: "empty", projectKind: "git", workspaceDirectory: empty });
  f.cli(empty, "goal", "create", "Goals only", "--id", "goals-only");
  const read = async (workspaceId: string) => {
    const { repositories: [repo] } = await f.rpc(boardListRpc, { scope: { kind: "workspace", workspaceId } });
    return repo.items;
  };
  assert.deepEqual(await read("empty"), []);
  assert.equal(boardPillLabel(scope, await read("empty")), "Board");
  assert.equal(boardPillLabel(scope, await read("main")), "Board · 1");
});

test("global goals batch checkout validation and use no per-goal Paseo reads", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "goal", "create", "Another goal", "--id", "another-goal");
  f.cli(f.repo, "goal", "create", "One more goal", "--id", "one-more-goal");
  const calls = { projects: 0, workspacePages: 0 };
  f.hooks.onRefresh = () => assert.fail("Goal projection refreshed an agent");
  f.hooks.onAgentList = () => assert.fail("Goal projection listed agents");
  f.hooks.onProjectList = () => { calls.projects++; };
  f.hooks.onWorkspaceList = () => { calls.workspacePages++; };
  const { repositories } = await f.rpc(boardGoalListRpc, { scope: { kind: "global" } });
  const local = repositories.find((row) => row.repository_key === f.target.repositoryKey);
  assert.equal(local?.projectId, "project");
  assert.equal(local?.goals.length, 3);
  assert.deepEqual(calls, { projects: 1, workspacePages: 2 });
  const argv = (await readFile(f.argvLog, "utf8")).split("\0").filter(Boolean);
  assert.equal(argv.filter((arg) => arg === "identity").length, 0);
});

test("a CLI ask routed directly to the owner counts on the project board and goal card", async (t) => {
  const { goalOverview } = await import("../client/goal-data");
  const f = await fixture(t);
  f.cli(f.repo, "goal", "create", "Release", "--id", "release");
  f.cli(f.repo, "goal", "attach", "release", "work");
  f.cli(f.repo, "start", "work", "--next", "Prepare the release");
  f.cli(f.repo, "ask", "work", "Should we ship the release?", "--id", "q-release", "--by", "reviewer",
    "--headline", "Ship the release?", "--choice", "Ship", "--choice", "Wait",
    "--recommend-choice", "1", "--choice-consequence", "1=Publish the candidate", "--with-owner");

  const scope = { kind: "project", projectId: "project" } as const;
  const load = async () => {
    const { repositories } = await f.rpc(boardGoalListRpc, { scope, sidebar: true });
    const project = goalOverview(repositories, Date.now());
    const row = project.groups.flatMap(({ rows }) => rows).find(({ goal }) => goal.id === "release")!;
    return { project, row };
  };
  const { project, row } = await load();
  const [item] = row.goal.deliverables;
  assert.equal(item.status, "in_progress");
  assert.equal(item.owner_wait, null);
  assert.deepEqual(project.waiting.map(({ question }) => question?.id), ["q-release"]);
  assert.deepEqual(row.asks.map(({ question }) => question?.id), ["q-release"]);
  assert.deepEqual(item.questions.map(({ id, state }) => [id, state]), [
    ["q-rate", "open"], ["q-release", "with_owner"],
  ]);

  f.cli(f.repo, "answer", "work", "q-release", "--text", "Ship", "--by", "Casey");
  const answered = await load();
  assert.equal(answered.project.waiting.length, 0);
  assert.equal(answered.row.asks.length, 0);
});

test("goal progress uses linked deliverables and routes each design wait once", async (t) => {
  const { goalAsks, goalProgress, goalStatusLabel, readyToClose } = await import("../client/goal-data");
  const { deliverableProgress } = await import("../client/deliverable-data");
  const f = await fixture(t);
  const load = async () => {
    const { repositories: [repo] } = await f.rpc(boardGoalListRpc, { scope: f.target.scope });
    const goal = repo.goals.find(({ id }) => id === "release")!;
    return { goal, asks: goalAsks(repo, goal, Date.now()) };
  };
  assert.throws(() => f.cli(f.repo, "goal", "create", "Blank", "--about", "\uFEFF"), /expected nonempty text/);
  f.cli(f.repo, "goal", "create", "Release", "--id", "release", "--about", "\uFEFF One supported setup path");
  f.cli(f.repo, "goal", "attach", "release", "work");
  f.cli(f.repo, "goal", "step", "add", "release", "Review the design", "--deliverable", "work");
  f.cli(f.repo, "waiting", "work", "--reason", "Choose the rate limit", "--question", "q-rate");
  const ordinary = await load();
  assert.deepEqual(ordinary.asks.map(({ question }) => question?.id), ["q-rate"]);
  assert.equal(goalProgress(ordinary.goal, ordinary.asks).groups[0].state, "Needs you");
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "waiting", "work", "--reason", "Review design", "--question", "q-rate",
    "--design-url", "http://127.0.0.1:8401/preview", "--design-workspace", "main");
  f.cli(f.repo, "add", "Build the guide", "--deliverable", "guide", "--goal-id", "release", "--about", "Explain setup");
  f.cli(f.repo, "goal", "step", "add", "release", "Write the guide", "--deliverable", "guide");
  f.cli(f.repo, "start", "guide", "--next", "Draft the first example");
  f.cli(f.repo, "goal", "step", "add", "release", "Announce the change");
  const { goal, asks } = await load();
  assert.deepEqual(goal.about, ["One supported setup path"]);
  assert.deepEqual(asks.map(({ question }) => question?.id), ["q-rate"]);
  assert.deepEqual(goalProgress(goal, asks).groups.map(({ state, steps }) =>
    [state, steps.map(({ step }) => step.text)]), [
    ["Needs you", ["Review the design"]],
    ["Needs an owner", ["Write the guide"]],
    ["Not started", ["Announce the change"]],
  ]);
  assert.equal(readyToClose(goal), false);
  f.cli(f.repo, "answer", "work", "q-rate", "--text", "Per-IP");
  const answered = await load();
  assert.equal(answered.asks.length, 0);
  assert.notEqual(goalStatusLabel(answered.goal), "Needs you");
  assert.notEqual(deliverableProgress(answered.goal.deliverables.find(({ deliverable }) => deliverable === "work")!).label, "Needs you");
  assert.ok(goalProgress(answered.goal, answered.asks).groups.every(({ state }) => state !== "Needs you"));
  f.cli(f.repo, "done", "work");
  f.cli(f.repo, "done", "guide");
  f.cli(f.repo, "goal", "park", "release", "--reason", "After the next release");
  f.cli(f.repo, "goal", "step", "complete", "release", goal.steps[2].id);
  const completed = await load();
  assert.equal(completed.asks.length, 0);
  assert.equal(goalProgress(completed.goal).done, 3);
  assert.equal(goalStatusLabel(completed.goal), "Parked");
  f.cli(f.repo, "goal", "done", "release", "--as-owner");
  assert.equal(goalStatusLabel((await load()).goal), "Closed");
});

test("goal review uses the verified repository, returns the owner closure and can undo it", async (t) => {
  const { boardGoalReviewRpc } = await import("../shared/board");
  const f = await fixture(t);
  f.cli(f.repo, "goal", "create", "Release", "--id", "release", "--step", "Confirm outcome");
  const board = await BoardCli.forRequest();
  const goal = (await board.goals(f.repo)).goals.find(({ id }) => id === "release")!;
  f.cli(f.repo, "goal", "step", "complete", goal.id, goal.steps[0].id);
  const ready = (await board.goals(f.repo)).goals.find(({ id }) => id === goal.id)!;
  const input = { scope: f.target.scope, repositoryKey: f.target.repositoryKey, goalId: goal.id,
    revision: ready.updated_at, stateAt: ready.ready_to_close_at! };
  await assert.rejects(() => f.rpc(boardGoalReviewRpc, { ...input, repositoryKey: "a".repeat(64), kind: "close" }),
    /does not belong/);
  const closed = (await f.rpc(boardGoalReviewRpc, { ...input, kind: "close" })).goal;
  assert.equal(closed.closure?.role, "owner");
  assert.equal(closed.closure?.by, "Casey");
  const reason = "The second team will verify the outcome before closure. ".repeat(2).trim();
  const priorArgs = (await readFile(f.argvLog, "utf8")).length;
  const reopened = (await f.rpc(boardGoalReviewRpc, { ...input, kind: "reopen", reason,
    revision: closed.updated_at, stateAt: closed.closure!.at })).goal;
  assert.equal(reopened.closure, null);
  assert.equal(reopened.prior_closures[0].reopened?.reason, reason);
  const args = (await readFile(f.argvLog, "utf8")).slice(priorArgs);
  assert.ok(args.split("\0").includes("--payload-stdin"));
  assert.ok(!args.includes(reason));
});

test("goal dependency views and milestone summary follow the recorded work", async (t) => {
  const { dependencyGraph } = await import("../client/dependency-graph");
  const { goalMilestoneSummary, goalStatusLabel } = await import("../client/goal-data");
  const f = await fixture(t);
  f.cli(f.repo, "goal", "create", "Release", "--id", "release");
  f.cli(f.repo, "goal", "attach", "release", "work");
  f.cli(f.repo, "goal", "step", "add", "release", "Ship the package", "--deliverable", "work");
  f.cli(f.repo, "add", "Collect feedback", "--deliverable", "review", "--goal-id", "release");
  f.cli(f.repo, "add", "Write notes", "--deliverable", "notes", "--goal-id", "release");
  f.cli(f.repo, "start-after", "work", "--item", "review");
  f.cli(f.repo, "waiting", "review", "--waiting-on", "Vendor", "--check-in", "30d", "--reason", "Collect feedback");
  const { repositories: [repo] } = await f.rpc(boardGoalListRpc, { scope: f.target.scope });
  const goal = repo.goals.find(({ id }) => id === "release")!;
  const now = Date.now();
  const path = dependencyGraph(goal, repo.goals, "path", now);
  assert.match(goalMilestoneSummary(path)!, /What holds up Ship the package · Vendor · check-in/);
  assert.doesNotMatch(goalStatusLabel(goal, true, path), /Idle/);
  assert.deepEqual(path.columns.map(([depth, nodes]) => [depth, nodes.map(({ key }) => key)]), [
    [0, ["item/review"]], [1, ["item/work"]],
  ]);
  assert.equal(path.longestRecordedChain, 2);
  const map = dependencyGraph(goal, repo.goals, "map", now);
  assert.ok(map.columns[0][1].some(({ key }) => key === "item/notes"));
  assert.equal(map.path.has("item/notes"), false);
});

test("typed wait details stay with their own blocker in a mixed list", async (t) => {
  const { deliverableProgress } = await import("../client/deliverable-data");
  const f = await fixture(t);
  f.cli(f.repo, "block", "work", "--wait-kind", "ci", "--reason", "Verify the build");
  f.cli(f.repo, "block", "work", "--reason", "Unrelated blocker");
  const { item } = await f.rpc(boardShowRpc, f.target);
  const progress = deliverableProgress(item);
  assert.equal(progress.label, "Waiting on CI");
  assert.equal(progress.reason?.text, "Verify the build");
});

test("deliverable summaries derive milestones, unblockers and verified agent work", async (t) => {
  const { deliverableAbout, deliverableHistory, deliverableNext, deliverableNextCopy, deliverableProgress } =
    await import("../client/deliverable-data");
  const { currentAgentWork } = await import("../client/view-data");
  const f = await fixture(t);
  const read = async () => (await f.rpc(boardShowRpc, f.target)).item;
  const item = await read();
  assert.equal(deliverableProgress(item).label, "Planned");
  assert.equal(currentAgentWork({ id: "lead", labels: {} }, [item]), undefined);
  assert.equal(currentAgentWork({ id: "lead", labels: { deliverable: "work" } }, [item]), item);
  assert.deepEqual(deliverableAbout({ ...item, about: [item.title, "Keep setup short"] }), ["Keep setup short"]);
  assert.equal(deliverableNext({ ...item, about: ["Keep setup short."], next: "Keep setup short" }), undefined);
  assert.deepEqual(deliverableNextCopy({ ...item, next: "Update the setup guide. Check PR #17." }),
    { headline: "Update the setup guide.", details: "Check PR #17." });
  assert.deepEqual(deliverableNextCopy({ ...item, next: "Confirm exact head abc1234 in PR #17." }),
    { headline: "", details: "Confirm exact head abc1234 in PR #17." });

  f.cli(f.repo, "log", "work", "Approved after review. Examples checked.");
  f.cli(f.repo, "next", "work", "--next", "Reviewed and approved. Include the guide in the next release.");
  const approved = await read();
  assert.equal(deliverableProgress(approved).label, "Approved");
  assert.equal(deliverableNext(approved), "Include the guide in the next release.");
  assert.equal(deliverableHistory(deliverableProgress(approved)).featured?.text,
    "Approved after review. Examples checked.");
  f.cli(f.repo, "log", "work", "Release integration started");
  for (let index = 0; index < 10; index++) f.cli(f.repo, "log", "work", `Verified example ${index + 1}`);
  const integrating = await read();
  assert.ok(!integrating.activity.some(({ text }) => text === "Release integration started"));
  assert.equal(deliverableProgress(integrating).label, "In release");
  assert.equal(deliverableHistory(deliverableProgress(integrating)).heading, "Release integration started");
  f.cli(f.repo, "link", "work", "--pr", '{"number":17,"url":"https://example.test/pull/17","review":"approved","ci":null}');
  const linked = await read();
  assert.equal(deliverableProgress(linked).label, "Approved");
  const at = linked.updated_at;
  assert.equal(deliverableProgress({
    ...linked, derived: { ...linked.derived, lifecycle: undefined },
    activity: [
      { at, agent: "reviewer", text: "Updated links" },
      { at: "2025-01-01T00:00:00Z", agent: "worker", text: "Started work" },
    ],
  }).stage, "Approved");
  const legacy = { ...linked, derived: { ...linked.derived, lifecycle: undefined } };
  const done = { at: "2025-01-01T00:00:00Z", agent: "worker", text: "Marked done" };
  const restarted = { at: "2025-01-02T00:00:00Z", agent: "worker", text: "Started work" };
  const newerApproval = { at: "2025-01-03T00:00:00Z", agent: "worker", text: "Updated links" };
  const olderRelease = { at: "2024-12-31T00:00:00Z", agent: "worker", text: "Release integration started" };
  assert.equal(deliverableProgress({ ...legacy, activity: [newerApproval, restarted, done, olderRelease] }).stage, "Approved");
  assert.equal(deliverableProgress({
    ...legacy, activity: [{ ...restarted, at: newerApproval.at }, { ...done, at: restarted.at }, { ...newerApproval, at: done.at }],
  }).stage, "Building");
  f.cli(f.repo, "log", "work", "Changes requested: revise the examples");
  f.cli(f.repo, "log", "work", "Approved budget only");
  f.cli(f.repo, "link", "work", "--pr", '{"number":17,"url":"https://example.test/pull/17","review":"approved","ci":"passed"}');
  const requested = deliverableProgress(await read());
  assert.equal(requested.label, "In progress");
  assert.equal(deliverableHistory(requested).heading, "Changes requested");
  f.cli(f.repo, "waiting", "work", "--waiting-on", "Release lead", "--check-in", "1d", "--reason", "Confirm the guide can ship");
  const waiting = deliverableProgress(await read());
  assert.equal(waiting.reason?.text, "Confirm the guide can ship");
  assert.equal(waiting.label, "Waiting on Release lead");
  f.cli(f.repo, "block", "work", "--text", "The sample fails to install");
  const blocked = deliverableProgress(await read());
  assert.equal(blocked.label, "Blocked");
  assert.equal(blocked.reason?.text, "The sample fails to install");
  f.cli(f.repo, "start", "work", "--next", "Update the guide");
  assert.equal(deliverableProgress(await read()).stage, "Building");
  f.cli(f.repo, "check", "flag", "work", "findings", "--note", "Review the new example");
  assert.equal(deliverableProgress(await read()).stage, "In review");
});

test("goal sidebar keeps one row per goal and one oldest-first row per actionable ask", async (t) => {
  const { goalOverview, goalStatusLabel } = await import("../client/goal-data");
  const { boardGoalListRpc } = await import("../shared/board");
  const f = await fixture(t);
  f.cli(f.repo, "goal", "create", "Release", "--id", "release");
  f.cli(f.foreign, "goal", "create", "Foreign release", "--id", "release");
  f.cli(f.repo, "goal", "attach", "release", "work");
  f.cli(f.foreign, "goal", "attach", "release", "work");
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Approve the release notes");
  f.cli(f.repo, "ask", "work", "Approve timing?", "--id", "q-timing", "--by", "reviewer");
  f.cli(f.repo, "with-owner", "work", "q-timing");
  f.cli(f.repo, "ask", "work", "Internal scope?", "--id", "q-seen", "--by", "reviewer");
  f.cli(f.repo, "seen", "work", "q-seen");
  f.cli(f.repo, "ask", "work", "Untriaged?", "--id", "q-open", "--by", "reviewer");
  f.cli(f.repo, "add", "Running", "--deliverable", "running", "--owner", "reviewer", "--goal-id", "release");
  f.cli(f.repo, "start", "running", "--next", "Finish");
  const records = join(f.base, "paseo", "agents", "example-provider");
  await mkdir(records, { recursive: true });
  await writeFile(join(records, "reviewer.json"), JSON.stringify({ id: "reviewer", lastStatus: "running" }));
  f.cli(f.repo, "add", "Waiting", "--deliverable", "waiting", "--goal-id", "release");
  f.cli(f.repo, "waiting", "waiting", "--for", "owner", "--reason", "Review the sketch");
  f.cli(f.repo, "add", "External wait", "--deliverable", "external", "--goal-id", "release");
  f.cli(f.repo, "waiting", "external", "--waiting-on", "Vendor", "--check-in", "1d", "--reason", "Review");
  f.cli(f.foreign, "ask", "work", "Foreign ask", "--id", "q-rate", "--by", "foreign");
  f.cli(f.foreign, "with-owner", "work", "q-rate");
  const { repositories } = await f.rpc(boardGoalListRpc, { scope: { kind: "global" } });
  const local = repositories.find((row) => row.repository_key === f.target.repositoryKey)!;
  assert.equal(local.projectId, "project");
  const now = Math.max(...repositories.flatMap((repo) => repo.goals.map((goal) => Date.parse(goal.updated_at))));
  const model = goalOverview(repositories, now);
  assert.deepEqual(model.waiting.map(({ text }) => text),
    [question, "Approve the release notes", "Approve timing?", "Review the sketch", "Foreign ask"]);
  const active = model.groups.find(({ repo }) => repo.repository_key === local.repository_key)!.rows.find(({ goal }) => goal.id === "release")!;
  assert.equal(active.goal.status, "active");
  const activeSummary = "Needs you";
  assert.equal(goalStatusLabel(active.goal), activeSummary);
  assert.equal(active.asks.length, 4);
  assert.equal(new Set(model.waiting.map(({ key }) => key)).size, 5);
  const first = model.waiting[0];
  assert.equal(first.since, first.question?.with_owner_at);
  const [routed, timing, seen, open] = first.item.questions;
  assert.deepEqual(ownerQuestions(first.item), [routed, timing]);
  assert.equal(visibleOwnerWait(first.item)?.reason, "Approve the release notes");
  assert.equal(visibleOwnerWait({
    ...first.item, derived: { ...first.item.derived, owner_wait_suppressed: true },
  }), null);
  assert.equal(questionState(seen, now), "seen");
  assert.equal(questionState(open, now), "open");
  assert.deepEqual(questionThreads(first.item.questions), [[routed], [timing], [seen], [open]]);
  assert.equal(goalOverview(repositories, Date.parse(first.since) + 2 * 86_400_000 - 1).waiting[0].aged, false);
  assert.equal(goalOverview(repositories, Date.parse(first.since) + 2 * 86_400_000).waiting[0].aged, true);
  f.cli(f.repo, "answer", "work", "q-rate", "--text", "Per-IP");
  f.cli(f.repo, "answer", "work", "q-timing", "--text", "Yes");
  f.cli(f.repo, "claim", "waiting");
  f.cli(f.repo, "check", "flag", "running", "findings", "--note", "Review running");
  const refreshed = await f.rpc(boardGoalListRpc, { scope: { kind: "global" } });
  const updated = goalOverview(refreshed.repositories, Date.now());
  assert.deepEqual(updated.waiting.map(({ text }) => text), ["Approve the release notes", "Review the sketch", "Foreign ask"]);
  const reviewed = updated.groups.find(({ repo }) => repo.repository_key === local.repository_key)!.rows.find(({ goal }) => goal.id === "release")!;
  assert.equal(reviewed.goal.status, "active");
  assert.equal(reviewed.goal.live_running_status, "in_review");
  assert.equal(goalStatusLabel(reviewed.goal), "Needs you");
  assert.ok(reviewed.goal.waiting_reasons?.some(({ subject, count }) => subject === "Vendor" && count === 1));
  assert.ok(reviewed.goal.waiting_reasons?.some(({ subject, count }) => subject === "Casey" && count === 1));
  assert.equal(reviewed.asks.length, 2);

  const recent = { ...active.goal, id: "recent", status: "done" as const, done_at: new Date(now).toISOString(),
    updated_at: new Date(now).toISOString(), deliverables: [], owner_waits: [], wait_since: null };
  const old = { ...recent, id: "old", done_at: new Date(now - 7 * 86_400_000).toISOString() };
  const savedReview = { ...active.goal, id: "saved-review", running_status: "in_review" as const,
    waiting_reasons: undefined, needs_owner_count: undefined, live_running_status: null, deliverables: [{
    ...active.goal.deliverables[0], status: "in_review" as const, questions: [],
  }], owner_waits: [], wait_since: null };
  assert.equal(goalStatusLabel(savedReview), "Working");
  const review = { ...savedReview, id: "review", live_running_status: "in_review" as const };
  const idle = { ...review, id: "idle", status: "idle" as const, idle_hours: 3, deliverables: [] };
  const blocked = { ...idle, id: "blocked", status: "blocked" as const };
  const many = Array.from({ length: 10 }, (_, index) => ({ ...idle, id: `idle-${index}` }));
  const sections = goalOverview([{ ...local, goals: [...many, idle, blocked, recent, old, review, active.goal] }], now);
  assert.deepEqual(sections.groups[0].rows.slice(0, 3).map(({ goal }) => goalStatusLabel(goal)),
    [activeSummary, "Working", "Waiting on others"]);
  assert.equal(sections.groups[0].rows.length, 14);
  assert.deepEqual(sections.recent.map(({ goal }) => goal.id), ["recent"]);
});

test("goal sidebar hides empty implicit goals and preserves deliberately parked work", async (t) => {
  const { goalOverview } = await import("../client/goal-data");
  const { boardGoalListRpc } = await import("../shared/board");
  const f = await fixture(t);
  const global = { scope: { kind: "global" } as const };
  const localRepo = (repositories: GoalRepository[]) =>
    repositories.find(({ repository_key }) => repository_key === f.target.repositoryKey)!;
  async function list(sidebar?: boolean) {
    return (await f.rpc(boardGoalListRpc, { ...global, sidebar })).repositories;
  }
  const leftover = localRepo(await list()).goals.find(({ implicit }) => implicit)!;
  f.cli(f.repo, "goal", "create", "Release", "--id", "release");
  // An implicit goal with a recorded hold survives detaching its last deliverable.
  f.cli(f.repo, "goal", "park", leftover.id, "--reason", "Superseded");
  f.cli(f.repo, "goal", "attach", "release", "work");
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "goal", "create", "Later", "--id", "later");
  f.cli(f.repo, "goal", "park", "later", "--reason", "After release");
  f.cli(f.repo, "add", "Unattached to a named goal", "--deliverable", "attached");
  f.cli(f.repo, "waiting", "attached", "--for", "owner", "--reason", "Review the draft");
  const attached = localRepo(await list()).goals.find(({ deliverables }) =>
    deliverables.some(({ deliverable }) => deliverable === "attached"))!;
  f.cli(f.repo, "goal", "park", attached.id, "--reason", "Waiting");

  const before = goalOverview(await list(true), Date.now());
  const beforeLocal = before.groups.find(({ repo }) => repo.repository_key === f.target.repositoryKey)!;
  assert.ok(!beforeLocal.rows.some(({ goal }) => goal.id === leftover.id));
  assert.ok(localRepo(await list()).goals.some(({ id }) => id === leftover.id));
  const sidebar = await list(true);
  assert.ok(!localRepo(sidebar).goals.some(({ id }) => id === leftover.id));
  const model = goalOverview(sidebar, Date.now());
  const local = model.groups.find(({ repo }) => repo.repository_key === f.target.repositoryKey)!;
  assert.deepEqual(local.rows.map(({ goal }) => goal.id), ["release"]);
  assert.equal(local.rows[0].goal.status, "waiting_on_owner");
  assert.deepEqual(local.parked.map(({ goal }) => goal.id).sort(), [attached.id, "later"].sort());
  assert.ok(model.groups.some(({ repo, parked }) => repo.repository_key !== f.target.repositoryKey && !parked.length));
  assert.deepEqual(model.waiting.map(({ key }) => key), before.waiting.map(({ key }) => key));
  assert.ok(model.waiting.some(({ goal }) => goal.id === attached.id));

  const parkedOnly = goalOverview([{ ...local.repo, goals: local.parked.map(({ goal }) => goal) }], Date.now());
  assert.equal(parkedOnly.groups[0].rows.length, 0);
  assert.equal(parkedOnly.groups[0].parked.length, 2);

  f.cli(f.repo, "goal", "about", leftover.id, "--about", "Retain the migration decision");
  const withContext = goalOverview(await list(true), Date.now());
  const localWithContext = withContext.groups.find(({ repo }) => repo.repository_key === f.target.repositoryKey)!;
  assert.ok(localWithContext.parked.some(({ goal }) => goal.id === leftover.id));
});

test("goal RPC verifies scopes and opens only a unique attached Lead", async (t) => {
  const { boardGoalListRpc, boardGoalLeadRpc } = await import("../shared/board");
  const f = await fixture(t);
  f.cli(f.repo, "goal", "create", "Release", "--id", "release");
  f.cli(f.repo, "goal", "attach", "release", "work");
  f.cli(f.repo, "goal", "step", "add", "release", "Read", "--phase", "Review");
  f.cli(f.foreign, "goal", "create", "Foreign release", "--id", "release");
  f.cli(f.foreign, "goal", "attach", "release", "work");
  const { scope, repositoryKey } = f.target;
  const { repositories: [local] } = await f.rpc(boardGoalListRpc, { scope, repositoryKey });
  assert.equal(local.projectId, "project");
  assert.equal(local.goals.find(({ id }) => id === "release")!.steps[0].phase, "Review");
  const projectOverview = await f.rpc(boardGoalListRpc, { scope, sidebar: true });
  assert.deepEqual(projectOverview.repositories.map(({ repository_key }) => repository_key), [repositoryKey]);
  f.workspaces.set("other-repo", { id: "other-repo", projectId: "project", projectKind: "git", workspaceDirectory: f.foreign });
  const roster = await f.rpc(boardGoalListRpc, { scope, repositoryKey, roster: true });
  assert.deepEqual(roster.repositories[0].workspaceIds?.sort(), ["linked", "main"]);
  const target = { scope, repositoryKey, goalId: "release" };
  const global = { ...target, scope: { kind: "global" } as const };
  assert.equal((await f.rpc(boardGoalLeadRpc, target)).lead?.agentId, "lead");
  assert.equal((await f.rpc(boardGoalLeadRpc, global)).lead?.agentId, "lead");
  f.agents.get("lead")!.labels.deliverable = "unrelated";
  assert.equal((await f.rpc(boardGoalLeadRpc, target)).lead, null);
  f.agents.get("lead")!.labels.deliverable = "work";
  const wrongWorkspace = { kind: "workspace", workspaceId: "foreign" } as const;
  await assert.rejects(f.rpc(boardGoalListRpc, { scope: wrongWorkspace, repositoryKey }), /repository/);
  await assert.rejects(f.rpc(boardGoalLeadRpc, { ...target, scope: wrongWorkspace }), /repository/);
  f.agents.get("reviewer")!.labels.role = "Lead";
  f.cli(f.repo, "add", "Another delivery", "--deliverable", "other", "--owner", "reviewer", "--goal-id", "release");
  assert.equal((await f.rpc(boardGoalLeadRpc, target)).lead, null);
  f.agents.get("reviewer")!.cwd = f.foreign;
  assert.equal((await f.rpc(boardGoalLeadRpc, target)).lead?.agentId, "lead");
  f.agents.get("lead")!.archivedAt = "2024-01-01T00:00:00Z";
  assert.equal((await f.rpc(boardGoalLeadRpc, target)).lead, null);
  f.directory.push({ ...f.directory[0], projectId: "duplicate" });
  await assert.rejects(f.rpc(boardGoalLeadRpc, global), /unique Paseo project/);
});

test("Main Orchestrator is an orchestrator alias in client scope", () => {
  assert.equal(isOrchestrator({ role: "main-orchestrator" }), true);
  assert.equal(isOrchestrator({ role: " Main Orchestrator " }), true);
  assert.equal(isOrchestrator({ role: "Lead" }), false);
});

test("Git workspace role scopes work before board entries exist", async () => {
  let parentLabels: Record<string, string> = { role: "Lead", deliverable: "work" };
  const paseo = { agents: { ref: () => ({ refresh: async () => ({
    agent: { id: "parent", internal: false, labels: parentLabels },
    project: { projectKey: "project" },
  }) }) } } as unknown as Parameters<typeof resolveAgentBoard>[0];
  assert.deepEqual(await resolveAgentBoard(paseo, { role: "Main Orchestrator" }, "host", "project"), { kind: "project" });
  assert.deepEqual(await resolveAgentBoard(paseo, { role: "Lead", deliverable: "work" }, "host", "project"),
    { kind: "deliverable", deliverable: "work", worker: false });
  const workerScope = await resolveAgentBoard(paseo, {
    role: "Implementer", "paseo.parent-agent-id": "parent",
  }, "host", "project");
  assert.deepEqual(workerScope, { kind: "deliverable", deliverable: "work", worker: true });
  assert.equal(canOpenAgentBoard(workerScope!, []), false);
  assert.equal(canOpenAgentBoard(workerScope!, ["work"]), true);
  parentLabels = { role: "Lead" };
  assert.equal(await resolveAgentBoard(paseo, {
    role: "Implementer", "paseo.parent-agent-id": "parent",
  }, "host", "project"), null);
});

test("worker navigation requires a matching board item while Leads and Orchestrators keep empty access", () => {
  const worker = { kind: "deliverable", deliverable: "work", worker: true } as const;
  assert.equal(canOpenAgentBoard(worker, []), false);
  assert.equal(canOpenAgentBoard(worker, ["other"]), false);
  assert.equal(canOpenAgentBoard(worker, ["work"]), true);
  assert.equal(canOpenAgentBoard({ ...worker, worker: false }, []), true);
  assert.equal(canOpenAgentBoard({ kind: "project" }, []), true);
});

type Agent = {
  id: string;
  title: string;
  workspaceId: string;
  cwd: string;
  status: "closed" | "idle";
  archivedAt: string | null;
  provider?: "claude" | "codex";
  pendingPermissions?: { id: string; kind: string }[];
  labels: Record<string, string>;
};

async function fixture(t: TestContext, sendingEnabled = true, legacySend = "", reminderAutostart = false) {
  const base = await realpath(await mkdtemp(join(tmpdir(), "work-board-rehearsal-")));
  const bin = join(base, "bin");
  await mkdir(bin);
  const config = join(base, "config");
  await mkdir(config);
  const machine = join(config, "machine.toml");
  if (sendingEnabled) await writeFile(machine, "[work_board]\nsend = true\n", { mode: 0o600 });
  // CLI attribution may probe Paseo when creating an item. Keep that probe offline too.
  await writeFile(join(bin, "paseo"), "#!/bin/sh\nexit 99\n", { mode: 0o700 });
  const argvLog = join(base, "cli-argv");
  await writeFile(join(bin, "agent-kit"), [
    "#!/bin/sh",
    "printf '%s\\0' \"$@\" >> \"$WORK_BOARD_TEST_ARGV\"",
    "exec \"$WORK_BOARD_TEST_CLI\" \"$@\"",
    "",
  ].join("\n"), { mode: 0o700 });
  const environment = {
    HOME: base,
    XDG_STATE_HOME: join(base, "state"),
    AGENT_KIT_CONFIG_HOME: config,
    XDG_CONFIG_HOME: join(base, "xdg"),
    AGENT_KIT_DATA_HOME: join(base, "data"),
    PASEO_HOME: join(base, "paseo"),
    PASEO_AGENT_ID: "",
    AGENT_KIT_WORK_BOARD_SEND: legacySend,
    AGENT_KIT_BOARD_REMINDER_AUTOSTART: reminderAutostart ? "1" : "0",
    PYTHONDONTWRITEBYTECODE: "1",
    WORK_BOARD_TEST_ARGV: argvLog,
    WORK_BOARD_TEST_CLI: join(kit, "agent-kit"),
    GIT_CONFIG_GLOBAL: "/dev/null",
    GIT_CONFIG_NOSYSTEM: "1",
    PATH: [bin, kit, process.env.PATH].join(delimiter),
  };
  const saved = new Map(Object.keys(environment).map((key) => [key, process.env[key]]));
  const disposers: (() => void)[] = [];
  const onDispose = (dispose: () => void) => { disposers.push(dispose); };
  Object.assign(process.env, environment);
  t.after(async () => {
    try {
      for (const dispose of disposers) dispose();
      if (reminderAutostart) {
        const stopped = execFileSync(join(kit, "agent-kit"),
          ["board", "reminders", "--stop-for", environment.PASEO_HOME, "--json"],
          { cwd: base, env: { ...process.env, ...environment }, encoding: "utf8", timeout: 10000 });
        assert.deepEqual(JSON.parse(stopped), { worker_stopped: true });
      }
    } finally {
      for (const [key, value] of saved) {
        if (value === undefined) delete process.env[key];
        else process.env[key] = value;
      }
      await rm(base, { recursive: true, force: true, maxRetries: 8, retryDelay: 100 });
    }
  });

  function execute(command: string, cwd: string, ...args: string[]) {
    return execFileSync(command, args, { cwd, encoding: "utf8", timeout: 5000, stdio: ["ignore", "pipe", "pipe"] });
  }

  async function makeRepo(name: string) {
    const cwd = join(base, name);
    await mkdir(cwd);
    execute("git", cwd, "init", "-q");
    await writeFile(join(cwd, "agent-kit.toml"), '[orchestrator]\nowner = "Casey"\n');
    execute("git", cwd, "add", "--", "agent-kit.toml");
    execute("git", cwd, "-c", "user.name=Test", "-c", "user.email=test@example.test",
      "commit", "-qm", "Fixture", "--", "agent-kit.toml");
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

  type WorkspaceRecord = {
    id: string;
    projectId: string;
    projectKind: "git" | "directory";
    workspaceDirectory: string;
    workspaceKind?: "worktree" | "local_checkout" | "directory";
    archivingAt?: string | null;
  };
  const workspaces = new Map<string, WorkspaceRecord>([
    ["linked", { id: "linked", projectId: "project", workspaceDirectory: linked, projectKind: "git", workspaceKind: "worktree" }],
    ["main", { id: "main", projectId: "project", workspaceDirectory: repo, projectKind: "git", workspaceKind: "local_checkout" }],
    ["foreign", { id: "foreign", projectId: "foreign", workspaceDirectory: foreign, projectKind: "git", workspaceKind: "local_checkout" }],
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
  const deliveryBehaviors: (string | undefined)[] = [];
  const deliveryMessageIds: (string | undefined)[] = [];
  const sendFailures = new Set<string>();
  const hooks = {
    onRefresh: (_id: string) => {},
    onAgentList: () => {},
    onProjectList: () => {},
    onWorkspaceList: () => {},
    onSend: async (_id: string) => {},
  };
  const directory = [
    { projectId: "project", projectRootPath: repo, projectKind: "git" },
    { projectId: "foreign", projectRootPath: foreign, projectKind: "git", projectDisplayName: "Foreign project" },
  ];
  type TimelineItem = { type: "plugin"; id: string; kind: string; version: number; data: unknown; pluginId?: string };
  const timelineRows = new Map<string, TimelineItem[]>();
  const turnMessages = new Map<string, { turnId: string; item: { type: "assistant_message" | "user_message"; text: string } }[]>();
  const paseo = {
    agents: {
      list: async ({ filter }: { filter: { projectKeys: string[]; labels: Record<string, string> } }) => {
        hooks.onAgentList();
        return {
          entries: [...agents.values()].filter((agent) => !agent.archivedAt
            && filter.projectKeys.includes(workspaces.get(agent.workspaceId)?.projectId ?? "")
            && Object.entries(filter.labels).every(([key, value]) => agent.labels[key] === value)
          ).map((agent) => ({ agent })),
          pageInfo: { hasMore: false },
        };
      },
      ref: (id: string) => ({
        timeline: {
          refetch: async (options: { wholeTurns?: boolean }) => ({
            entries: options.wholeTurns ? turnMessages.get(id) ?? [] : (timelineRows.get(id) ?? []).map((item) => ({ item })),
            hasOlder: false,
          }),
          append: async (item: TimelineItem) => {
            const rows = timelineRows.get(id) ?? [];
            timelineRows.set(id, [...rows, { ...item, pluginId: "work-board" }]);
            return { seq: rows.length + 1, epoch: "fixture" };
          },
        },
        address: { serverId: "fixture", agentId: id },
        refresh: async () => {
          hooks.onRefresh(id);
          const agent = agents.get(id);
          if (!agent) return null;
          return {
            agent,
            project: {
              projectKey: workspaces.get(agent.workspaceId)?.projectId ?? (id === "foreign" ? "foreign" : "project"),
              checkout: { isGit: true, worktreeRoot: agent.cwd, mainRepoRoot: id === "foreign" ? foreign : repo },
            },
          };
        },
        send: async (message: string, options?: { activeTurnBehavior?: string; messageId?: string }) => {
          await hooks.onSend(id);
          messages.push([id, message]);
          deliveryBehaviors.push(options?.activeTurnBehavior);
          deliveryMessageIds.push(options?.messageId);
          if (sendFailures.has(id)) throw new Error("Uncertain send acknowledgement");
        },
      }),
    },
    workspaces: {
      ref: (id: string) => ({ refresh: async () => workspaces.get(id) ?? null }),
      list: async ({ page }: { page: { cursor?: string } }) => {
        hooks.onWorkspaceList();
        const [first, ...rest] = workspaces.values();
        return page.cursor || !rest.length
          ? { entries: page.cursor ? rest : first ? [first] : [], pageInfo: { hasMore: false, nextCursor: null } }
          : { entries: [first], pageInfo: { hasMore: true, nextCursor: "second" } };
      },
    },
    projects: { list: async () => {
      hooks.onProjectList();
      return { projects: directory };
    } },
  };
  type Handler = (value: unknown, context: { paseo: typeof paseo }) => unknown;
  const registered = new Map<string, Handler>();
  type TurnHook = (event: { agent: Agent; turnId: string; outcome: { kind: "completed" } },
    context: { paseo: typeof paseo }) => Promise<void>;
  const turnHooks = new Set<TurnHook>();
  const stub = {
    handle(contract: { name: string }, handler: Handler) {
      registered.set(contract.name, handler);
    },
    addHook(name: string, handler: TurnHook) {
      assert.equal(name, "agent.turn.after");
      turnHooks.add(handler);
      return () => { turnHooks.delete(handler); };
    },
  };
  const cleanup = contribute(stub as unknown as PluginServerContext);
  onDispose(() => {
    cleanup?.();
    assert.equal(turnHooks.size, 0);
  });
  async function finishTurn(id: string, turnId = "fixture-turn") {
    const agent = agents.get(id);
    assert.ok(agent);
    assert.equal(turnHooks.size, 1);
    for (const hook of turnHooks) await hook({ agent, turnId, outcome: { kind: "completed" } }, { paseo });
  }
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

  async function confirmation(preview: RpcInput<typeof boardPreviewRpc>) {
    const { recipients } = await rpc(boardPreviewRpc, preview);
    return recipients.map(({ agentId, kind }) => ({ agentId, kind }));
  }
  const enableDurableAnswers = () => registerBoardHandlers(stub as unknown as PluginServerContext,
    async (serverId) => serverId === "fixture");
  return { repo, linked, foreign, cli, agents, workspaces, messages, deliveryBehaviors, deliveryMessageIds,
    enableDurableAnswers, hooks, sendFailures, rpc, target, actionTarget,
    directory, confirmation, argvLog, base, bin, machine, makeRepo, paseo, execute, finishTurn, timelineRows, turnMessages,
    onDispose };
}

test("global Work Board names a damaged project and still shows healthy projects", async (t) => {
  const f = await fixture(t);
  const scope = { kind: "global" } as const;
  const healthy = f.target.repositoryKey;
  const { repository_key: damaged } = boardRepository.parse(f.cli(f.foreign, "list"));
  const file = join(f.base, "state", "agent-kit", "board", damaged + ".json");
  const original = await readFile(file, "utf8");

  const saved = JSON.parse(original);
  for (const corrupt of [
    "{not valid JSON",
    JSON.stringify({ ...saved, items: { bad: null } }),
    JSON.stringify({ ...saved, repository: { ...saved.repository, project: 42 } }),
    JSON.stringify({ ...saved, repository: { ...saved.repository, project: "\ud800" } }),
  ]) {
    await writeFile(file, corrupt);
    for (const result of [
      await f.rpc(boardListRpc, { scope }),
      await f.rpc(boardListRpc, { scope, queue: true }),
      await f.rpc(boardGoalListRpc, { scope }),
    ]) {
      assert.deepEqual(result.repositories.map((repo) => repo.repository_key), [healthy]);
      assert.deepEqual(result.unavailableProjects, [{ repositoryKey: damaged, project: "Foreign project" }]);
    }
    await f.rpc(boardAttentionRpc, {});
  }
  await writeFile(file, "{not valid JSON");
  assert.throws(() => f.cli(f.foreign, "list"));
  assert.throws(() => f.cli(f.repo, "list", "--all"));

  await writeFile(file, original);
  const recovered = await f.rpc(boardListRpc, { scope });
  assert.equal(recovered.repositories.length, 2);
  assert.equal(recovered.unavailableProjects, undefined);

  await writeFile(join(f.bin, "agent-kit"), [
    "#!/bin/sh",
    'unknown=""',
    'for flag in "$@"; do',
    '  case "$flag" in --allow-partial|--queue|--include-outside-check-ins) unknown="$unknown $flag";; esac',
    'done',
    'if [ -n "$unknown" ]; then',
    '  printf "agent-kit board: error: unrecognized arguments:%s\\n" "$unknown" >&2',
    '  exit 2',
    'fi',
    'exec "$WORK_BOARD_TEST_CLI" "$@"',
    "",
  ].join("\n"));
  assert.equal((await f.rpc(boardListRpc, { scope, queue: true })).repositories.length, 2);
  assert.equal((await f.rpc(boardGoalListRpc, { scope })).repositories.length, 2);
  await f.rpc(boardAttentionRpc, {});
});

test("the rehearsal fixture stops its background reminder worker during teardown", async (t) => {
  const f = await fixture(t, true, "", true);
  f.cli(f.repo, "ask", "work", "Confirm the venue?", "--by", "lead",
    "--waiting-on", "Venue desk", "--check-in", "3d");
  const targetPath = join(f.base, "state", "agent-kit", "board", "reminder-target");
  const deadline = Date.now() + 5000;
  for (;;) {
    try {
      const target = JSON.parse(await readFile(targetPath, "utf8"));
      assert.equal(target.home, join(f.base, "paseo"));
      break;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT" || Date.now() >= deadline) throw error;
      await delay(25);
    }
  }
});

test("the viewer RPC binds the file request to the board item and keeps failures generic", async (t) => {
  const f = await fixture(t, false);
  const draft = join(".git", "agent-kit-design", `draft-${"c".repeat(24)}`);
  const design = join(f.repo, draft);
  await mkdir(design, { recursive: true });
  const path = join(design, "DESIGN.md");
  await writeFile(path, "# Example");
  assert.deepEqual(await f.rpc(boardFileRpc, { ...f.target, path }), {
    kind: "markdown", name: "DESIGN.md", size: 9, text: "# Example",
  });
  const global = { ...f.target, scope: { kind: "global" } as const };
  assert.equal((await f.rpc(boardFileRpc, { ...global, path })).kind, "markdown");
  const foreignDesign = join(f.foreign, draft);
  await mkdir(foreignDesign, { recursive: true });
  const foreignDraft = join(foreignDesign, "DESIGN.md");
  await writeFile(foreignDraft, "# Foreign design draft");
  await assert.rejects(f.rpc(boardFileRpc, { ...f.target, path: foreignDraft }), /unavailable for Work Board preview/);
  await writeFile(join(f.repo, "README.md"), "# Main checkout");
  await writeFile(join(f.linked, "README.md"), "# Item worktree");
  for (const target of [f.target, global]) {
    const relative = await f.rpc(boardFileRpc, { ...target, path: "README.md" });
    assert.equal(relative.kind, "markdown");
    assert.equal(relative.text, "# Item worktree");
  }

  await assert.rejects(f.rpc(boardFileRpc, { ...f.target, deliverable: "missing", path }),
    /Could not read this deliverable/);
  await assert.rejects(f.rpc(boardFileRpc, { ...f.target, scope: { kind: "workspace", workspaceId: "foreign" }, path }),
    /does not belong/);
  const secret = join(f.linked, ".env");
  await writeFile(secret, "private fixture contents");
  await assert.rejects(f.rpc(boardFileRpc, { ...f.target, path: secret }),
    { message: "This file is unavailable for Work Board preview." });
  const data = join(f.base, "data");
  await mkdir(data);
  const artifact = join(data, "report.md");
  await writeFile(artifact, "# Artifact");
  await assert.rejects(f.rpc(boardFileRpc, { ...f.target, path: artifact }), /unavailable for Work Board preview/);
  const foreign = boardRepository.parse(f.cli(f.foreign, "list"));
  const foreignBoard = join(f.base, "state", "agent-kit", "board", `${foreign.repository_key}.json`);
  assert.ok((await readFile(foreignBoard, "utf8")).includes("Foreign item"));
  await assert.rejects(f.rpc(boardFileRpc, { ...f.target, path: foreignBoard }), /unavailable for Work Board preview/);
  const external = join(f.base, "project-evidence");
  await mkdir(external);
  const externalFile = join(external, "report.md");
  await writeFile(externalFile, "# Evidence");
  await assert.rejects(f.rpc(boardFileRpc, { ...f.target, path: externalFile }), /unavailable for Work Board preview/);
  const foreignEvidence = join(f.base, "foreign-evidence");
  await mkdir(foreignEvidence);
  const foreignFile = join(foreignEvidence, "report.md");
  await writeFile(foreignFile, "# Other evidence");
  await writeFile(f.machine, [
    "[work_board.file_roots]",
    `"${f.target.repositoryKey}" = [${JSON.stringify(external)}]`,
    `"${foreign.repository_key}" = [${JSON.stringify(foreignEvidence)}]`,
  ].join("\n"));
  assert.equal((await f.rpc(boardFileRpc, { ...f.target, path: externalFile })).kind, "markdown");
  await assert.rejects(f.rpc(boardFileRpc, { ...f.target, path: foreignFile }), /unavailable for Work Board preview/);
  assert.equal((await f.rpc(boardFileRpc, {
    scope: { kind: "workspace", workspaceId: "foreign" },
    repositoryKey: foreign.repository_key, deliverable: "work", path: foreignFile,
  })).kind, "markdown");

  const reviewer = f.agents.get("reviewer")!;
  for (const provider of ["claude", "codex"] as const) {
    reviewer.provider = provider;
    reviewer.pendingPermissions = [{ id: "live-question", kind: "question" }];
    assert.equal((await f.rpc(boardFileRpc, { agentId: reviewer.id, requestId: "live-question", path })).kind, "markdown");
  }
  await assert.rejects(f.rpc(boardFileRpc, { agentId: reviewer.id, requestId: "stale-question", path }),
    /agent question is unavailable/);
  assert.deepEqual(f.messages, []);
});

const sampleRepository = "example-org/example-repo";
const pullNumber = 17;
const approver = "review-operator";
const oldHead = "a".repeat(40);
const newHead = "b".repeat(40);
const samplePolicy = `[merge_train]
enabled = true
branch_prefixes = ["train/"]
authors = ["automation[bot]"]
approvers = ["${approver}"]
`;
const samplePull = {
  state: "open", draft: false, number: pullNumber, user: { login: "contributor" },
  head: { sha: oldHead, ref: "train/sample" }, base: { ref: "main", repo: { full_name: sampleRepository } },
};

async function approvalFixture(t: TestContext) {
  const f = await fixture(t, false);
  const settings = join(f.repo, "agent-kit.toml");
  const statePath = join(f.base, "github-state.json");
  const callsPath = join(f.base, "github-calls.jsonl");
  const endpoint = `repos/${sampleRepository}/pulls/${pullNumber}`;
  f.execute("git", f.repo, "remote", "add", "origin", `git@github.com:${sampleRepository}.git`);
  const setPolicy = (policy = samplePolicy) => writeFile(settings, policy);
  const optIn = (login = approver) => writeFile(f.machine, `[work_board]\nsend = false\nmerge_train_approver = "${login}"\n`);
  await setPolicy();
  await optIn();
  const request = () => f.cli(f.repo, "waiting", "work", "--reason", "Review the train candidate", "--pr", String(pullNumber));
  request();

  const review = {
    id: 501, user: { login: approver }, state: "APPROVED", commit_id: oldHead,
    submitted_at: "2026-01-01T00:00:00Z",
    pull_request_url: `https://api.github.com/${endpoint}`,
  };
  const state = {
    login: approver, repository: { full_name: sampleRepository, default_branch: "main" },
    pull: samplePull, reviews: [[]] as (typeof review)[][], review, postError: false, rejection: false,
  };
  const setGitHub = (overrides: Partial<typeof state> = {}) => writeFile(statePath, JSON.stringify({ ...state, ...overrides }));
  await setGitHub();
  await writeFile(join(f.bin, "gh"), `#!/usr/bin/env node
const fs = require("node:fs");
const args = process.argv.slice(2);
const state = JSON.parse(fs.readFileSync(${JSON.stringify(statePath)}, "utf8"));
fs.appendFileSync(${JSON.stringify(callsPath)}, JSON.stringify(args) + "\\n");
const emit = value => process.stdout.write(JSON.stringify(value));
if (JSON.stringify(args) === JSON.stringify(["auth", "token", "--hostname", "github.com"])) {
  process.stdout.write("fixture-credential\\n");
} else if (args[0] !== "api" || args[1] !== "--hostname" || args[2] !== "github.com" ||
           args[3] !== "--method" || process.env.GH_TOKEN !== "fixture-credential") {
  process.exitCode = 2;
} else if (args[4] === "GET" && args[5] === "user") {
  emit({login: state.login});
} else if (args[4] === "GET" && args[5] === ${JSON.stringify(`repos/${sampleRepository}`)}) {
  emit(state.repository);
} else if (args[4] === "GET" && args[5] === ${JSON.stringify(endpoint)}) {
  emit(state.pull);
} else if (args[4] === "GET" && args[5] === ${JSON.stringify(`${endpoint}/reviews?per_page=100`)} &&
           args[6] === "--paginate" && args[7] === "--slurp") {
  emit(state.reviews);
} else if (args[4] === "POST" && args[5] === ${JSON.stringify(`${endpoint}/reviews`)}) {
  if (state.rejection) {
    if (args.includes("--include")) process.stdout.write("HTTP/2.0 422 Unprocessable Entity\\r\\nContent-Type: application/json\\r\\n\\r\\n");
    emit({message: "internal fixture detail"});
    process.exitCode = 1;
  } else if (state.postError) {
    process.stderr.write("internal fixture detail");
    process.exitCode = 1;
  } else {
    if (args.includes("--include")) process.stdout.write("HTTP/2.0 201 Created\\r\\nContent-Type: application/json\\r\\n\\r\\n");
    emit(state.review);
  }
} else {
  process.exitCode = 2;
}
`, { mode: 0o700 });
  const calls = async (): Promise<string[][]> => (await readFile(callsPath, "utf8").catch(() => ""))
    .split("\n").filter(Boolean).map((value) => JSON.parse(value));
  const reviewsPosted = async () => (await calls()).filter((args) => args[4] === "POST");
  const listApprovals = () => f.rpc(boardMergeApprovalsRpc, {});
  const queue = async () => {
    const { repositories } = await f.rpc(boardListRpc, { scope: { kind: "global" } });
    const { approvals } = await listApprovals();
    return mergeQueue(projectQueue(repositories).cards, [], approvals);
  };
  async function confirmation() {
    const { approvals } = await listApprovals();
    assert.equal(approvals.length, 1);
    return { ...approvals[0], confirmed: true as const };
  }
  return { ...f, settings, review, endpoint, optIn, setPolicy, setGitHub, calls, reviewsPosted, listApprovals, queue, confirmation, request };
}

test("Queue still discovers healthy merge approvals when another board is corrupt", async (t) => {
  const f = await approvalFixture(t);
  const { repository_key: damaged } = boardRepository.parse(f.cli(f.foreign, "list"));
  await writeFile(join(f.base, "state", "agent-kit", "board", damaged + ".json"), "{not valid JSON");
  const { approvals, unavailable } = await f.listApprovals();
  assert.equal(unavailable, true);
  assert.equal(approvals.length, 1);
  assert.equal(approvals[0].repositoryKey, f.target.repositoryKey);
  assert.equal(approvals[0].head, oldHead);
  assert.deepEqual(await f.reviewsPosted(), []);
});

for (const [mode, providers] of [
  ["Claude-only", ["claude", "claude"]],
  ["Codex-only", ["codex", "codex"]],
  ["mixed", ["claude", "codex"]],
] as const) {
  test(`Queue and the approval RPC share the same exact GitHub target on ${mode} hosts`, async (t) => {
    const f = await approvalFixture(t);
    f.agents.get("lead")!.provider = providers[0];
    f.agents.get("parent")!.provider = providers[1];
    f.hooks.onAgentList = () => assert.fail("Approval selected an agent provider");
    f.hooks.onRefresh = () => assert.fail("Approval refreshed an agent");
    const [card] = await f.queue();
    assert.equal(card.kind, "merge-approval");
    assert.deepEqual(card.approval, {
      scope: { kind: "global" }, repositoryKey: f.target.repositoryKey, deliverable: f.target.deliverable,
      revision: card.item.updated_at, repository: sampleRepository, number: pullNumber, head: oldHead, approver,
    });
    assert.equal(queueTurn([card], new Set([card.key])).card, undefined);
    assert.match(card.key, /a{40}$/);
    assert.deepEqual(await f.reviewsPosted(), []);
    await assert.rejects(f.rpc(boardMergeApproveRpc, { ...card.approval, confirmed: false as true }));
    assert.deepEqual(await f.rpc(boardMergeApproveRpc, { ...card.approval, confirmed: true }), { reviewId: 501 });
    const calls = await f.calls();
    assert.deepEqual(calls.slice(-5), [
      ["api", "--hostname", "github.com", "--method", "GET", "user"],
      ["api", "--hostname", "github.com", "--method", "GET", `repos/${sampleRepository}`],
      ["api", "--hostname", "github.com", "--method", "GET", `${f.endpoint}/reviews?per_page=100`, "--paginate", "--slurp"],
      ["api", "--hostname", "github.com", "--method", "GET", f.endpoint],
      ["api", "--hostname", "github.com", "--method", "POST", `${f.endpoint}/reviews`,
        "--include", "--raw-field", "event=APPROVE", "--raw-field", `commit_id=${oldHead}`],
    ]);
    await f.setGitHub({ reviews: [[f.review]] });
    assert.deepEqual((await f.listApprovals()).approvals, []);
    assert.deepEqual(f.messages, []);
  });
}

test("Queue approval requires a current linked owner wait and the canonical checkout's opt-in", async (t) => {
  const f = await approvalFixture(t);
  const stale = await f.confirmation();
  await writeFile(f.machine, '[work_board]\nsend = true\nowner_name = "review-operator"\n');
  assert.deepEqual(await f.listApprovals(), { approvals: [], unavailable: false });
  await assert.rejects(f.rpc(boardMergeApproveRpc, stale), /changed/);
  await f.optIn();
  // Even if only a linked checkout appears in Paseo, its overlay cannot grant approval.
  f.directory[0].projectRootPath = f.linked;
  await writeFile(join(f.linked, "agent-kit.toml"), samplePolicy);
  await f.setPolicy(samplePolicy.replace("enabled = true", "enabled = false"));
  assert.deepEqual(await f.listApprovals(), { approvals: [], unavailable: false });
  await assert.rejects(f.rpc(boardMergeApproveRpc, stale), /changed/);
  await f.setPolicy(samplePolicy.replace(approver, "other-reviewer"));
  assert.deepEqual((await f.listApprovals()).approvals, []);
  await assert.rejects(f.rpc(boardMergeApproveRpc, stale), /changed/);
  await f.setPolicy();
  await f.setGitHub({ login: "other-reviewer" });
  assert.deepEqual(await f.listApprovals(), { approvals: [], unavailable: true });
  await assert.rejects(f.rpc(boardMergeApproveRpc, stale), /verify merge approval/);
  await f.setGitHub();
  assert.equal((await f.listApprovals()).approvals.length, 1);
  const [approval] = await f.queue();
  assert.equal(approval.kind, "merge-approval");
  const request = { ...f.target, number: approval.approval.number };
  const differentProject = { ...approval, item: { ...approval.item, repository_key: "f".repeat(64) } };
  const ordinary = { ...approval, kind: "wait" } as const;
  assert.equal(requestedApprovalCard([differentProject], request, true), undefined);
  assert.equal(requestedApprovalCard([differentProject, ordinary], request, false), undefined);
  assert.equal(requestedApprovalCard([differentProject, ordinary], request, true), ordinary);
  assert.equal(requestedApprovalCard([differentProject, approval], request, false), approval);
  await writeFile(f.machine, `[work_board]\nsend = true\nmerge_train_approver = "${approver}"\n`);
  const guarded = await f.rpc(boardShowRpc, f.target);
  const finish = { ...f.target, revision: guarded.item.updated_at, kind: "done", waitSince: guarded.item.owner_wait!.since } as const;
  await assert.rejects(f.rpc(boardQueueActionRpc, finish), /Use the verified approval in Queue/);
  assert.equal((await f.listApprovals()).approvals.length, 1);
  await f.setGitHub({ reviews: [[f.review]] });
  assert.equal((await f.rpc(boardQueueActionRpc, finish)).item.status, "done");
  f.cli(f.repo, "start", "work", "--next", "Wait for a deployment");
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Wait for a deployment");
  assert.equal((await f.queue())[0].kind, "wait");
  await assert.rejects(f.rpc(boardMergeApproveRpc, stale), /changed/);
  assert.deepEqual(await f.reviewsPosted(), []);
});

test("Queue rechecks the PR candidate, its review history and exact SHA before approval", async (t) => {
  const f = await approvalFixture(t);
  const old = await f.confirmation();
  for (const pull of [
    { ...samplePull, state: "closed" },
    { ...samplePull, draft: true },
    { ...samplePull, user: { login: approver } },
    { ...samplePull, head: { ...samplePull.head, ref: "unrelated" } },
    { ...samplePull, number: pullNumber + 1 },
    { ...samplePull, base: { ref: "main", repo: { full_name: "example-org/other-repo" } } },
    { ...samplePull, base: { ...samplePull.base, ref: "maintenance" } },
  ]) {
    await f.setGitHub({ pull });
    assert.deepEqual((await f.listApprovals()).approvals, []);
    await assert.rejects(f.rpc(boardMergeApproveRpc, old), /changed/);
  }
  await f.setGitHub({ repository: { full_name: sampleRepository, default_branch: "maintenance" } });
  assert.deepEqual((await f.listApprovals()).approvals, []);
  await assert.rejects(f.rpc(boardMergeApproveRpc, old), /changed/);
  await f.setGitHub({ repository: { full_name: "example-org/other-repo", default_branch: "main" } });
  assert.deepEqual(await f.listApprovals(), { approvals: [], unavailable: true });
  await assert.rejects(f.rpc(boardMergeApproveRpc, old), /verify merge approval/);

  await f.setPolicy(samplePolicy.replace(/^authors = .*\n/m, ""));
  await f.setGitHub();
  assert.equal((await f.listApprovals()).approvals.length, 1);
  await f.setPolicy(samplePolicy.replace(/^branch_prefixes = .*\n/m, ""));
  assert.deepEqual((await f.listApprovals()).approvals, []);
  await f.setPolicy();

  await f.setGitHub({ reviews: [[], [f.review]] });
  assert.deepEqual((await f.listApprovals()).approvals, []);
  await assert.rejects(f.rpc(boardMergeApproveRpc, old), /changed/);
  const laterDecision = { ...f.review, id: 502, state: "CHANGES_REQUESTED", commit_id: newHead };
  await f.setGitHub({ reviews: [[laterDecision], [f.review]] });
  assert.equal((await f.listApprovals()).approvals.length, 1);
  await f.setGitHub({ reviews: [[laterDecision, { ...laterDecision, state: "COMMENTED" }, { ...f.review, id: 503 }]] });
  assert.deepEqual((await f.listApprovals()).approvals, []);

  const pull = { ...samplePull, user: { login: "Automation[bot]" }, head: { sha: newHead, ref: "unrelated" } };
  await f.setPolicy(samplePolicy.replace(/^branch_prefixes = .*\n/m, ""));
  await f.setGitHub({ pull, reviews: [[f.review]] });
  await assert.rejects(f.rpc(boardMergeApproveRpc, old), /changed/);
  const [card] = await f.queue();
  assert.equal(card.kind, "merge-approval");
  assert.equal(card.approval.head, newHead);
  assert.equal(queueTurn([card], new Set([`approve/${mergeApprovalKey(old)}`])).card, card);
  await assert.rejects(f.rpc(boardMergeApproveRpc, { ...old, repository: "example-org/other-repo" }), /changed/);
  await assert.rejects(f.rpc(boardMergeApproveRpc, { ...old, number: pullNumber + 1 }), /changed/);
  assert.deepEqual(await f.reviewsPosted(), []);
});

test("Queue approval permits a new confirmation after HTTP rejection and later dismissal", async (t) => {
  const f = await approvalFixture(t);
  const original = await f.confirmation();
  await f.setGitHub({ rejection: true });
  await assert.rejects(f.rpc(boardMergeApproveRpc, original), (error: Error) =>
    error.message === "GitHub rejected the approval. Refresh Queue before confirming again.");
  assert.deepEqual((await f.calls()).slice(-2).map((args) => args[4]), ["POST", "GET"]);
  const retry = await f.confirmation();
  await f.setGitHub();
  assert.deepEqual(await f.rpc(boardMergeApproveRpc, retry), { reviewId: 501 });
  await f.setGitHub({ reviews: [[f.review]] });
  assert.deepEqual((await f.listApprovals()).approvals, []);
  await f.setGitHub({ reviews: [[{ ...f.review, state: "DISMISSED" }]] });
  assert.deepEqual(await f.rpc(boardMergeApproveRpc, await f.confirmation()), { reviewId: 501 });
  assert.equal((await f.reviewsPosted()).length, 3);
});

test("validated 201 reserves the head until Queue observes the exact returned review", async (t) => {
  const f = await approvalFixture(t);
  const original = await f.confirmation();
  assert.deepEqual(await f.rpc(boardMergeApproveRpc, original), { reviewId: 501 });

  assert.deepEqual((await f.listApprovals()).approvals, []);
  await assert.rejects(f.rpc(boardMergeApproveRpc, original), /already submitted/);
  await f.setGitHub({ reviews: [[{ ...f.review, id: 500, state: "DISMISSED" }]] });
  assert.deepEqual((await f.listApprovals()).approvals, []);
  await assert.rejects(f.rpc(boardMergeApproveRpc, original), /already submitted/);
  assert.equal((await f.reviewsPosted()).length, 1);

  await f.setGitHub({ reviews: [[{ ...f.review, state: "DISMISSED" }]], review: { ...f.review, id: 502 } });
  assert.deepEqual(await f.rpc(boardMergeApproveRpc, await f.confirmation()), { reviewId: 502 });
  assert.equal((await f.reviewsPosted()).length, 2);
});

test("ambiguous POST acknowledgements stay guarded until Queue observes the exact approval", async (t) => {
  const f = await approvalFixture(t);
  const old = await f.confirmation();
  await f.setGitHub({ review: { ...f.review, commit_id: newHead } });
  await assert.rejects(f.rpc(boardMergeApproveRpc, old), /GitHub did not confirm the approval/);
  await assert.rejects(f.rpc(boardMergeApproveRpc, old), /already submitted/);
  assert.equal((await f.reviewsPosted()).length, 1);

  const pull = { ...samplePull, head: { ...samplePull.head, sha: newHead } };
  await f.setGitHub({ pull, postError: true });
  const current = await f.confirmation();
  await assert.rejects(f.rpc(boardMergeApproveRpc, current),
    (error: Error) => error.message === "GitHub did not confirm the approval. Check the PR’s reviews before taking any further action.");
  await assert.rejects(f.rpc(boardMergeApproveRpc, current), /already submitted/);
  assert.equal((await f.reviewsPosted()).length, 2);
  await f.setGitHub({ pull, reviews: [[f.review]] });
  assert.deepEqual((await f.listApprovals()).approvals, []);
  await assert.rejects(f.rpc(boardMergeApproveRpc, current), /already submitted/);
  const approved = { ...f.review, commit_id: newHead };
  await f.setGitHub({ pull, reviews: [[approved]] });
  assert.deepEqual((await f.listApprovals()).approvals, []);
  await f.setGitHub({ pull, reviews: [[{ ...approved, state: "DISMISSED" }]], review: approved });
  assert.deepEqual(await f.rpc(boardMergeApproveRpc, await f.confirmation()), { reviewId: 501 });
  assert.equal((await f.reviewsPosted()).length, 3);
});

test("Queue ranks questions before standalone waits across projects and Skip is reversible", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Confirm the rollout");
  f.cli(f.foreign, "waiting", "work", "--for", "owner", "--reason", "Verify the handoff");
  f.cli(f.foreign, "ask", "work", "Proceed with staging?", "--id", "q-stage", "--by", "foreign");
  f.cli(f.foreign, "with-owner", "work", "q-stage");
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "ask", "work", "Schedule this?", "--id", "q-later", "--by", "reviewer", "--not-before", "2099-01-02");
  f.cli(f.repo, "with-owner", "work", "q-later");
  f.cli(f.foreign, "add", "Deferred work", "--deliverable", "deferred");
  f.cli(f.foreign, "waiting", "deferred", "--for", "owner", "--reason", "In the future", "--not-before", "2099-01-01");
  f.cli(f.repo, "claim", "work");
  const { repositories } = await f.rpc(boardListRpc, { scope: { kind: "global" } });
  const { cards, later } = projectQueue(repositories);
  assert.deepEqual(cards.map((card) => card.kind === "question" ? card.question.id : card.wait.reason),
    ["q-stage", "q-rate", "Verify the handoff", "Confirm the rollout"]);
  assert.deepEqual(later.map(({ headline }) => headline), ["In the future", "Schedule this?"]);
  const live = ["claude", "codex"].flatMap((provider) => {
    const questions = [{ ...(provider === "codex" ? { id: "decision" } : {}), header: "Decision",
      question: "Proceed?", options: [{ label: "Proceed" }] }];
    return liveCards("fixture-host", { agent: {
      id: provider, provider, title: null, labels: { role: "Orchestrator" },
      pendingPermissions: [{
        provider, id: "approval", name: "Review plan", kind: "plan",
      }, {
        provider, id: "question", name: provider === "claude" ? "AskUserQuestion" : "request_user_input", kind: "question",
        input: { questions }, ...(provider === "codex" ? { metadata: { questions } } : {}),
      }],
    } });
  });
  const mixed = mergeQueue(cards, live);
  assert.deepEqual(live.filter(({ form }) => form).map(({ form }) => form?.provider), ["claude", "codex"]);
  assert.deepEqual(mixed.map((card) => card.kind === "live" ? card.requestKind : card.kind),
    ["question", "question", "question", "question", "plan", "plan", "wait", "wait"]);
  assert.equal(queueTurn(mixed.slice(2), new Set([live[1].key])).card, live[3]);
  const before = await readFile(f.argvLog, "utf8");
  const skipped = new Set([cards[0].key]);
  assert.deepEqual(queueTurn(cards, skipped), { card: cards[1], skippedCount: 1 });
  assert.deepEqual(queueTurn(cards, new Set()), { card: cards[0], skippedCount: 0 });
  const unavailable = { ...cards[2], repo: { ...cards[2].repo, projectId: null } };
  const remaining = [unavailable, cards[3]];
  assert.equal(queueTurn(remaining, new Set()).card, unavailable);
  assert.equal(queueTurn(remaining, new Set([unavailable.key])).card, cards[3]);
  assert.equal(queueTurn(remaining, new Set()).card, unavailable);
  assert.equal(await readFile(f.argvLog, "utf8"), before);
  const wait = cards[3];
  assert.equal(wait.kind, "wait");
  await assert.rejects(f.rpc(boardQueueActionRpc, {
    ...f.target, revision: wait.item.updated_at, kind: "done", waitSince: wait.wait.since,
  }), /mark the wait done/);
  f.cli(f.repo, "done", "work");
  assert.equal((await f.rpc(boardShowRpc, f.target)).item.status, "done");
});

test("Queue puts linked owner decisions first and separates questions being checked", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "ask", "work", "Choose rollout timing.", "--id", "q-rollout", "--by", "reviewer");
  f.cli(f.repo, "with-owner", "work", "q-rollout");
  f.cli(f.repo, "ask", "work", "Do we still need this?", "--id", "q-check", "--by", "reviewer");
  f.cli(f.repo, "with-owner", "work", "q-check");
  f.cli(f.repo, "waiting", "work", "--reason", "Decide rollout timing", "--question", "q-rollout");
  const { repositories, workspaces } = await f.rpc(boardListRpc, { scope: { kind: "global" } });
  const repo = repositories.find(({ repository_key }) => repository_key === f.target.repositoryKey)!;
  const [item] = repo.items;
  const check = item.questions.find(({ id }) => id === "q-check")!;
  Object.assign(check, { agent_check: {
    state: "checking", reference: "check-1", since: "2026-01-01T00:00:00Z", deadline: "2026-01-01T01:00:00Z",
  } });
  const projection = projectQueue(repositories);
  assert.deepEqual(projection.cards.flatMap((card) => card.kind === "question" ? [card.question.id] : []),
    ["q-rollout", "q-rate"]);
  assert.deepEqual(projection.checking.map(({ question }) => question.id), ["q-check"]);
  assert.equal(projection.later.length, 0);
  const closed = item.questions.find(({ id }) => id === "q-rate")!;
  Object.assign(closed, { state: "resolved", resolution: {
    at: "2026-01-01T00:00:00Z", note: "Superseded by q-rollout", superseded_by: "q-rollout",
  } });
  const updated = projectQueue(repositories);
  assert.deepEqual(updated.history.map(({ question }) => question.id), ["q-rate"]);
  const live = liveCards("fixture-host", { agent: {
    id: "operator", provider: "codex", title: null, labels: {}, workspaceId: "main",
    pendingPermissions: [{ provider: "codex", id: "approval", name: "Review plan", kind: "plan" }],
  }, project: { projectName: "Different name", projectKey: "ignored" } });
  const attention = queueAttention(repositories, workspaces ?? [], mergeQueue(updated.cards, live), updated.later);
  assert.equal(attention.waiting, 2);
  assert.equal(attention.later, 0);
  assert.deepEqual(attention.projects, [{ key: repo.repository_key, label: repo.project, waiting: 2, later: 0, outside: 0 }]);
  assert.equal(attention.byWorkspace.get("main"), 1);
  assert.equal(attention.byWorkspace.get("linked"), 1);
  const board = { repositories, workspaces };
  const directory = { cards: live, complete: true };
  const first = queueSourceModel(board, directory);
  const remounted = queueSourceModel(board, directory);
  assert.equal(first, remounted);
  const updatedLive = queueSourceModel(board, { ...directory, cards: [] });
  assert.equal(updatedLive.projection, first.projection);
  assert.equal(updatedLive.attention.waiting, 1);
});

test("workspace badge, Queue and Goals count the same open owner requests", async (t) => {
  const { goalOverview } = await import("../client/goal-data");
  const f = await fixture(t);
  f.cli(f.repo, "goal", "create", "Release", "--id", "release");
  f.cli(f.repo, "goal", "attach", "release", "work");
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "waiting", "work", "--question", "q-rate", "--reason", "Decide rollout policy");
  f.cli(f.repo, "ask", "work", "Do we still need this?", "--id", "q-withdrawn", "--by", "reviewer");
  f.cli(f.repo, "with-owner", "work", "q-withdrawn");
  f.cli(f.repo, "withdraw", "work", "q-withdrawn", "--reason", "Question replaced by a release note");

  f.cli(f.linked, "add", "Design", "--deliverable", "design", "--goal-id", "release");
  f.cli(f.linked, "waiting", "design", "--for", "owner", "--reason", "Review the design");
  f.cli(f.linked, "claim", "design", "--by", "lead");
  f.cli(f.linked, "add", "Changelog", "--deliverable", "changelog", "--goal-id", "release");
  f.cli(f.linked, "waiting", "changelog", "--for", "owner", "--reason", "Review the changelog");
  f.cli(f.linked, "start", "changelog", "--next", "Finish the notes");

  const board = await f.rpc(boardListRpc, { scope: { kind: "global" }, queue: true });
  const { boardCards, attention } = queueSourceModel(board, { cards: [], complete: true });
  const { repositories } = await f.rpc(boardGoalListRpc, { scope: { kind: "global" } });
  const goals = goalOverview(repositories, Date.now());
  const release = goals.groups.flatMap(({ rows }) => rows).find(({ goal }) => goal.id === "release")!;

  assert.deepEqual(boardCards.map((card) => card.kind === "question" ? card.question.id : card.item.deliverable),
    ["q-rate", "design"]);
  assert.deepEqual(release.asks.map(({ question, item }) => question?.id ?? item.deliverable), ["q-rate", "design"]);
  assert.equal(attention.byWorkspace.get("linked"), 2);
  assert.equal(attention.waiting, 2);
  assert.equal(attention.projects.find(({ key }) => key === f.target.repositoryKey)?.waiting, 2);
  assert.equal(goals.waiting.length, 2);
});

test("Queue, workspace and Goals count one review group alongside due check-ins", async (t) => {
  const { goalOverview } = await import("../client/goal-data");
  const f = await fixture(t);
  const scope = { kind: "global" } as const;
  const board = await BoardCli.forRequest();
  for (const id of ["first", "second"]) {
    f.cli(f.repo, "goal", "create", id, "--id", id, "--step", "Confirm outcome");
    const goal = (await board.goals(f.repo)).goals.find((row) => row.id === id)!;
    f.cli(f.repo, "goal", "step", "complete", id, goal.steps[0].id);
  }
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "add", "Ship change", "--deliverable", "ship");
  f.cli(f.repo, "start-after", "ship", "--item", "work");
  f.cli(f.repo, "waiting", "ship", "--waiting-on", "Vendor", "--check-in", "1d", "--reason", "Confirm timings");

  const data = await f.rpc(boardListRpc, { scope, queue: true });
  const { repositories } = await f.rpc(boardGoalListRpc, { scope });
  const live = { cards: [], complete: true };
  const before = queueSourceModel(data, live, true, Date.now());
  const at = Date.parse(before.projection.outside[0].wait.next_check_in_at);
  const due = queueSourceModel(data, live, true, at, repositories);
  const goals = goalOverview(repositories, at);
  assert.deepEqual(due.reviews.map(({ goal }) => goal.id).sort(), ["first", "second"]);
  assert.equal(goals.review.length, 2);
  assert.equal(goals.outside, 1);
  assert.equal(goals.waiting[0].unlocks, "This item holds up Ship change");
  assert.equal(goals.attention, 3);
  assert.equal(due.attention.waiting, goals.attention);
  assert.equal(due.attention.projects.find(({ key }) => key === f.target.repositoryKey)?.waiting, goals.attention);
  assert.equal([...due.attention.byWorkspace.values()].reduce((sum, count) => sum + count, 0), goals.attention);
});

test("offline Queue keeps cached standalone waits without stale live requests or false empty states", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Confirm the rollout");
  const board = await f.rpc(boardListRpc, { scope: { kind: "global" }, queue: true });
  const cards = liveCards("fixture-host", { agent: {
    id: "operator", provider: "codex", title: null, labels: {}, workspaceId: "main",
    pendingPermissions: [{ provider: "codex", id: "approval", name: "Review plan", kind: "plan" }],
  } });
  const live = { cards, complete: true };
  const ready = { isSuccess: true, isPending: false, isFetching: false };
  assert.equal(queueSourceModel(board, live).attention.waiting, 2);
  const offline = queueSourceModel(board, live, false);
  assert.deepEqual(offline.boardCards.map(({ kind }) => kind), ["wait"]);
  assert.equal(offline.attention.waiting, 1);
  assert.equal(queueConnectionState(false, ready, live), "offline");
  const reconnecting = { cards: [], complete: false };
  assert.equal(queueSourceModel(board, reconnecting).attention.waiting, 1);
  assert.equal(queueConnectionState(true, ready, reconnecting), "loading");
  assert.equal(queueConnectionState(true, ready, { ...reconnecting, error: new Error() }), "incomplete");
  assert.equal(queueConnectionState(true, { ...ready, isSuccess: false }, live), "incomplete");
  assert.equal(queueConnectionState(true, ready, live), "ready");
});

test("global Queue scans the workspace catalog once and assigns no board badge for aliased checkout roots", async (t) => {
  const f = await fixture(t);
  const alias = join(f.base, "linked-alias");
  const nested = join(f.linked, "nested");
  await symlink(f.linked, alias, "dir");
  await mkdir(nested);
  const linkedWorkspace = f.workspaces.get("linked")!;
  f.workspaces.set("alias", { ...linkedWorkspace, id: "alias", workspaceDirectory: alias });
  f.workspaces.set("nested", { ...linkedWorkspace, id: "nested", workspaceDirectory: nested });
  f.cli(f.repo, "with-owner", "work", "q-rate");
  let projectScans = 0;
  let workspacePages = 0;
  f.hooks.onProjectList = () => { projectScans++; };
  f.hooks.onWorkspaceList = () => { workspacePages++; };
  const board = await f.rpc(boardListRpc, { scope: { kind: "global" }, queue: true });
  assert.equal(projectScans, 1);
  assert.equal(workspacePages, 2);
  assert.equal(board.workspaces?.find(({ workspaceId }) => workspaceId === "alias")?.cwd, f.linked);
  assert.ok(!board.workspaces?.some(({ workspaceId }) => workspaceId === "nested"));
  const attention = queueSourceModel(board, { cards: [], complete: true }).attention;
  assert.equal(attention.waiting, 1);
  assert.equal(attention.byWorkspace.get("linked"), undefined);
  assert.equal(attention.byWorkspace.get("alias"), undefined);
});

test("fresh checking state rejects Board answer preview, answer, and deferral before any side effects", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "with-owner", "work", "q-rate");
  const answer = { ...await f.actionTarget(), kind: "answer", questionId: "q-rate" } as const;
  const confirmedRecipients = await f.confirmation(answer);
  const { item } = await f.rpc(boardShowRpc, f.target);
  assert.equal(item.updated_at, answer.revision);
  // Simulate the effective read from the CLI arriving after the owner's earlier preview.
  const [storedQuestion] = item.questions;
  storedQuestion.agent_check = {
    state: "checking", reference: "q-follow-up", since: "2026-01-01T00:00:00Z", deadline: "2026-01-01T01:00:00Z",
  };
  await writeFile(join(f.bin, "checking-item.json"), JSON.stringify({ item }));
  await writeFile(join(f.bin, "agent-kit"), [
    "#!/bin/sh",
    "printf '%s\\0' \"$@\" >> \"$WORK_BOARD_TEST_ARGV\"",
    "if [ \"$1 $2\" = 'board show' ]; then exec cat \"${0%/*}/checking-item.json\"; fi",
    "exec \"$WORK_BOARD_TEST_CLI\" \"$@\"",
    "",
  ].join("\n"), { mode: 0o700 });
  f.hooks.onRefresh = () => assert.fail("Checking question resolved a recipient");
  const initial = await readFile(f.argvLog, "utf8");
  const checking = /agent is checking whether this question is still needed/;
  await assert.rejects(f.rpc(boardPreviewRpc, answer), checking);
  await assert.rejects(f.rpc(boardActionRpc, { ...answer, text: "Per-IP", confirmedRecipients }), checking);
  await assert.rejects(f.rpc(boardQueueActionRpc, {
    ...f.target, revision: answer.revision, kind: "defer-question", questionId: "q-rate", notBefore: "2099-01-02",
  }), checking);
  const trace = (await readFile(f.argvLog, "utf8")).slice(initial.length);
  assert.equal(trace, "board\0show\0work\0--json\0".repeat(3));
  assert.deepEqual(f.messages, []);
});

test("Queue headings keep legacy text and render sequential lettered parts", () => {
  assert.deepEqual(questionCopy({ text: "Choose (a) the date and (b) the time?" }),
    { headline: "Choose", details: "", parts: ["the date", "the time?"] });
  assert.deepEqual(questionCopy({ headline: "Choose a schedule", text: "Timing (a) earliest; (b) latest" }),
    { headline: "Choose a schedule", details: "Timing", parts: ["earliest", "latest"] });
  assert.deepEqual(questionCopy({ headline: "Approve review", text:
    "Review [the notes](notes.md)\n(a) Check [part (b) evidence](evidence.md)\n(b) Confirm [the logs](logs.md)" }),
  { headline: "Approve review", details: "Review [the notes](notes.md)",
    parts: ["Check [part (b) evidence](evidence.md)", "Confirm [the logs](logs.md)"] });
  assert.deepEqual(questionCopy({ text: "Preserve item (a) for later." }),
    { headline: "Preserve item (a) for later.", details: "", parts: [] });
  assert.deepEqual(questionCopy({ headline: "Approve the layout?", text:
    "Compare the options. (a) Start here (b) Check this (c) Confirm timing (d) Extra evidence\n\nLocal preview: http://127.0.0.1:8401" }),
  { headline: "Approve the layout?", details: "Compare the options.\n\n(d) Extra evidence\n\nLocal preview: http://127.0.0.1:8401",
    parts: ["Start here", "Check this", "Confirm timing"] });
  assert.deepEqual(questionCopy({ text: "Approve the layout. Evidence is at file:///tmp/example." }),
    { headline: "Approve the layout.", details: "Evidence is at file:///tmp/example.", parts: [] });
});

for (const [mode, providers] of [
  ["Claude-only", ["claude", "claude"]],
  ["Codex-only", ["codex", "codex"]],
  ["mixed", ["claude", "codex"]],
] as const) {
  test(`standalone owner wait starts once and reopens its chat (${mode})`, async (t) => {
    const f = await fixture(t);
    const orchestrator = f.agents.get("parent")!;
    orchestrator.provider = providers[1];
    f.agents.get("lead")!.provider = providers[0];
    f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Work through a setup together");
    const { item } = await f.rpc(boardShowRpc, f.target);
    const input = { ...f.target, revision: item.updated_at, waitSince: item.owner_wait!.since };
    orchestrator.labels.role = "Lead";
    await assert.rejects(f.rpc(boardDiscussionRpc, input), /No unique Orchestrator/);
    assert.equal(f.messages.slice().length, 0);
    orchestrator.labels.role = "Orchestrator";

    let release!: () => void;
    const holding = new Promise<void>((resolve) => { release = resolve; });
    let entered!: () => void;
    const sending = new Promise<void>((resolve) => { entered = resolve; });
    f.hooks.onSend = async () => { entered(); await holding; };
    const started = f.rpc(boardDiscussionRpc, input);
    try {
      await Promise.race([sending, started]);
      await assert.rejects(f.rpc(boardDiscussionRpc, input), /already in progress/);
    } finally {
      release();
    }
    const result = await started;
    assert.equal(result.agentId, "parent");
    assert.equal(result.item.owner_wait?.since, input.waitSince);
    assert.equal(result.item.delivery_receipts.at(-1)?.recipients[0].status, "accepted");
    assert.deepEqual(f.deliveryBehaviors, ["queue"]);
    assert.equal(f.messages.length, 1);
    assert.match(f.messages[0][1], /Deliverable:.*\nReason: "Work through a setup together"/);
    assert.ok(f.messages[0][1].includes(`Waiting since: ${input.waitSince}`));
    assert.equal((await f.rpc(boardDiscussionRpc, input)).agentId, "parent");
    assert.equal(f.messages.length, 1);

    const queue = await f.rpc(boardListRpc, { scope: { kind: "global" }, queue: true });
    const waiting = projectQueue(queue.repositories).cards.find(({ kind }) => kind === "wait");
    assert.equal(waiting?.item.delivery_receipts.at(-1)?.wait_since, input.waitSince);
    await f.rpc(boardQueueActionRpc, {
      ...input, revision: result.item.updated_at, kind: "defer-wait", notBefore: "2099-01-02",
    });
    const deferred = await f.rpc(boardListRpc, { scope: { kind: "global" }, queue: true });
    assert.ok(projectQueue(deferred.repositories).later.some(({ headline }) => headline === "Work through a setup together"));
    await assert.rejects(f.rpc(boardDiscussionRpc, input), /no longer waiting for the owner/);

    f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Review the updated setup", "--check-in", "2h");
    const renewed = await f.rpc(boardShowRpc, f.target);
    assert.equal(renewed.item.owner_wait?.since, input.waitSince);
    assert.equal(renewed.item.owner_wait?.not_before_input, "2099-01-02");
    await assert.rejects(f.rpc(boardDiscussionRpc, input), /no longer waiting for the owner/);
    assert.equal(f.messages.length, 1);

    f.cli(f.repo, "start", "work", "--next", "Prepare the next setup");
    f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Work through a different setup together");
    await assert.rejects(f.rpc(boardDiscussionRpc, input), /no longer waiting for the owner/);
    const fresh = await f.rpc(boardShowRpc, f.target);
    const current = { ...f.target, revision: fresh.item.updated_at, waitSince: fresh.item.owner_wait!.since };
    const restarted = await f.rpc(boardDiscussionRpc, current);
    assert.equal(restarted.agentId, "parent");
    assert.deepEqual(f.messages.map(([recipient]) => recipient), ["parent", "parent"]);
    const finished = await f.rpc(boardQueueActionRpc, { ...current, revision: restarted.item.updated_at, kind: "done" });
    assert.equal(finished.item.status, "done");
  });
}

test("standalone owner wait renewal during recipient verification prevents the old send", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Start the original setup");
  const { item } = await f.rpc(boardShowRpc, f.target);
  const input = { ...f.target, revision: item.updated_at, waitSince: item.owner_wait!.since };
  let refreshes = 0;
  f.hooks.onRefresh = (id) => {
    if (id === "parent" && ++refreshes === 2) {
      f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Start the replacement setup");
    }
  };
  await assert.rejects(f.rpc(boardDiscussionRpc, input), /This to-do changed before the context could be sent/);
  const replaced = await f.rpc(boardShowRpc, f.target);
  assert.equal(replaced.item.owner_wait?.reason, "Start the replacement setup");
  assert.equal(replaced.item.owner_wait?.since, input.waitSince);
  assert.deepEqual(replaced.item.delivery_receipts, []);
  assert.equal(f.messages.length, 0);
  const retry = await f.rpc(boardDiscussionRpc, { ...input, revision: replaced.item.updated_at });
  assert.equal(retry.agentId, "parent");
  assert.equal(f.messages.length, 1);
  assert.match(f.messages[0][1], /Reason: "Start the replacement setup"/);
});

test("standalone owner wait reopens persisted pending and unconfirmed receipts without resending", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Start the setup");
  const { item } = await f.rpc(boardShowRpc, f.target);
  const input = { ...f.target, revision: item.updated_at, waitSince: item.owner_wait!.since };
  const payload = JSON.stringify({ by: "Casey", delivery_plan: [
    { kind: "primary", agentId: "parent", workspaceId: "main", title: "Orchestrator", message: "Start the setup" },
  ] });
  const planned = JSON.parse(execFileSync(join(kit, "agent-kit"), [
    "board", "discuss", "work", "--if-owner-wait-since", input.waitSince, "--repository-key", input.repositoryKey,
    "--if-updated-at", input.revision, "--payload-stdin", "--json",
  ], { cwd: f.repo, input: payload, encoding: "utf8", timeout: 5000 })) as { receipt_id: string };
  const pending = await f.rpc(boardDiscussionRpc, input);
  assert.equal(pending.agentId, "parent");
  assert.equal(pending.item.delivery_receipts.at(-1)?.recipients[0].status, "pending");
  f.cli(f.repo, "delivery", "work", planned.receipt_id, "parent", "unconfirmed", "--repository-key", input.repositoryKey);
  const unconfirmed = await f.rpc(boardDiscussionRpc, input);
  assert.equal(unconfirmed.agentId, "parent");
  assert.equal(unconfirmed.item.delivery_receipts.at(-1)?.recipients[0].status, "unconfirmed");
  assert.equal(f.messages.length, 0);
});

test("discussion reports an accepted send when the receipt write hits a full process queue", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "waiting", "work", "--for", "owner", "Start the setup");
  const { item } = await f.rpc(boardShowRpc, f.target);
  const input = { ...f.target, revision: item.updated_at, waitSince: item.owner_wait!.since };
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  let processes: Promise<PromiseSettledResult<void>[]> | undefined;
  f.hooks.onSend = async () => {
    processes = Promise.allSettled(Array.from({ length: 36 }, () => runBoardProcess(() => held)));
  };
  try {
    const sent = await f.rpc(boardDiscussionRpc, input);
    assert.equal(sent.agentId, "parent");
    assert.equal(sent.unsavedDeliveryStatus, "accepted");
    assert.equal(sent.item.delivery_receipts.at(-1)?.recipients[0].status, "pending");
    assert.equal(f.messages.length, 1);
  } finally {
    release();
    await processes;
  }
  const reopened = await f.rpc(boardDiscussionRpc, input);
  assert.equal(reopened.agentId, "parent");
  assert.equal(reopened.item.delivery_receipts.at(-1)?.recipients[0].status, "pending");
  assert.equal(f.messages.length, 1);
});

test("standalone discussion can send once after a saturated pre-send check", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "waiting", "work", "--for", "owner", "Start the setup");
  const { item } = await f.rpc(boardShowRpc, f.target);
  const input = { ...f.target, revision: item.updated_at, waitSince: item.owner_wait!.since };
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  let processes: Promise<PromiseSettledResult<void>[]> | undefined;
  let refreshes = 0;
  f.hooks.onRefresh = (id) => {
    if (id === "parent" && ++refreshes === 2) {
      processes = Promise.allSettled(Array.from({ length: 36 }, () => runBoardProcess(() => held)));
    }
  };
  let failure: unknown;
  try {
    failure = await f.rpc(boardDiscussionRpc, input).then(() => null, (error: unknown) => error);
  } finally {
    release();
    await processes;
  }
  assert.ok(processes, "the second recipient refresh held all process slots and queue entries");
  assert.equal(f.messages.length, 0);
  const beforeRetry = await f.rpc(boardShowRpc, f.target);
  assert.deepEqual(beforeRetry.item.delivery_receipts, []);
  assert.match(String(failure), /The work board is busy/);

  const retried = await f.rpc(boardDiscussionRpc, input);
  assert.equal(retried.agentId, "parent");
  assert.equal(retried.item.delivery_receipts.at(-1)?.recipients[0].status, "accepted");
  await f.rpc(boardDiscussionRpc, input);
  assert.equal(f.messages.length, 1);
});

test("standalone owner wait retries a persisted not_sent receipt", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Start the setup");
  const { item } = await f.rpc(boardShowRpc, f.target);
  const input = { ...f.target, revision: item.updated_at, waitSince: item.owner_wait!.since };
  const cli = await BoardCli.forRequest();
  const planned = await cli.discuss(f.repo, input, [
    { kind: "primary", agentId: "parent", workspaceId: "main", title: "Orchestrator", message: "Start the setup" },
  ], "Casey");
  const notSent = await cli.recordDelivery(f.repo, input, planned.receipt_id, "parent", "not_sent");
  assert.equal(notSent.item.delivery_receipts.at(-1)?.recipients[0].status, "not_sent");
  assert.equal(f.messages.slice().length, 0);
  const retried = await f.rpc(boardDiscussionRpc, { ...input, revision: notSent.item.updated_at });
  assert.equal(retried.agentId, "parent");
  assert.equal(retried.item.delivery_receipts.at(-1)?.recipients[0].status, "accepted");
  assert.equal(f.messages.length, 1);
});

test("owner discussion verifies the orchestrator and a choice explanation is saved and delivered", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "ask", "work", "(a) Read the example (b) Check the result",
    "--headline", "Is [the new setup](file:///tmp/DESIGN.md) clear?", "--by", "reviewer", "--id", "q-design",
    "--choice", "Accept", "--choice", "Revise", "--free-text");
  f.cli(f.repo, "with-owner", "work", "q-design");
  f.cli(f.repo, "waiting", "work", "--reason", "Review the setup", "--question", "q-design",
    "--design-url", "http://127.0.0.1:8412/preview", "--design-workspace", "main");
  assert.throws(() => f.cli(f.repo, "answer", "work", "q-design", "--text", "Revise"), /requires an explanation/);
  assert.throws(() => f.cli(f.repo, "answer", "work", "q-design", "--other", "Revise"), /use the recorded choice/);
  const initial = { ...await f.actionTarget(), questionId: "q-design" };
  let release!: () => void;
  const hold = new Promise<void>((resolve) => { release = resolve; });
  let sending!: () => void;
  const started = new Promise<void>((resolve) => { sending = resolve; });
  f.hooks.onSend = async () => { sending(); await hold; };
  const first = f.rpc(boardDiscussionRpc, initial);
  try {
    await Promise.race([started, first]);
    await assert.rejects(f.rpc(boardDiscussionRpc, initial), /already in progress/);
  } finally {
    release();
  }
  const discussed = await first;
  assert.equal(discussed.agentId, "parent");
  const current = discussed.item.questions.find(({ id }) => id === initial.questionId)!;
  assert.equal(current.state, "with_owner");
  assert.ok(current.discussion_started_at);
  assert.equal(current.answer, null);
  assert.deepEqual(f.messages.map(([to]) => to), ["parent"]);
  assert.deepEqual(f.deliveryBehaviors, ["queue"]);
  assert.equal(discussed.item.delivery_receipts.find(({ kind }) => kind === "discuss")?.recipients[0].status, "accepted");
  assert.ok(f.messages[0][1].includes('"Is [the new setup](file:///tmp/DESIGN.md) clear?"\n- "Read the example"\n- "Check the result"'));
  assert.match(f.messages[0][1], /"Accept", "Revise" \(note required\)/);
  f.directory.push({ projectId: "mirror", projectRootPath: f.repo, projectKind: "git" });
  f.workspaces.set("mirror", { ...f.workspaces.get("main")!, id: "mirror", projectId: "mirror" });
  await assert.rejects(f.rpc(boardDiscussionRpc, { ...initial, scope: { kind: "workspace", workspaceId: "mirror" } }),
    /outside this Paseo project/);
  f.agents.get("reviewer")!.labels.role = "Orchestrator";
  await writeFile(f.machine, "[work_board]\nsend = false\n");
  assert.equal((await f.rpc(boardDiscussionRpc, initial)).agentId, "parent");
  await writeFile(f.machine, "[work_board]\nsend = true\n");
  delete f.agents.get("reviewer")!.labels.role;
  assert.equal(f.messages.length, 1);
  const answer = { ...f.target, revision: discussed.item.updated_at, questionId: initial.questionId, kind: "answer" as const };
  const confirmedRecipients = await f.confirmation(answer);
  await assert.rejects(f.rpc(boardActionRpc, { ...answer, confirmedRecipients, text: "Revise" }), /requires an explanation/);
  await assert.rejects(f.rpc(boardActionRpc, { ...answer, confirmedRecipients, text: "Revise", other: true }), /recorded choice/);
  await assert.rejects(f.rpc(boardActionRpc, { ...answer, confirmedRecipients, text: "revise" }), /recorded choice/);
  assert.equal(f.messages.length, 1);
  const { item } = await f.rpc(boardActionRpc, {
    ...answer, confirmedRecipients, text: "Revise", note: "Show one example.",
  });
  assert.equal(item.questions.find(({ id }) => id === initial.questionId)?.answer?.note, "Show one example.");
  assert.match(f.messages[1][1], /"Revise"\. Explanation: "Show one example\."\./);
  f.cli(f.repo, "with-owner", "work", "q-rate");
  let refreshes = 0;
  f.hooks.onRefresh = (id) => {
    if (id === "parent" && ++refreshes === 2) f.agents.get(id)!.labels.role = "Worker";
  };
  const relabeled = await f.rpc(boardDiscussionRpc, { ...await f.actionTarget(), questionId: "q-rate" });
  assert.equal(relabeled.agentId, null);
  assert.equal(f.messages.length, 2);
  assert.equal(relabeled.item.delivery_receipts.at(-1)?.recipients[0].status, "not_sent");
  f.agents.get("reviewer")!.labels.role = "Orchestrator";
  const retried = await f.rpc(boardDiscussionRpc, { ...await f.actionTarget(), questionId: "q-rate" });
  assert.equal(retried.agentId, "reviewer");
  assert.equal(retried.item.delivery_receipts.at(-1)?.recipients[0].status, "accepted");
  assert.deepEqual(f.messages.map(([to]) => to), ["parent", "reviewer", "reviewer"]);
});

test("Queue keeps a linked legacy question and its unconfirmed discussion available", async (t) => {
  const f = await fixture(t);
  const body = "Choose a step. (a) Merge PR 12. (b) Delay release.";
  f.cli(f.repo, "ask", "work", body, "--by", "reviewer", "--id", "q-layout", "--choice", "Accept");
  f.cli(f.repo, "waiting", "work", "--reason", "Decide if the layout is ready", "--question", "q-layout");
  const load = () => f.rpc(boardListRpc, { scope: { kind: "global" }, queue: true });
  const data = await load();
  const { projection, attention } = queueSourceModel(data, { cards: [], complete: true });
  assert.equal(attention.waiting, 1);
  const card = projection.cards[0];
  assert.equal(card.kind, "question");
  assert.equal(card.since, card.item.owner_wait?.since);
  assert.deepEqual(queueRequestCopy(card), {
    headline: "Choose a step.", details: "(a) Merge PR 12.", parts: ["Delay release."],
  });
  f.cli(f.repo, "claim", "work");
  assert.equal(queueSourceModel(await load(), { cards: [], complete: true }).attention.waiting, 0);
  assert.deepEqual((await f.rpc(boardAttentionRpc, {})).workspaces, []);
  f.cli(f.repo, "resume", "work");
  const { item: later } = await f.rpc(boardQueueActionRpc, {
    ...await f.actionTarget(), kind: "defer-question", questionId: "q-layout", notBefore: "2099-12-16",
  });
  assert.equal(later.questions.find(({ id }) => id === "q-layout")?.derived?.scheduled, true);
  f.cli(f.repo, "ask", "work", body, "--by", "reviewer", "--id", "q-replacement", "--choice", "Accept",
    "--supersedes", "q-layout");
  f.cli(f.repo, "with-owner", "work", "q-replacement");
  f.cli(f.repo, "waiting", "work", "--reason", "Decide if the layout is ready", "--question", "q-replacement",
    "--design-url", "http://127.0.0.1:8401/preview", "--design-workspace", "main");
  f.sendFailures.add("parent");
  const input = { ...await f.actionTarget(), questionId: "q-replacement" };
  await f.rpc(boardDiscussionRpc, input);
  await f.rpc(boardDiscussionRpc, input);
  assert.equal(f.messages.length, 1);
  assert.match(f.messages[0][1], /Preview: "http:\/\/127\.0\.0\.1:8401\/preview"/);
  assert.match(f.messages[0][1], /Background: "\(a\) Merge PR 12\."/);
  assert.deepEqual(f.deliveryBehaviors, ["queue"]);
  const refreshed = queueSourceModel(await load(), { cards: [], complete: true });
  assert.equal(refreshed.attention.waiting, 1);
  const current = refreshed.projection.cards[0];
  assert.equal(current.kind, "question");
  assert.equal(current.question.discussion_started_at, undefined);
  assert.equal(current.item.delivery_receipts.find(({ kind }) => kind === "discuss")?.recipients[0].status, "unconfirmed");
});

test("global Queue can read a historical preview served from a lower port", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "ask", "work", "Review the example.\n\nLocal preview: http://127.0.0.1:3000\nTailnet preview unavailable: Local server only",
    "--by", "reviewer", "--id", "q-legacy");
  f.cli(f.repo, "with-owner", "work", "q-legacy");
  const { repositories } = await f.rpc(boardListRpc, { scope: { kind: "global" }, queue: true });
  const { cards } = projectQueue(repositories);
  const row = cards.find((card) => card.kind === "question" && card.question.id === "q-legacy");
  assert.equal(row?.kind, "question");
  assert.equal(row.question.preview?.local_url, "http://127.0.0.1:3000");
});

test("outside waits stay visible in compact Queue data and reject owner actions", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Confirm the sign layout");
  f.cli(f.repo, "with-owner", "work", "q-rate");
  const answer = { ...await f.actionTarget(), kind: "answer", questionId: "q-rate" } as const;
  const confirmedRecipients = await f.confirmation(answer);
  f.cli(f.repo, "waiting", "work", "--question", "q-rate", "--waiting-on", "Print shop", "--check-in", "3d");
  f.cli(f.repo, "question-note", "work", "q-rate", "--note", "Check the latest proof");
  f.cli(f.foreign, "waiting", "work", "--reason", "Confirm room access", "--waiting-on", "Venue desk", "--check-in", "1d");
  const current = await f.actionTarget();
  const data = await f.rpc(boardListRpc, { scope: { kind: "global" }, queue: true });
  const { projection, attention } = queueSourceModel(data, { cards: [], complete: true });
  assert.deepEqual(projection.outside.map((row) => [row.wait.person, row.question?.id]), [
    ["Venue desk", undefined], ["Print shop", "q-rate"],
  ]);
  assert.equal(attention.waiting, 1);
  assert.equal(attention.projects.filter(({ waiting, outside }) => waiting === 0 && outside === 1).length, 1);
  assert.deepEqual(await f.rpc(boardAttentionRpc, {}), {
    workspaces: [{ workspaceId: "linked", count: 1 }, { workspaceId: "main", count: 1 }],
    next_activation: projection.outside[0].wait.next_check_in_at,
  });
  const question = projection.outside[1].question!;
  assert.ok(question.global_id);
  assert.ok(question.origin_host);
  assert.deepEqual(question.recipient_identity, { kind: "outside", name: "Print shop" });
  assert.equal(question.notes?.[0].text, "Check the latest proof");

  f.hooks.onRefresh = () => assert.fail("Outside wait resolved an answer recipient");
  const outside = /waiting on someone else/;
  await assert.rejects(f.rpc(boardPreviewRpc, { ...answer, ...current }), outside);
  await assert.rejects(f.rpc(boardActionRpc, { ...answer, ...current, text: "Per-IP", confirmedRecipients }), outside);
  await assert.rejects(f.rpc(boardQueueActionRpc, {
    ...current, kind: "defer-question", questionId: "q-rate", notBefore: "2099-01-02",
  }), outside);
  const wait = projection.cards.find(({ kind }) => kind === "wait");
  assert.ok(wait?.kind === "wait");
  await assert.rejects(f.rpc(boardQueueActionRpc, { ...current, kind: "done", waitSince: wait.wait.since }),
    /active outside waits/);
  assert.deepEqual(f.messages, []);

  f.cli(f.repo, "outside-answer", "work", "q-rate", "--text", "Either layout is printable", "--handoff");
  const after = projectQueue((await f.rpc(boardListRpc, { scope: { kind: "global" }, queue: true })).repositories);
  assert.equal(after.outside.length, 1);
  const returned = after.cards.find(({ kind }) => kind === "question");
  assert.ok(returned?.kind === "question");
  assert.equal(returned.question.outside_answers?.[0].text, "Either layout is printable");
});

test("design review waits stay attached to their exact owner question and open only in the selected workspace", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.foreign, "waiting", "work", "--for", "owner", "--reason", "Ordinary owner wait");
  assert.throws(() => f.cli(f.repo, "waiting", "work", "--reason", "Review design", "--question", "q-rate",
    "--design-url", "HTTP://127.0.0.1:8400/mockup/index.html", "--design-workspace", "workspace-local"),
  (error: unknown) => error instanceof Error && "stderr" in error
    && String(error.stderr).includes("unsafe design URL"));
  const beforeReview = await f.rpc(boardListRpc, { scope: { kind: "global" } });
  const ordinary = beforeReview.repositories.flatMap(({ items }) => items)
    .find(({ owner_wait }) => owner_wait?.reason === "Ordinary owner wait");
  assert.ok(ordinary);
  assert.ok(ordinary.owner_wait);
  assert.equal(ordinary.owner_wait.reason, "Ordinary owner wait");
  assert.equal(ordinary.owner_wait.design_url, undefined);

  f.cli(f.repo, "waiting", "work", "--reason", "Review design", "--question", "q-rate",
    "--design-url", "http://127.0.0.1:8400/mockup/index.html?mode=review#board",
    "--design-workspace", "workspace-local");

  const { repositories } = await f.rpc(boardListRpc, { scope: { kind: "global" } });
  const { cards } = projectQueue(repositories);
  const card = cards.find((candidate) => candidate.kind === "question" && candidate.question.id === "q-rate");
  assert.ok(card);
  assert.equal(card.kind, "question");
  assert.equal(card.question.id, "q-rate");
  const ordinaryWaitCard = cards.find((candidate) => candidate.kind === "wait"
    && candidate.wait.reason === "Ordinary owner wait");
  assert.ok(ordinaryWaitCard);
  assert.equal(ordinaryWaitCard.kind, "wait");
  assert.equal(card.item.derived.owner_wait_suppressed, true);
  assert.equal(visibleOwnerWait(card.item), null);
  const ownerWait = card.item.owner_wait;
  assert.ok(ownerWait);
  assert.equal(ownerWait.question_id, card.question.id);
  assert.equal(ownerWait.design_url, "http://127.0.0.1:8400/mockup/index.html?mode=review#board");
  assert.equal(ownerWait.design_workspace, "workspace-local");
  const review = linkedDesignReview(card.question.id, ownerWait);
  assert.deepEqual(review, { url: ownerWait.design_url, workspaceId: "workspace-local" });
  assert.equal(linkedDesignReview("q-other", ownerWait), null);

  type WorkspaceBrowserInput = Parameters<NonNullable<NonNullable<PluginScreenProps["navigation"]>["openBrowser"]>>[0];
  const calls: WorkspaceBrowserInput[] = [];
  assert.ok(review);
  const navigation: NonNullable<PluginScreenProps["navigation"]> = {
    openAgent: () => {},
    openWorkspace: () => {},
    openBrowser: (input) => { calls.push(input); },
  };
  openDesignReview(navigation, review, "selected-host");
  assert.deepEqual(calls, [{ url: review.url, workspaceId: review.workspaceId, serverId: "selected-host" }]);
  const scoped = reviewWorkspaceFromParams({ workspaceId: "current-workspace" }, "selected-host");
  openDesignReview(navigation, review, "selected-host", scoped);
  assert.deepEqual(calls.at(-1), { url: review.url, workspaceId: "current-workspace", serverId: "selected-host" });
  const sidebar = reviewWorkspaceFromParams({
    reviewWorkspaceId: "sidebar-workspace", reviewServerId: "sidebar-host",
  }, "selected-host");
  openDesignReview(navigation, review, "selected-host", sidebar);
  assert.deepEqual(calls.at(-1), { url: review.url, workspaceId: "sidebar-workspace", serverId: "sidebar-host" });
  assert.equal(reviewWorkspaceFromParams({}, "selected-host"), undefined);
  assert.throws(() => openDesignReview(undefined, review, "selected-host"), /workspace browser is unavailable/i);
  const unavailableWorkspace: NonNullable<PluginScreenProps["navigation"]> = {
    openAgent: () => {},
    openWorkspace: () => {},
    openBrowser: () => { throw new Error("Workspace is unavailable on the requested host."); },
  };
  assert.throws(() => openDesignReview(unavailableWorkspace, review, "selected-host"), /workspace is unavailable/i);

  const legacy = { ...card.item, owner_wait: { for: "Owner", reason: "Review", since: ownerWait.since } };
  assert.equal(boardItem.parse(legacy).owner_wait?.design_url, undefined);
  assert.equal(boardItem.parse(legacy).owner_wait?.design_workspace, undefined);
  assert.throws(() => boardItem.parse({ ...card.item, owner_wait: { ...ownerWait,
    design_url: "http://example.test:8400/mockup" } }));
  const tailnetUrl = "https://host.example.ts.net:8401/mockup";
  const tailnetWait = boardItem.parse({ ...card.item, owner_wait: { ...ownerWait, design_url: tailnetUrl } }).owner_wait;
  const tailnetReview = linkedDesignReview(card.question.id, tailnetWait);
  assert.ok(tailnetReview);
  openDesignReview(navigation, tailnetReview, "selected-host");
  assert.deepEqual(calls.at(-1), { url: tailnetUrl, workspaceId: "workspace-local", serverId: "selected-host" });
  for (const design_url of ["https://example.test:8401/mockup", "https://host.example.ts.net:08401/mockup",
    "https://account@host.example.ts.net:8401/mockup"]) {
    assert.throws(() => boardItem.parse({ ...card.item, owner_wait: { ...ownerWait, design_url } }));
  }
});

test("Queue routes through the main project and answers an asker in a separate linked worktree project", async (t) => {
  const f = await fixture(t);
  for (const [index, path] of [f.linked, join(f.base, "second linked tree")].entries()) {
    if (index > 0) f.execute("git", f.repo, "worktree", "add", "--detach", path);
    f.directory.unshift({ projectId: `linked-${index}`, projectRootPath: path, projectKind: "git" });
  }
  f.workspaces.get("linked")!.projectId = "linked-0";
  f.cli(f.linked, "with-owner", "work", "q-rate");
  const scope = { kind: "global" } as const;
  const list = () => f.rpc(boardListRpc, { scope, queue: true });
  const board = await list();
  const { cards: [card] } = projectQueue(board.repositories);
  assert.equal(card.kind, "question");
  assert.equal(card.repo.projectId, "project");
  const { attention } = queueSourceModel(board, { cards: [], complete: true });
  assert.equal(attention.projectForCard.get(card.key)?.key, f.target.repositoryKey);
  assert.equal(attention.byWorkspace.get("linked"), 1);
  assert.deepEqual(board.workspaces?.find(({ workspaceId }) => workspaceId === "linked"),
    { workspaceId: "linked", repositoryKey: f.target.repositoryKey, cwd: f.linked });

  const request = { ...f.target, scope, revision: card.item.updated_at, kind: "answer", questionId: card.question.id } as const;
  const confirmedRecipients = await f.confirmation(request);
  assert.deepEqual(confirmedRecipients, [{ kind: "primary", agentId: "reviewer" }]);
  const result = await f.rpc(boardActionRpc, { ...request, confirmedRecipients, text: card.question.choices[1] });
  assert.equal(result.item.questions[0].answer?.text, "Per-account");
  assert.equal(result.deliveries[0].status, "accepted");
  assert.deepEqual(f.messages.map(([agentId]) => agentId), ["reviewer"]);
  assert.deepEqual(projectQueue((await list()).repositories).cards, []);
});

test("global Queue rejects an asker whose workspace checkout cannot be verified for the repository", async (t) => {
  const f = await fixture(t);
  f.cli(f.linked, "with-owner", "work", "q-rate");
  f.directory.push({ projectId: "linked-project", projectRootPath: f.linked, projectKind: "git" });
  const scope = { kind: "global" } as const;
  const { cards: [card] } = projectQueue((await f.rpc(boardListRpc, { scope, queue: true })).repositories);
  assert.equal(card.kind, "question");
  const request = { ...f.target, scope, revision: card.item.updated_at, kind: "answer", questionId: card.question.id } as const;
  const confirmedRecipients = await f.confirmation(request);
  const askerWorkspace = f.workspaces.get("linked")!;
  askerWorkspace.projectId = "linked-project";

  for (const workspaceDirectory of [f.foreign, join(f.base, "missing")]) {
    askerWorkspace.workspaceDirectory = workspaceDirectory;
    await assert.rejects(f.rpc(boardPreviewRpc, request), /outside this board repository/);
    await assert.rejects(f.rpc(boardActionRpc, { ...request, confirmedRecipients, text: "Per-IP" }), /outside this board repository/);
  }
  askerWorkspace.workspaceDirectory = f.linked;
  f.agents.get("reviewer")!.cwd = f.foreign;
  await assert.rejects(f.rpc(boardPreviewRpc, request), /outside this board repository/);
  assert.equal((await f.rpc(boardShowRpc, { ...f.target, scope })).item.updated_at, request.revision);
  assert.deepEqual(f.messages, []);
});

test("global routing keeps two projects rooted at the main checkout ambiguous", async (t) => {
  const f = await fixture(t);
  const alias = join(f.base, "main alias");
  await symlink(f.repo, alias);
  f.directory.push({ projectId: "duplicate", projectRootPath: alias, projectKind: "git" });
  const scope = { kind: "global" } as const;
  const { repositories } = await f.rpc(boardListRpc, { scope, queue: true });
  assert.equal(repositories.find(({ repository_key }) => repository_key === f.target.repositoryKey)?.projectId, null);
  await assert.rejects(f.rpc(boardShowRpc, { ...f.target, scope }), /unique Paseo project/);
});

test("global routing stays ambiguous when a matched project's root cannot be checked", async (t) => {
  const f = await fixture(t);
  const alias = join(f.base, "main alias");
  await symlink(f.repo, alias);
  f.directory.push({ projectId: "duplicate", projectRootPath: alias, projectKind: "git" });
  f.workspaces.set("duplicate-linked", { ...f.workspaces.get("linked")!, id: "duplicate-linked", projectId: "duplicate" });

  const checkoutIdentities = BoardCli.prototype.checkoutIdentities;
  t.mock.method(BoardCli.prototype, "checkoutIdentities", async function (this: BoardCli, ...args: Parameters<typeof checkoutIdentities>) {
    const checked = await checkoutIdentities.apply(this, args);
    if (checked.has(alias)) checked.set(alias, null);
    return checked;
  });
  const scope = { kind: "global" } as const;
  const { repositories } = await f.rpc(boardListRpc, { scope, queue: true });
  assert.equal(repositories.find(({ repository_key }) => repository_key === f.target.repositoryKey)?.projectId, null);
  await assert.rejects(f.rpc(boardShowRpc, { ...f.target, scope }), /unique Paseo project/);
});

test("Queue answers a choice through the asking agent and derives Shipped on reload", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "with-owner", "work", "q-rate");
  const scope = { kind: "global" } as const;
  const global = () => f.rpc(boardListRpc, { scope });
  const { cards: [card] } = projectQueue((await global()).repositories);
  assert.equal(card.kind, "question");
  const target = { scope, repositoryKey: card.repo.repository_key, deliverable: card.item.deliverable };
  assert.equal((await f.rpc(boardChatRpc, { ...target,
    destination: { kind: "asker", questionId: card.question.id } })).agentId, "reviewer");
  const request = { ...target, revision: card.item.updated_at, kind: "answer", questionId: card.question.id } as const;
  const confirmedRecipients = await f.confirmation(request);
  const result = await f.rpc(boardActionRpc, { ...request, confirmedRecipients, text: card.question.choices[1] });
  assert.equal(result.item.questions[0].answer?.text, "Per-account");
  assert.equal(f.messages.length, 1);
  const answered = projectQueue((await global()).repositories);
  assert.deepEqual(answered.cards, []);
  assert.equal(answered.answers[0].delivery, "Answer sent");
  assert.equal(answered.answers[0].shipped, false);
  f.cli(f.repo, "done", "work");
  const shipped = projectQueue((await global()).repositories);
  assert.equal(shipped.answers[0].shipped, true);
  assert.equal(shipped.answers[0].delivery, answered.answers[0].delivery);
});

test("answer routing sends only to the asker in Claude-only, Codex-only, and mixed projects", async (t) => {
  const f = await fixture(t);
  const scope = { kind: "global" } as const;
  const cases = [
    ["claude", "claude"], ["codex", "codex"], ["claude", "codex"], ["codex", "claude"],
  ] as const;
  for (const [asker, other] of cases) {
    f.agents.get("reviewer")!.provider = asker;
    f.agents.get("lead")!.provider = other;
    f.agents.get("parent")!.provider = other;
    const questionId = `q-${asker}-${other}`;
    f.cli(f.repo, "ask", "work", "Which option?", "--id", questionId, "--by", "reviewer", "--choice", "Proceed");
    f.cli(f.repo, "with-owner", "work", questionId);
    const action = { ...await f.actionTarget(), scope, kind: "answer", questionId } as const;
    const confirmedRecipients = await f.confirmation(action);
    const sent = f.messages.length;
    await f.rpc(boardActionRpc, { ...action, text: "Proceed", confirmedRecipients });
    assert.deepEqual(f.messages.slice(sent).map(([id]) => id), ["reviewer"], `${asker} asker and ${other} Lead`);
  }
});

test("Queue records explicit and older Work Board Other answers with the usual delivery receipts", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "ask", "work", "What should we verify?", "--by", "reviewer", "--id", "q-check",
    "--choice", "Smoke test", "--free-text");
  f.cli(f.repo, "with-owner", "work", "q-check");
  f.sendFailures.add("reviewer");
  const request = { ...await f.actionTarget(), kind: "answer", questionId: "q-check" } as const;
  const text = "Smoke test\nThen verify the logs.";
  await f.rpc(boardActionRpc, { ...request, text, confirmedRecipients: await f.confirmation(request) });
  f.cli(f.repo, "ask", "work", "What else should we verify?", "--by", "reviewer", "--id", "q-other",
    "--choice", "Smoke test", "--free-text");
  const explicit = { ...await f.actionTarget(), kind: "answer", questionId: "q-other" } as const;
  const otherText = "Check [the notes](notes.md).";
  await f.rpc(boardActionRpc, { ...explicit, text: otherText, other: true, confirmedRecipients: await f.confirmation(explicit) });
  f.cli(f.repo, "ask", "work", "Any notes?", "--by", "reviewer", "--id", "q-text");
  const free = { ...await f.actionTarget(), kind: "answer", questionId: "q-text" } as const;
  const freeRecipients = await f.confirmation(free);
  await assert.rejects(f.rpc(boardActionRpc, { ...free, text: "No notes", other: true, confirmedRecipients: freeRecipients }),
    /does not offer an Other answer/);
  await f.rpc(boardActionRpc, { ...free, text: "No notes", confirmedRecipients: freeRecipients });
  f.cli(f.repo, "answer", "work", "q-rate", "--text", "Per-IP");
  const list = await f.rpc(boardListRpc, { scope: { kind: "global" } });
  const { answers } = projectQueue(list.repositories);
  const custom = answers.find(({ question }) => question.id === "q-check");
  const marked = answers.find(({ question }) => question.id === "q-other");
  const plain = answers.find(({ question }) => question.id === "q-text");
  const external = answers.find(({ question }) => question.id === "q-rate");
  assert.equal(custom?.question.answer.text, text);
  assert.equal(custom?.question.answer.other, true);
  assert.equal(custom?.delivery, "Answered · Delivery unconfirmed");
  assert.equal(marked?.question.answer.text, otherText);
  assert.equal(marked?.question.answer.other, true);
  assert.equal(plain?.question.answer.other, undefined);
  assert.equal(external?.question.answer.other, undefined);
  assert.equal(external?.delivery, "Answered · No delivery receipt");
  assert.equal(f.messages.length, 3);
  assert.deepEqual(f.deliveryBehaviors, ["queue", "queue", "queue"]);
  assert.ok(f.messages[0][1].includes(`Other: ${JSON.stringify(text)}`));
  assert.ok(f.messages[1][1].includes(`Other: ${JSON.stringify(otherText)}`));
  assert.ok(!f.messages[2][1].includes("Other: "));
});

test("Queue schedules existing cards in the project owner zone and guards Done and Later", async (t) => {
  const f = await fixture(t);
  await writeFile(f.machine, "[work_board]\nsend = true\nowner_timezone = \"America/Los_Angeles\"\n");
  const overlay = join(f.repo, "agent-kit.toml");
  await writeFile(overlay, (await readFile(overlay, "utf8")) + '\n[work_board]\nowner_timezone = "Asia/Tokyo"\n');
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "waiting", "work", "--reason", "Review independently", "--pr", "42");
  const request = { ...await f.actionTarget(), scope: { kind: "global" }, kind: "defer-question", questionId: "q-rate",
    notBefore: "2099-01-02T09:00" } as const;
  const { item: deferred } = await f.rpc(boardQueueActionRpc, request);
  assert.equal(deferred.questions[0].not_before?.slice(0, 19), "2099-01-02T00:00:00");
  assert.equal(deferred.questions[0].state, "with_owner");
  assert.equal(deferred.questions[0].asked_by, "reviewer");
  assert.deepEqual(deferred.questions[0].choices, ["Per-IP", "Per-account"]);
  await assert.rejects(f.rpc(boardQueueActionRpc, request), /deliverable changed/i);
  const waitSince = deferred.owner_wait!.since;
  const done = { ...f.target, revision: deferred.updated_at, kind: "done", waitSince } as const;
  const { item: wait } = await f.rpc(boardQueueActionRpc, { ...done, kind: "defer-wait", notBefore: "2099-01-03" });
  assert.equal(wait.owner_wait?.since, waitSince);
  assert.equal(wait.owner_wait?.derived?.scheduled, true);
  const raw = f.cli(f.repo, "show", "work") as { item: { owner_wait: { pr_number: number } } };
  assert.equal(raw.item.owner_wait.pr_number, 42);
  const projected = await f.rpc(boardListRpc, { scope: { kind: "global" } });
  assert.equal(projected.ownerTimezone, "America/Los_Angeles");
  assert.deepEqual(projectQueue(projected.repositories).cards, []);
  assert.deepEqual(projectQueue(projected.repositories).later.map(({ headline }) => headline), [question, "Review independently"]);
  await assert.rejects(f.rpc(boardQueueActionRpc, { ...done, revision: wait.updated_at }), /mark the wait done/);
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Review independently");
  const current = await f.rpc(boardShowRpc, f.target);
  await assert.rejects(f.rpc(boardQueueActionRpc, { ...done, revision: current.item.updated_at }), /mark the wait done/);
  await assert.rejects(f.rpc(boardQueueActionRpc, { ...done, revision: current.item.updated_at,
    waitSince: current.item.owner_wait!.since }), /mark the wait done/);
  assert.equal((await f.rpc(boardShowRpc, f.target)).item.updated_at, current.item.updated_at);
  f.cli(f.repo, "answer", "work", "q-rate", "--text", "Per-IP");
  f.cli(f.repo, "ask", "work", "Review the checklist?", "--by", "reviewer", "--id", "q-scheduled",
    "--not-before", "2099-01-03");
  for (const state of ["open", "seen"] as const) {
    if (state === "seen") f.cli(f.repo, "seen", "work", "q-scheduled");
    const { item } = await f.rpc(boardShowRpc, f.target);
    const scheduled = item.questions.find(({ id }) => id === "q-scheduled");
    assert.equal(scheduled?.state, state);
    assert.equal(scheduled?.derived?.scheduled, true);
    await assert.rejects(f.rpc(boardQueueActionRpc, { ...done, revision: item.updated_at,
      waitSince: item.owner_wait!.since }), /mark the wait done/);
    assert.equal((await f.rpc(boardShowRpc, f.target)).item.updated_at, item.updated_at);
  }
  f.cli(f.repo, "answer", "work", "q-scheduled", "--text", "Approved");
  const afterAnswer = await f.rpc(boardShowRpc, f.target);
  const result = await f.rpc(boardQueueActionRpc, { ...done, revision: afterAnswer.item.updated_at,
    waitSince: afterAnswer.item.owner_wait!.since });
  assert.equal(result.item.status, "done");
  assert.equal(result.item.owner_wait, null);
  assert.deepEqual(f.messages, []);
});

test("Queue today compares board timestamps to the machine owner's local day", () => {
  const stamp = "2026-03-08T07:59:59Z";
  const answer = { text: "Approved", by: "Owner", at: stamp };
  const repositories = [{ items: [{ status: "done" as const, done_at: stamp, questions: [{ answer }] }] }];
  const now = Date.parse("2026-03-08T08:00:00Z");
  assert.deepEqual(queueToday(repositories, now - 1, "America/Los_Angeles"), { answered: 1, shipped: 1 });
  assert.deepEqual(queueToday(repositories, now, "America/Los_Angeles"), { answered: 0, shipped: 0 });
  assert.deepEqual(queueToday(repositories, now, "Asia/Tokyo"), { answered: 1, shipped: 1 });
});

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
  const answered = await f.rpc(boardActionRpc, { ...answer, text: "Per-account", confirmedRecipients: await f.confirmation(answer) });
  assert.equal(answered.item.questions[0].answer?.by, "Casey");
  assert.deepEqual(answered.deliveries, [{ ...preview.recipients[0], status: "accepted" }]);
  assert.deepEqual(f.messages.splice(0), [
    ["reviewer", 'Board answer — work: "Should the rate limit apply per-IP or per-account?" → Casey: "Per-account". Resume from here.\n'
      + 'Reply on the board with agent-kit board ask work "..." --follow-up q-rate for a question back. Pass the new question ID up for triage if it needs the owner. Use agent-kit board resolve work q-rate --note "..." when it’s handled. Chat replies are optional.'],
  ]);

  const claim = { ...await f.actionTarget(), kind: "claim" } as const;
  const claimPreview = await f.rpc(boardPreviewRpc, claim);
  assert.deepEqual(claimPreview.recipients.map((row) => row.agentId), ["lead", "parent"]);
  const confirmedClaim = { ...claim, confirmedRecipients: await f.confirmation(claim) };
  const claimed = await f.rpc(boardActionRpc, { ...confirmedClaim, note: "reviewing soak-test logs myself today" });
  assert.deepEqual(claimed.deliveries, claimPreview.recipients.map((row) => ({ ...row, status: "accepted" })));
  assert.deepEqual(f.messages.splice(0), [
    ["lead", 'Casey is handling "Milestone 6 — staging rollout". Pause or work around it — don\'t ask again until they resume it. Note: "reviewing soak-test logs myself today".'],
    ["parent", 'FYI — Casey claimed "Milestone 6 — staging rollout" directly (owner: Lead-Sample-Milestone). No action needed from you unless they ask.'],
  ]);
  const resume = { ...await f.actionTarget(), kind: "resume" } as const;
  const resumed = await f.rpc(boardActionRpc, { ...resume, note: "logs checked", confirmedRecipients: await f.confirmation(resume) });
  assert.equal(resumed.item.claim, null);
  assert.equal(resumed.item.activity[0].text, "Resumed work: logs checked");
  assert.deepEqual(f.messages.splice(0), [
    ["lead", 'Casey is done handling "Milestone 6 — staging rollout". Please resume. Note: "logs checked".'],
    ["parent", 'FYI — Casey finished handling "Milestone 6 — staging rollout" directly (owner: Lead-Sample-Milestone). No action needed from you unless they ask.'],
  ]);
  await assert.rejects(f.rpc(boardActionRpc, confirmedClaim), /deliverable changed/);
  assert.equal(f.messages.length, 0);

  const argv = (await readFile(f.argvLog, "utf8")).split("\0");
  for (const verb of ["answer", "claim", "resume", "delivery"]) assert.ok(argv.includes(verb));
  for (const privateValue of [question, "Per-account", "reviewing soak-test logs myself today", "logs checked",
    title, "Lead-Sample-Milestone", "PO-project-b", "Board answer", "Reply on the board", "Casey is handling", "Casey is done handling", "FYI — Casey"]) {
    assert.ok(argv.every((arg) => !arg.includes(privateValue)), "Private board content reached the spawned CLI arguments");
  }
  for (const receiptValue of ["reviewer", "lead", "parent", "accepted", "unconfirmed"]) {
    assert.ok(!argv.includes(receiptValue), "Private receipt data reached the spawned CLI arguments");
  }
});

test("chat shows only its owner's routed questions and delivers a single wake-up for each provider", async (t) => {
  const f = await fixture(t);
  f.enableDurableAnswers();
  f.agents.get("lead")!.provider = "codex";
  f.agents.get("reviewer")!.provider = "claude";
  f.cli(f.repo, "add", "Claude work", "--deliverable", "claude-work", "--owner", "reviewer");
  f.cli(f.repo, "ask", "work", "Codex decision?", "--id", "q-codex", "--by", "lead",
    "--choice", "Ship", "--with-owner");
  f.cli(f.repo, "ask", "claude-work", "Claude decision?", "--id", "q-claude", "--by", "reviewer",
    "--choice", "Ship", "--with-owner");
  f.cli(f.repo, "ask", "claude-work", "Answer elsewhere?", "--id", "q-elsewhere", "--by", "reviewer",
    "--choice", "Ship", "--with-owner");
  f.cli(f.repo, "ask", "work", "Later decision?", "--id", "q-later", "--by", "lead",
    "--with-owner", "--not-before", "2099-01-01");
  f.cli(f.foreign, "ask", "work", "Foreign decision?", "--id", "q-foreign", "--by", "foreign", "--with-owner");

  const list = async () => (await f.rpc(boardListRpc, { scope: f.target.scope })).repositories[0].items;
  const before = await list();
  const projectRows = (items: typeof before, agent: string) => timelineQuestions(items, f.target.repositoryKey, agent);
  const codex = projectRows(before, "lead");
  const claude = projectRows(before, "reviewer");
  assert.deepEqual(codex.map(({ data }) => data.questionId), ["q-codex"]);
  assert.deepEqual(claude.map(({ data }) => data.questionId).sort(), ["q-claude", "q-elsewhere"]);
  assert.equal(projectRows(before, "foreign").length, 0);
  assert.equal(projectRows(before, "parent").length, 0);
  assert.equal(timelineQuestions(before, "b".repeat(64), "lead").length, 0);

  const wakes: string[] = [];
  f.hooks.onSend = async (id) => {
    const agent = f.agents.get(id)!;
    assert.equal(agent.status, "closed");
    agent.status = "idle";
    wakes.push(id);
  };
  for (const [agentId, card] of [["lead", codex[0]], ["reviewer", claude.find(({ data }) => data.questionId === "q-claude")!]] as const) {
    const { item } = (await f.rpc(boardShowRpc, { ...f.target, deliverable: card.data.deliverable }));
    const preview = { ...f.target, deliverable: item.deliverable, revision: item.updated_at,
      kind: "answer", questionId: card.data.questionId } as const;
    const input = { ...preview, text: "Ship", confirmedRecipients: await f.confirmation(preview) };
    const submit = () => f.rpc(boardActionRpc, input);
    const outcomes = await Promise.allSettled([submit(), submit()]);
    const successes = outcomes.flatMap((outcome) => outcome.status === "fulfilled" ? [outcome.value] : []);
    assert.equal(successes.length, 1);
    const version = successes[0].item.questions.find(({ id }) => id === card.data.questionId)?.answer?.at;
    assert.ok(version);
    assert.equal(f.deliveryMessageIds.at(-1), messageIdentity(item.repository_key, item.deliverable, card.data.questionId, version));
    assert.deepEqual(f.messages.filter(([id]) => id === agentId).map(([id]) => id), [agentId]);
    assert.equal(f.agents.get(agentId)!.status, "idle");
  }
  assert.deepEqual(wakes, ["lead", "reviewer"]);
  assert.deepEqual(f.deliveryBehaviors, ["queue", "queue"]);
  assert.equal(projectRows(await list(), "lead").length, 0);
  f.cli(f.repo, "answer", "claude-work", "q-elsewhere", "--text", "Ship", "--by", "Casey");
  assert.equal(projectRows(await list(), "reviewer").length, 0);
  assert.equal(f.messages.length, 2);
});

test("the registered turn hook publishes from a workspace subdirectory and skips a foreign checkout", async (t) => {
  const f = await fixture(t);
  const agent = f.agents.get("lead")!;
  const nested = join(f.linked, "subdirectory");
  await mkdir(nested);
  f.cli(f.repo, "add", "Attached work", "--deliverable", "attached", "--owner", "lead");
  f.cli(f.repo, "ask", "attached", "Ship this?", "--id", "q-attached", "--by", "reviewer", "--choice", "Ship", "--with-owner");
  agent.cwd = f.foreign;
  await f.finishTurn("lead");
  assert.equal(f.timelineRows.has("lead"), false);
  agent.cwd = nested;
  await f.finishTurn("lead");
  await f.finishTurn("lead");
  assert.deepEqual(f.timelineRows.get("lead"), [{
    type: "plugin", pluginId: "work-board", kind: "board-question", version: 1,
    id: f.target.repositoryKey + "/attached/q-attached",
    data: { repositoryKey: f.target.repositoryKey, deliverable: "attached", questionId: "q-attached" },
  }]);
  assert.equal(f.timelineRows.has("reviewer"), false);
});

test("timeline attaches to the assigned chat and answer confirmation still names the asker", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "add", "Assigned work", "--deliverable", "assigned", "--owner", "lead");
  f.cli(f.repo, "ask", "assigned", "Reviewer decision?", "--id", "q-reviewer", "--by", "reviewer",
    "--choice", "Ship", "--with-owner");
  const { item } = await f.rpc(boardShowRpc, { ...f.target, deliverable: "assigned" });
  assert.equal(timelineQuestions([item], f.target.repositoryKey, "reviewer").length, 0);
  assert.deepEqual(timelineQuestions([item], f.target.repositoryKey, "lead").map(({ data }) => data.questionId), ["q-reviewer"]);
  const recipients = await f.confirmation({
    ...f.target, deliverable: item.deliverable, revision: item.updated_at, kind: "answer", questionId: "q-reviewer",
  });
  assert.deepEqual(recipients.filter(({ kind }) => kind === "primary"), [{ kind: "primary", agentId: "reviewer" }]);
});

test("the orchestrator walkthrough presents one source question on each completed turn", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "ask", "work", "Ship now?", "--id", "q-next", "--by", "reviewer", "--choice", "Ship", "--with-owner");
  f.cli(f.repo, "add", "Orchestrator work", "--deliverable", "other", "--owner", "parent");
  f.cli(f.repo, "ask", "other", "Other decision?", "--id", "q-other", "--by", "parent", "--choice", "Yes", "--with-owner");
  f.cli(f.repo, "add", "Design setup", "--deliverable", "design-enrollment", "--owner", "lead");
  f.cli(f.repo, "ask", "design-enrollment", "Enable the detector?", "--id", "q-design", "--by", "reviewer", "--choice", "Enable", "--with-owner");

  const first = "Work Board walk-through · work/q-rate";
  const second = "Work Board walk-through · work/q-next";
  async function turn(agent: string, turnId: string, prompt: string, text: string) {
    f.turnMessages.set(agent, [
      { turnId: "previous", item: { type: "assistant_message", text: second } },
      { turnId, item: { type: "user_message", text: prompt } },
      { turnId, item: { type: "assistant_message", text } },
    ]);
    await f.finishTurn(agent, turnId);
  }
  const published = () => f.timelineRows.get("parent")?.map(({ id }) => id.split("/").at(-1)) ?? [];
  await turn("reviewer", "other-role", "/o", first);
  assert.equal(f.timelineRows.has("reviewer"), false);
  await turn("parent", "info", "/o", "Say continue for the next Work Board item.");
  assert.deepEqual(published(), []);
  await turn("parent", "consent", "/o design-enrollment", "Work Board walk-through · design-enrollment/q-design");
  assert.deepEqual(published(), []);
  await turn("parent", "typed", "/o work", "One item to review.\n\n" + first);
  await turn("parent", "button", "/o", first);
  assert.deepEqual(published(), ["q-rate"]);

  const target = { ...f.target, scope: { kind: "workspace", workspaceId: "main" } as const };
  const { item } = await f.rpc(boardShowRpc, target);
  const preview = { ...target, revision: item.updated_at, kind: "answer", questionId: "q-rate" } as const;
  const confirmedRecipients = await f.confirmation(preview);
  assert.deepEqual(confirmedRecipients, [{ kind: "primary", agentId: "reviewer" }]);
  await f.rpc(boardActionRpc, { ...preview, confirmedRecipients, text: "Per-IP" });
  assert.equal(f.messages.length, 1);
  assert.equal(f.messages[0][0], "reviewer");
  await turn("parent", "next", "Continue", second);
  assert.deepEqual(published(), ["q-rate", "q-next"]);
});

test("guided setup consent stays in Queue after the assigned agent completes an ordinary turn", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "add", "Design setup", "--deliverable", "design-enrollment", "--owner", "lead");
  f.cli(f.repo, "ask", "design-enrollment", "Enable the detector?", "--id", "q-design",
    "--by", "reviewer", "--choice", "Enable", "--with-owner");
  await f.finishTurn("lead");
  assert.deepEqual(f.timelineRows.get("lead") ?? [], []);
  const { item } = await f.rpc(boardShowRpc, { ...f.target, deliverable: "design-enrollment" });
  assert.equal(item.questions[0].state, "with_owner");
});

test("invalid orchestrator walkthrough references publish no rows", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "add", "Orchestrator work", "--deliverable", "other", "--owner", "parent");
  f.cli(f.repo, "ask", "other", "Other decision?", "--id", "q-other", "--by", "parent", "--choice", "Yes", "--with-owner");
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "ask", "work", "Future decision?", "--id", "q-future", "--by", "reviewer",
    "--choice", "Yes", "--with-owner", "--not-before", "2099-01-01");
  f.cli(f.repo, "ask", "work", "Closed decision?", "--id", "q-closed", "--by", "reviewer", "--choice", "Yes", "--with-owner");
  f.cli(f.repo, "withdraw", "work", "q-closed", "--reason", "No longer needed");
  for (const [turnId, reference] of [
    ["malformed", "work / q-rate"], ["scheduled", "work/q-future"], ["closed", "work/q-closed"],
  ] as const) {
    f.turnMessages.set("parent", [
      { turnId, item: { type: "assistant_message", text: "Work Board walk-through · " + reference } },
    ]);
    await f.finishTurn("parent", turnId);
    assert.deepEqual(f.timelineRows.get("parent")?.map(({ id }) => id.split("/").at(-1)) ?? [], [], turnId);
  }
});

test("assigned timeline questions publish when the optional walkthrough role lookup fails", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.hooks.onRefresh = () => { throw new Error("Agent profile temporarily unavailable"); };
  await f.finishTurn("lead");
  assert.deepEqual(f.timelineRows.get("lead")?.map(({ id }) => id.split("/").at(-1)) ?? [], ["q-rate"]);
});

test("owner confirmation returns a receipt bound to the exact reserved action", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "with-owner", "work", "q-rate");
  const repositoryKey = f.target.repositoryKey;
  const file = join(process.env.XDG_STATE_HOME!, "agent-kit", "board", `${repositoryKey}.json`);
  const stored = JSON.parse(await readFile(file, "utf8"));
  const subject = { kind: "deploy", repository_key: repositoryKey, repository: "alpha/beta",
    repository_id: 42, ref: "refs/heads/main", plan_digest: "b".repeat(64), target: "production",
    sha: "a".repeat(40) };
  Object.assign(stored.items.work.questions[0], {
    approval_subject: subject, choices: ["Approve", "Decline"], text: "Deploy alpha/beta to production?",
  });
  await writeFile(file, JSON.stringify(stored));

  const action = { ...await f.actionTarget(), kind: "answer", questionId: "q-rate" } as const;
  const approved = await f.rpc(boardActionRpc, {
    ...action, text: "Approve", confirmedRecipients: await f.confirmation(action),
  });
  assert.deepEqual(approved.item.questions[0].approval_subject, subject);
  assert.equal(approved.item.questions[0].answer?.by, "Casey");
  assert.match(approved.item.delivery_receipts.at(-1)?.approval_binding ?? "", /^[a-f0-9]{64}$/);
});

test("configured owner precedence drives messages and saved action attribution", async (t) => {
  const f = await fixture(t);
  await writeFile(f.machine, '[work_board]\nsend = true\nowner_name = "Machine Owner"\n');
  const overlayOwner = 'Ari "Ops"';
  await writeFile(join(f.linked, "agent-kit.toml"), '[orchestrator]\nowner = "Ari \\"Ops\\""\n');
  const listed = await f.rpc(boardListRpc, { scope: f.target.scope });
  assert.equal(listed.repositories[0].project_owner, overlayOwner);

  const answer = { ...await f.actionTarget(), kind: "answer", questionId: "q-rate" } as const;
  const answered = await f.rpc(boardActionRpc, {
    ...answer, text: "Per-account", confirmedRecipients: await f.confirmation(answer),
  });
  assert.equal(answered.item.questions[0].answer?.by, overlayOwner);
  assert.match(f.messages[0][1], /Ari \\\"Ops\\\"/);
  f.messages.splice(0);

  await writeFile(join(f.linked, "agent-kit.toml"), 'project = "Sample"\n');
  const claim = { ...await f.actionTarget(), kind: "claim" } as const;
  const claimed = await f.rpc(boardActionRpc, { ...claim, confirmedRecipients: await f.confirmation(claim) });
  assert.equal(claimed.item.claim?.by, "Machine Owner");
  assert.match(f.messages[0][1], /Machine Owner is handling/);
  assert.match(f.messages[1][1], /FYI — Machine Owner claimed/);
  f.messages.splice(0);

  await writeFile(f.machine, "[work_board]\nsend = true\n");
  const resume = { ...await f.actionTarget(), kind: "resume" } as const;
  const resumed = await f.rpc(boardActionRpc, { ...resume, confirmedRecipients: await f.confirmation(resume) });
  assert.equal(resumed.item.activity[0].agent, "Owner");
  assert.equal(f.messages[0][1], `Owner is done handling "${title}". Please resume.`);
  assert.doesNotMatch(f.messages[0][1], /\b(?:he|she|him|her)\b/i);
  assert.match(f.messages[1][1], /FYI — Owner finished handling/);
  assert.match(f.messages[1][1], /unless they ask/);
  assert.deepEqual(f.deliveryBehaviors, ["queue", "queue", "queue", "queue", "queue"]);
  const argv = (await readFile(f.argvLog, "utf8")).split("\0");
  for (const owner of [overlayOwner, "Machine Owner", "Owner"]) {
    assert.ok(argv.every((arg) => !arg.includes(owner)), "Configured owner data reached CLI arguments");
  }
});

test("archived owner in a separate linked worktree project routes to the live orchestrator", async (t) => {
  const f = await fixture(t);
  f.agents.get("lead")!.archivedAt = "2026-01-01T00:00:00Z";
  f.workspaces.delete("linked");
  execFileSync("git", ["worktree", "remove", f.linked], { cwd: f.repo, stdio: "pipe" });
  const ref = f.paseo.agents.ref;
  let archivedRoot = f.foreign;
  t.mock.method(f.paseo.agents, "ref", (id: string) => {
    const handle = ref(id);
    return id !== "lead" ? handle : { ...handle, refresh: async () => {
      const row = await handle.refresh();
      return row && { ...row, project: { projectKey: "linked-project",
        checkout: { ...row.project.checkout, mainRepoRoot: archivedRoot } } };
    } };
  });
  const scope = { kind: "global" } as const;
  const chat = { ...f.target, scope, destination: { kind: "owner" } } as const;
  await assert.rejects(f.rpc(boardChatRpc, chat), /outside this board repository/);
  archivedRoot = f.repo;
  assert.equal((await f.rpc(boardChatRpc, chat)).agentId, "parent");
  const { item } = await f.rpc(boardShowRpc, { ...f.target, scope });
  const claim = { ...f.target, scope, revision: item.updated_at, kind: "claim" } as const;
  const preview = await f.rpc(boardPreviewRpc, claim);
  assert.deepEqual(preview.recipients.map((row) => [row.kind, row.agentId]), [["primary", "parent"]]);
  const confirm = { ...claim, confirmedRecipients: await f.confirmation(claim) };
  const claimed = await f.rpc(boardActionRpc, confirm);
  await f.rpc(boardActionRpc, { ...confirm, kind: "resume", revision: claimed.item.updated_at });
  assert.deepEqual(f.messages, [
    ["parent", 'Casey is handling "Milestone 6 — staging rollout". Pause or work around it — don\'t ask again until they resume it.'],
    ["parent", 'Casey is done handling "Milestone 6 — staging rollout". Please resume.'],
  ]);
});

test("board chat resolves the owner, unassigned fallback and same-deliverable designer without sending", async (t) => {
  const f = await fixture(t);
  f.agents.get("parent")!.labels = { role: "main-orchestrator" };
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

test("board chat rejects an Orchestrator whose role changes before the exact agent refresh", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "add", "Unassigned", "--deliverable", "unassigned");
  f.hooks.onRefresh = (id) => {
    if (id === "parent") f.agents.get(id)!.labels.role = "Worker";
  };
  await assert.rejects(f.rpc(boardChatRpc, {
    ...f.target, deliverable: "unassigned", destination: { kind: "owner" },
  }), /No unique Orchestrator/);
});

test("board chat rejects a Designer reassigned before the exact agent refresh", async (t) => {
  const f = await fixture(t);
  const design = join(f.linked, "design");
  await mkdir(design);
  await writeFile(join(design, "canvas.json"), JSON.stringify({ slug: "work", artboards: ["Queue list"] }));
  f.agents.get("reviewer")!.labels = { role: "Designer", deliverable: "work" };
  f.hooks.onRefresh = (id) => {
    if (id === "reviewer") f.agents.get(id)!.labels.deliverable = "other";
  };
  await assert.rejects(f.rpc(boardChatRpc, { ...f.target, destination: { kind: "designer" } }), /No unique Designer/);
});

test("Main Orchestrator is recognized for archived-owner notice routing", async (t) => {
  const f = await fixture(t);
  f.agents.get("parent")!.labels = { role: "main-orchestrator" };
  f.agents.get("lead")!.archivedAt = new Date().toISOString();
  const preview = { ...await f.actionTarget(), kind: "claim" } as const;
  assert.deepEqual(await f.confirmation(preview), [
    { agentId: "parent", kind: "primary" },
  ]);
  f.agents.get("lead")!.archivedAt = null;
  const livePreview = { ...await f.actionTarget(), kind: "claim" } as const;
  assert.deepEqual(await f.confirmation(livePreview), [
    { agentId: "lead", kind: "primary" }, { agentId: "parent", kind: "notice" },
  ]);
});

test("guards scope, exact agent identity, action fields and recipients before mutation", async (t) => {
  const f = await fixture(t);
  const action = await f.actionTarget();
  const question = { ...action, kind: "answer", questionId: "q-rate" } as const;
  const claimPreview = { ...action, kind: "claim" } as const;
  const answer = { ...question, text: "Per-IP", confirmedRecipients: await f.confirmation(question) };
  const claim = { ...claimPreview, confirmedRecipients: await f.confirmation(claimPreview) };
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
  await assert.rejects(f.rpc(boardActionRpc, answer), /outside this board repository/);
  f.workspaces.get("foreign")!.projectId = "project";
  await assert.rejects(f.rpc(boardActionRpc, answer), /outside this board repository/);
  f.agents.get("lead")!.labels["paseo.parent-server-id"] = "remote";
  await assert.rejects(f.rpc(boardActionRpc, claim), /different Paseo host/);
  assert.equal((await f.actionTarget()).revision, claim.revision);
  assert.equal(f.messages.length, 0);
});

test("locked CLI rejects an intervening write and a send failure is explicit and never replayed", async (t) => {
  const f = await fixture(t);
  const preview = { ...await f.actionTarget(), kind: "claim" } as const;
  const claim = { ...preview, confirmedRecipients: await f.confirmation(preview) };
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
  assert.deepEqual((await f.rpc(boardShowRpc, f.target)).item.delivery_receipts[0].recipients, completed.value.deliveries);
  await assert.rejects(f.rpc(boardActionRpc, attempt), /deliverable changed/);
  assert.equal(f.messages.length, 2);
});

test("nullable reviewer attribution survives the real CLI and global and project RPC reads", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "check", "flag", "work", "finding", "--note", "Review routing");
  for (const scope of [{ kind: "global" }, { kind: "project", projectId: "project" }] as const) {
    const { repositories } = await f.rpc(boardListRpc, { scope });
    const row = repositories.find((row) => row.repository_key === f.target.repositoryKey);
    assert.equal(row?.items[0].checklist[0].flagged_by, null);
  }
});

test("global actions use a verified linked workspace when roots disagree and reject ambiguous projects", async (t) => {
  const f = await fixture(t);
  f.directory[0].projectRootPath = f.foreign;
  const scope = { kind: "global" } as const;
  const target = { ...f.target, scope };
  const { item } = await f.rpc(boardShowRpc, target);
  const claim = { ...target, revision: item.updated_at, kind: "claim" } as const;
  const confirmedRecipients = await f.confirmation(claim);
  assert.deepEqual(confirmedRecipients.map(({ agentId }) => agentId), ["lead", "parent"]);
  const claimed = await f.rpc(boardActionRpc, { ...claim, confirmedRecipients });
  assert.equal(claimed.item.claim?.by, "Casey");
  assert.deepEqual(f.messages.splice(0).map(([id]) => id), ["lead", "parent"]);
  const preview = { ...target, revision: claimed.item.updated_at, kind: "resume" } as const;
  // Neither project's root is the main checkout for this repository, even though
  // the first project has a workspace there.
  f.directory.push({ projectId: "duplicate", projectRootPath: f.linked, projectKind: "git" });
  const global = await f.rpc(boardListRpc, { scope });
  assert.equal(global.repositories.find((row) => row.repository_key === target.repositoryKey)?.projectId, null);
  await assert.rejects(f.rpc(boardActionRpc, { ...preview, confirmedRecipients }), /intended workspace/);
  assert.equal(f.messages.length, 0);
  assert.equal((await f.actionTarget()).revision, claimed.item.updated_at);
  const action = { ...preview, scope: f.target.scope, confirmedRecipients };
  await f.rpc(boardActionRpc, action);
  assert.deepEqual(f.messages.map(([id]) => id), ["lead", "parent"]);
});

test("Later preserves independent active asks in Goals and All Deliverables", async (t) => {
  const { goalOverview } = await import("../client/goal-data");
  const f = await fixture(t);
  const scope = { kind: "global" } as const;
  const date = "2099-12-16";
  f.cli(f.repo, "waiting", "work", "--for", "owner", "--reason", "Active wait");
  f.cli(f.repo, "ask", "work", "Scheduled decision", "--by", "reviewer", "--id", "q-later", "--not-before", date);
  f.cli(f.repo, "with-owner", "work", "q-later");
  f.cli(f.repo, "with-owner", "work", "q-rate");
  f.cli(f.repo, "add", "Deferred only", "--deliverable", "later");
  f.cli(f.repo, "waiting", "later", "--for", "owner", "--reason", "Scheduled wait", "--not-before", `${date}T08:30`);
  f.cli(f.repo, "add", "Open scheduled question", "--deliverable", "unrouted");
  f.cli(f.repo, "ask", "unrouted", "Scheduled open question", "--by", "reviewer", "--not-before", date);
  const { repositories } = await f.rpc(boardGoalListRpc, { scope, sidebar: true });
  const now = Date.now();
  const model = goalOverview(repositories, now);
  assert.deepEqual(model.waiting.map(({ text }) => text).sort(), ["Active wait", question].sort());
  assert.deepEqual(model.later.map(({ headline }) => headline).sort(),
    ["Scheduled decision", "Scheduled open question", "Scheduled wait"]);
  assert.ok(model.later.every(({ label }) => label.startsWith("from Wed 16 Dec")));

  const list = await f.rpc(boardListRpc, { scope });
  const { items } = list.repositories.find((repo) => repo.projectId === "project")!;
  const mixed = items.find((item) => item.deliverable === "work")!;
  const deferred = items.find((item) => item.deliverable === "later")!;
  const open = items.find((item) => item.deliverable === "unrouted")!;
  assert.equal(hasCurrentWork(mixed), true);
  assert.equal(hasCurrentWork(deferred), false);
  assert.equal(hasCurrentWork(open), false);
  assert.deepEqual(ownerQuestions(mixed).map(({ id }) => id), ["q-rate"]);
  assert.equal(visibleOwnerWait(mixed)?.reason, "Active wait");
  assert.deepEqual(questionThreads(mixed.questions).map(([row]) => row.id), ["q-rate"]);
  assert.equal(laterRows(deferred)[0].label, "from Wed 16 Dec at 08:30");
  const badge = await f.rpc(boardAttentionRpc, {});
  assert.deepEqual(badge.workspaces.find(({ workspaceId }) => workspaceId === "linked"), { workspaceId: "linked", count: 2 });

  // Exercise the configured activation after the CLI projection marks the question active.
  const scheduled = mixed.questions.find(({ id }) => id === "q-later")!;
  const at = Date.parse(scheduled.derived!.activation_at!);
  const activated = { ...scheduled, derived: { ...scheduled.derived!, scheduled: false } };
  const entry = model.later.find(({ headline }) => headline === "Scheduled decision")!;
  const goal = { ...entry.goal, deliverables: [{ ...mixed, questions: [activated] }] };
  const activeRepo = { ...entry.repo, goals: [goal] };
  const questionAsk = (timestamp: number) => goalOverview([activeRepo], timestamp).waiting.find((ask) => ask.question)!;
  assert.equal(questionAsk(at).since, scheduled.not_before);
  assert.equal(questionAsk(at + 2 * 86_400_000 - 1).aged, false);
  assert.equal(questionAsk(at + 2 * 86_400_000).aged, true);
});

test("scheduled-only goals show their activation and explicit next work stays visible", async (t) => {
  const { goalStatusLabel } = await import("../client/goal-data");
  const f = await fixture(t);
  const scope = { kind: "global" } as const;
  const date = "2099-12-16";
  f.cli(f.repo, "waiting", "work", "--reason", "Wait for review", "--not-before", date, "--question", "q-rate");
  async function current() {
    const { repositories } = await f.rpc(boardGoalListRpc, { scope });
    return repositories.find(({ projectId }) => projectId === "project")!.goals[0];
  }
  let goal = await current();
  assert.equal(hasCurrentWork(goal.deliverables[0]), false);
  assert.equal(goal.status, "scheduled");
  assert.equal(goal.activation_at, "2099-12-15T23:00:00.000000Z");
  assert.equal(goalStatusLabel(goal), "Scheduled · from Wed 16 Dec 2099");
  const badge = await f.rpc(boardAttentionRpc, {});
  assert.deepEqual(badge, { workspaces: [], next_activation: "2099-12-15T23:00:00.000000Z" });
  f.cli(f.repo, "waiting", "work", "--reason", "Wait for review", "--not-before", `${date}T00:00`, "--question", "q-rate");
  goal = await current();
  assert.equal(goal.activation_at, "2099-12-15T23:00:00.000000Z");
  assert.equal(goalStatusLabel(goal), "Scheduled · from Wed 16 Dec 2099 at 00:00");
  f.cli(f.repo, "start", "work", "--next", "Implement validation");
  f.cli(f.repo, "waiting", "work", "--reason", "Wait for review", "--not-before", date, "--question", "q-rate");
  goal = await current();
  assert.equal(goal.deliverables[0].next, "Implement validation");
  assert.equal(hasCurrentWork(goal.deliverables[0]), true);
  assert.match(goalStatusLabel(goal), /^Status needs updating/);
});

test("CLI list, show, and goal list share the same deliverable record", async (t) => {
  const f = await fixture(t);
  const cli = await BoardCli.forRequest();
  const { item } = await cli.show(f.repo, "work");
  assert.deepEqual((await cli.list(f.repo, "work")).items, [item]);
  assert.deepEqual((await cli.goals(f.repo)).goals[0].deliverables, [item]);
  const global = (await cli.listAll("work")).repositories
    .find(({ repository_key }) => repository_key === item.repository_key);
  assert.deepEqual(global?.items, [item]);
});

test("deliverable detail reads verified Next evidence without changing the board", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "next", "work", "Revisit rate limiting", "--next-question", "q-rate");
  f.cli(f.repo, "answer", "work", "q-rate", "--text", "Per-IP");
  const { item } = await f.rpc(boardShowRpc, f.target);
  const detail = await f.rpc(boardShowRpc, { ...f.target, nextFinding: true });
  assert.deepEqual(detail.item, item);
  assert.equal(detail.next_finding?.code, "next_question_answered");
  assert.equal(detail.next_finding.question_id, "q-rate");
  f.cli(f.repo, "next", "work", "Implement validation");
  assert.equal((await f.rpc(boardShowRpc, { ...f.target, nextFinding: true })).next_finding, null);
});

test("Queue summaries use scoped goal projections without losing deliverable titles", async (t) => {
  const { findGoal, goalLabelsByDeliverable, goalStatusSummary } = await import("../client/goal-data");
  const { boardGoalLeadRpc } = await import("../shared/board");
  const f = await fixture(t);
  const { scope, repositoryKey } = f.target;
  const before = await f.rpc(boardGoalListRpc, { scope, repositoryKey });
  const [original] = before.repositories[0].goals;
  f.cli(f.repo, "add", "Second delivery", "--goal", original.title, "--deliverable", "second");
  f.cli(f.repo, "waiting", "work", "--reason", "First review", "--question", "q-rate", "--not-before", "2099-12-16");
  f.cli(f.repo, "waiting", "second", "--for", "owner", "--reason", "Second delivery\nCheck the release notes.", "--not-before", "2099-12-17T00:00");
  f.cli(f.repo, "goal", "step", "add", original.id, "Ship second", "--deliverable", "second");
  const scoped = await f.rpc(boardGoalListRpc, { scope, repositoryKey });
  const [group] = scoped.repositories[0].goals;
  const [alias] = group.aliases!;
  assert.equal(group.id, original.id);
  assert.equal(findGoal(scoped.repositories[0].goals, alias), group);
  assert.equal((await f.rpc(boardGoalLeadRpc, { scope, repositoryKey, goalId: alias })).lead?.agentId, "lead");
  assert.equal(group.steps[0].deliverable, "second");
  const labels = goalLabelsByDeliverable(scoped.repositories);
  assert.deepEqual(labels.get(`${repositoryKey}/work`), labels.get(`${repositoryKey}/second`));
  const goalLabel = labels.get(`${repositoryKey}/work`);
  assert.equal(group.needs_owner_count, 1);
  assert.equal(goalLabel?.title, group.title);
  assert.equal(goalLabel?.goalId, group.id);
  assert.equal(goalLabel?.repositoryKey, repositoryKey);
  assert.equal(goalLabel?.status, "Scheduled · 1 needs an owner");
  const { repositories } = await f.rpc(boardListRpc, { scope });
  const queue = projectQueue(repositories, labels);
  assert.ok(queue.later[0].title.includes(` · ${title} · Scheduled`));
  assert.equal(queue.later[0].label, "from Wed 16 Dec");
  assert.doesNotMatch(queue.later[0].title, /Dec|2099/);
  assert.doesNotMatch(queue.later[1].title, /Second delivery/);
  assert.equal(queue.later[1].headline, "Second delivery");
  assert.equal(queue.later[1].details, "Check the release notes.");
  assert.equal(queue.later[1].label, "from Thu 17 Dec at 00:00");
  assert.equal(goalStatusSummary(scoped.repositories), "Scheduled 1");
  assert.equal(goalStatusSummary([{ ...scoped.repositories[0], goals: [
    group, { ...group, status: "blocked" }, { ...group, status: "idle" },
  ] }]), "Scheduled 1 · Waiting on others 1 · Status needs updating 1");

  const { activation_at: _activation, idle_hours: _hours, ...goal } = group;
  const legacy = { ...goal, status: "paused" };
  const parsed = goalRepository.parse({ ...scoped.repositories[0], goals: [
    legacy,
    { ...legacy, scheduled_only: false, deliverables: [{ ...goal.deliverables[0], status: "blocked" }] },
    { ...legacy, scheduled_only: false },
    { ...legacy, status: "active" },
  ] });
  assert.deepEqual(parsed.goals.map(({ status }) => status), ["scheduled", "blocked", "idle", "active"]);
  assert.equal(parsed.goals[0].activation_at, group.activation_at);
  assert.equal(parsed.goals[2].idle_hours, null);
});

test("board refresh waits for the earliest boundary and retains polling on older responses", async () => {
  const { boardRefreshDelay, earliestActivation } = await import("../client/refresh");
  const now = Date.parse("2099-12-16T08:29:55Z");
  const at = earliestActivation(["2099-12-16T08:31:00Z", "2099-12-16T08:30:00Z", undefined]);
  const query = { state: { dataUpdatedAt: now, dataUpdateCount: 1, errorUpdatedAt: 0, fetchStatus: "idle" as const } };
  assert.equal(boardRefreshDelay(query, at, now), 5_000);
  assert.equal(boardRefreshDelay(query, at, now + 5_000), 1);
  assert.equal(boardRefreshDelay(query, undefined, now), 60_000);
});

test("a successful response crossing activation schedules one bounded retry per query", async () => {
  const { boardRefreshDelay } = await import("../client/refresh");
  const activation = Date.parse("2099-12-16T08:30:00Z");
  const query = { state: { dataUpdatedAt: activation - 100, dataUpdateCount: 1, errorUpdatedAt: 0, fetchStatus: "idle" as const } };
  assert.equal(boardRefreshDelay(query, activation, activation - 100), 100);
  // A pre-activation projection lands after the boundary. All observers share the retry.
  query.state = { ...query.state, dataUpdatedAt: activation + 40, dataUpdateCount: 2 };
  assert.equal(boardRefreshDelay(query, activation, activation + 40), 250);
  assert.equal(boardRefreshDelay(query, activation, activation + 150), 140);
  const fetching = { state: { ...query.state, fetchStatus: "fetching" as const } };
  assert.equal(boardRefreshDelay(fetching, activation, activation + 290), 59_750);
  query.state = { ...query.state, dataUpdatedAt: activation + 320, dataUpdateCount: 3 };
  assert.equal(boardRefreshDelay(query, activation, activation + 320), 60_000);
  assert.equal(boardRefreshDelay(query, activation + 1_000, activation + 320), 680);
  // A failed boundary read falls back to polling.
  query.state.errorUpdatedAt = activation + 1_050;
  assert.equal(boardRefreshDelay(query, activation + 1_000, activation + 1_050), 60_000);
});

test("the configured machine owner sees their waits in project goals and workspace badges", async (t) => {
  const { goalOverview } = await import("../client/goal-data");
  const f = await fixture(t);
  const owner = "Machine Owner";
  await writeFile(f.machine, `[work_board]\nowner_name = "${owner}"\n`);
  const aliasOverlay = `[orchestrator]\nowner = "Casey"\n[work_board]\nowner_aliases = ["${owner}"]\n`;
  await writeFile(join(f.repo, "agent-kit.toml"), aliasOverlay);
  await writeFile(join(f.linked, "agent-kit.toml"), aliasOverlay);
  f.cli(f.linked, "waiting", "work", "--for", owner, "--reason", "Verify result");

  const { item } = await f.rpc(boardShowRpc, f.target);
  assert.equal(item.derived.waiting_on_you, true);
  const { repositories } = await f.rpc(boardGoalListRpc, { scope: f.target.scope });
  assert.notEqual(repositories[0].project_owner, owner);
  assert.deepEqual(goalOverview(repositories, Date.now()).waiting.map(({ text }) => text), ["Verify result"]);
  const expected = [
    { workspaceId: "linked", count: 1 }, { workspaceId: "main", count: 1 },
  ];
  assert.deepEqual((await f.rpc(boardAttentionRpc, {})).workspaces, expected);

  f.cli(f.linked, "with-owner", "work", "q-rate");
  f.cli(f.linked, "waiting", "work", "--for", owner, "--reason", "Verify result", "--question", "q-rate");
  assert.equal((await f.rpc(boardShowRpc, f.target)).item.derived.owner_wait_suppressed, true);
  const updated = await f.rpc(boardGoalListRpc, { scope: f.target.scope });
  assert.deepEqual(goalOverview(updated.repositories, Date.now()).waiting.map(({ question }) => question?.id), ["q-rate"]);
  assert.deepEqual((await f.rpc(boardAttentionRpc, {})).workspaces, expected);

  const previousOwner = repositories[0].project_owner;
  f.cli(f.linked, "waiting", "work", "--for", previousOwner, "--reason", "Verify result", "--question", "q-rate");
  const overlay = '[orchestrator]\nowner = "Project Owner"\n';
  await writeFile(join(f.repo, "agent-kit.toml"), overlay);
  await writeFile(join(f.linked, "agent-kit.toml"), overlay);
  const global = (await f.rpc(boardListRpc, { scope: { kind: "global" } })).repositories
    .find(({ repository_key }) => repository_key === f.target.repositoryKey)!;
  assert.equal(global.project_owner, "Project Owner");
  assert.equal(global.items[0].derived.owner_wait_suppressed, false);
  assert.equal((await f.rpc(boardShowRpc, f.target)).item.derived.owner_wait_suppressed, false);

  await writeFile(join(f.repo, "agent-kit.toml"), 'project = "Sample"\n');
  await writeFile(join(f.linked, "agent-kit.toml"), 'project = "Sample"\n');
  for (const scope of [f.target.scope, { kind: "global" } as const]) {
    const row = (await f.rpc(boardGoalListRpc, { scope })).repositories
      .find(({ repository_key }) => repository_key === f.target.repositoryKey)!;
    assert.equal(row.project_owner, owner);
    assert.equal(row.goals[0].owner_waits.find(({ question_id }) => question_id === "q-rate")?.for, owner);
  }
});

test("sidebar attention verifies linked worktrees even when SDK project placement varies", async (t) => {
  const f = await fixture(t);
  f.cli(f.linked, "waiting", "work", "--for", "owner", "--reason", "Verify result");
  f.paseo.workspaces.ref = () => assert.fail("Badge routing refreshed a workspace by ID");
  let workspacePages = 0;
  f.hooks.onWorkspaceList = () => { workspacePages++; };
  const expected = (count: number) => [
    { workspaceId: "linked", count }, { workspaceId: "main", count },
  ];
  assert.deepEqual((await f.rpc(boardAttentionRpc, {})).workspaces, expected(1));
  assert.equal(workspacePages, 2);

  f.cli(f.linked, "with-owner", "work", "q-rate");
  f.cli(f.repo, "add", "Later work", "--deliverable", "later");
  f.cli(f.repo, "waiting", "later", "--for", "owner", "--reason", "Review later", "--not-before", "2099-12-16T08:30");
  const linked = f.workspaces.get("linked")!;
  const alias = "worktree-project";
  f.directory.push({ projectId: alias, projectRootPath: f.linked, projectKind: "git" });
  const { repositories } = await f.rpc(boardListRpc, { scope: { kind: "global" } });
  assert.equal(repositories.find(({ repository_key }) => repository_key === f.target.repositoryKey)?.projectId, "project");

  // The actual checkout owns its count even if another row shares its project ID.
  f.workspaces.get("foreign")!.projectId = "project";
  f.cli(f.foreign, "waiting", "work", "--for", "owner", "--reason", "Review unrelated work");
  const staleDirectory = join(f.foreign, "stale-worktree");
  await mkdir(staleDirectory);
  f.workspaces.set("stale", { ...linked, id: "stale", workspaceDirectory: staleDirectory });
  f.workspaces.set("archiving", { ...linked, id: "archiving", archivingAt: "2026-01-01T00:00:00Z" });
  f.workspaces.set("directory", { ...linked, id: "directory", projectKind: "directory", workspaceKind: "directory" });
  const result = await f.rpc(boardAttentionRpc, {});
  assert.deepEqual(result, {
    workspaces: [...expected(2), { workspaceId: "foreign", count: 1 }],
    next_activation: "2099-12-16T07:30:00.000000Z",
  });

  linked.projectId = alias;
  assert.deepEqual(await f.rpc(boardAttentionRpc, {}), result);
  f.directory.pop();
  assert.deepEqual(await f.rpc(boardAttentionRpc, {}), result);
  const beforeFallback = (await readFile(f.argvLog, "utf8")).length;
  await writeFile(join(f.bin, "agent-kit"), [
    "#!/bin/sh",
    "printf '%s\\0' \"$@\" >> \"$WORK_BOARD_TEST_ARGV\"",
    'if [ "$5" = "--include-outside-check-ins" ]; then',
    "  printf '\\nagent-kit board: error: unrecognized arguments: --include-outside-check-ins\\n' >&2",
    "  exit 2",
    "fi",
    'if [ "$4" = "--queue" ]; then',
    "  printf '\\nagent-kit board: error: unrecognized arguments: --queue\\n' >&2",
    "  exit 2",
    "fi",
    'exec "$WORK_BOARD_TEST_CLI" "$@"',
    "",
  ].join("\n"));
  assert.deepEqual(await f.rpc(boardAttentionRpc, {}), result);
  const fallbackArgs = (await readFile(f.argvLog, "utf8")).slice(beforeFallback).split("\0");
  assert.equal(fallbackArgs.filter((arg) => arg === "--attention-counts").length, 2);
  const cli = await BoardCli.forRequest();
  const legacyList = await cli.listAll();
  const beforeQueueFallback = (await readFile(f.argvLog, "utf8")).length;
  assert.deepEqual(await cli.listAll(undefined, true), legacyList);
  const queueFallbackArgs = (await readFile(f.argvLog, "utf8")).slice(beforeQueueFallback).split("\0");
  assert.equal(queueFallbackArgs.filter((arg) => arg === "--all").length, 2);
  assert.equal(queueFallbackArgs.filter((arg) => arg === "--queue").length, 1);
  assert.deepEqual(f.messages, []);
});

test("an archive between preview and confirm requires a new confirmation", async (t) => {
  const f = await fixture(t);
  const preview = { ...await f.actionTarget(), kind: "claim" } as const;
  const original = await f.confirmation(preview);
  f.agents.get("lead")!.archivedAt = "2026-01-01T00:00:00Z";
  const changed = await f.confirmation(preview);
  assert.deepEqual(changed, [{ kind: "primary", agentId: "parent" }]);
  for (const confirmedRecipients of [original, [{ kind: "notice", agentId: "parent" }] as typeof original]) {
    await assert.rejects(f.rpc(boardActionRpc, { ...preview, confirmedRecipients }), /recipients changed/);
  }
  assert.equal(f.messages.length, 0);
  assert.equal((await f.actionTarget()).revision, preview.revision);
  await f.rpc(boardActionRpc, { ...preview, confirmedRecipients: changed });
  assert.deepEqual(f.messages.map(([id]) => id), ["parent"]);
});

test("an asker archived after the answer is saved receives no message", async (t) => {
  const f = await fixture(t);
  const preview = { ...await f.actionTarget(), kind: "answer", questionId: "q-rate" } as const;
  const confirmedRecipients = await f.confirmation(preview);
  const mutate = BoardCli.prototype.mutate;
  t.mock.method(BoardCli.prototype, "mutate", async function (this: BoardCli, ...args: Parameters<typeof mutate>) {
    const saved = await mutate.apply(this, args);
    f.agents.get("reviewer")!.archivedAt = "2026-01-01T00:00:00Z";
    return saved;
  });

  const answered = await f.rpc(boardActionRpc, { ...preview, text: "Per-IP", confirmedRecipients });
  assert.deepEqual(f.messages, []);
  assert.deepEqual(answered.deliveries.map(({ agentId, status }) => [agentId, status]), [["reviewer", "unconfirmed"]]);
  const { item } = await f.rpc(boardShowRpc, f.target);
  assert.equal(item.questions[0].answer?.text, "Per-IP");
  assert.deepEqual(item.delivery_receipts[0].recipients, answered.deliveries);
});

test("an asker whose workspace changes repository after the answer is saved receives no message", async (t) => {
  const f = await fixture(t);
  const preview = { ...await f.actionTarget(), kind: "answer", questionId: "q-rate" } as const;
  const confirmedRecipients = await f.confirmation(preview);
  const mutate = BoardCli.prototype.mutate;
  t.mock.method(BoardCli.prototype, "mutate", async function (this: BoardCli, ...args: Parameters<typeof mutate>) {
    const saved = await mutate.apply(this, args);
    f.workspaces.get("linked")!.workspaceDirectory = f.foreign;
    return saved;
  });

  const answered = await f.rpc(boardActionRpc, { ...preview, text: "Per-IP", confirmedRecipients });
  assert.equal(answered.item.questions[0].answer?.text, "Per-IP");
  assert.deepEqual(answered.deliveries.map(({ agentId, status }) => [agentId, status]), [["reviewer", "unconfirmed"]]);
  assert.deepEqual(f.messages, []);
});

test("a notice recipient archived during primary delivery receives no message", async (t) => {
  const f = await fixture(t);
  const preview = { ...await f.actionTarget(), kind: "claim" } as const;
  const confirmedRecipients = await f.confirmation(preview);
  f.hooks.onSend = async (id) => {
    if (id === "lead") f.agents.get("parent")!.archivedAt = "2026-01-01T00:00:00Z";
  };

  const claimed = await f.rpc(boardActionRpc, { ...preview, confirmedRecipients });
  assert.deepEqual(f.messages.map(([id]) => id), ["lead"]);
  assert.deepEqual(claimed.deliveries.map(({ agentId, status }) => [agentId, status]), [
    ["lead", "accepted"], ["parent", "unconfirmed"],
  ]);
  const { item } = await f.rpc(boardShowRpc, f.target);
  assert.equal(item.claim?.by, "Casey");
  assert.deepEqual(item.delivery_receipts[0].recipients, claimed.deliveries);
});

test("agent-authored fields cannot insert quotation boundaries or raw controls", async (t) => {
  const f = await fixture(t);
  const bad = 'a"b\\c\nnext\u0001\u007f\u2028\u2029\u202e“x”';
  const escaped = String.raw`"a\"b\\c\nnext\u0001\u007f\u2028\u2029\u202e\u201cx\u201d"`;
  const badTitle = bad.replace("\n", "");
  const escapedTitle = escaped.replace(String.raw`\n`, "");
  f.cli(f.linked, "add", badTitle, "--deliverable", "quotes", "--owner", "lead");
  f.cli(f.linked, "ask", "quotes", bad, "--id", "q-quotes", "--by", "reviewer");
  f.agents.get("lead")!.title = bad;
  const target = { ...f.target, deliverable: "quotes" };
  const { item } = await f.rpc(boardShowRpc, target);
  const answer = { ...target, revision: item.updated_at, kind: "answer", questionId: "q-quotes" } as const;
  const answered = await f.rpc(boardActionRpc, { ...answer, text: bad, confirmedRecipients: await f.confirmation(answer) });
  const claim = { ...target, revision: answered.item.updated_at, kind: "claim" } as const;
  await f.rpc(boardActionRpc, { ...claim, note: bad, confirmedRecipients: await f.confirmation(claim) });
  assert.deepEqual(f.messages, [
    ["reviewer", `Board answer — quotes: ${escaped} → Casey: ${escaped}. Resume from here.\n`
      + 'Reply on the board with agent-kit board ask quotes "..." --follow-up q-quotes for a question back. Pass the new question ID up for triage if it needs the owner. Use agent-kit board resolve quotes q-quotes --note "..." when it’s handled. Chat replies are optional.'],
    ["lead", `Casey is handling ${escapedTitle}. Pause or work around it — don't ask again until they resume it. Note: ${escaped}.`],
    ["parent", `FYI — Casey claimed ${escapedTitle} directly (owner: ${escaped}). No action needed from you unless they ask.`],
  ]);
});

test("the plan is saved before sending and interruption leaves a pending outcome after reload", async (t) => {
  const f = await fixture(t);
  const preview = { ...await f.actionTarget(), kind: "claim" } as const;
  const action = { ...preview, confirmedRecipients: await f.confirmation(preview) };
  const moved = f.linked + "-moved";
  f.hooks.onSend = async (id) => {
    const { item } = await f.rpc(boardShowRpc, f.target);
    assert.ok(item.claim);
    assert.deepEqual(item.delivery_receipts[0].recipients.map(({ status }) => status),
      id === "lead" ? ["pending", "pending"] : ["accepted", "pending"]);
    assert.match(JSON.stringify(f.cli(f.repo, "show", "work")), /Casey is handling/);
    if (id === "parent") await rename(f.linked, moved);
  };
  try {
    await assert.rejects(f.rpc(boardActionRpc, action), /action was saved/);
  } finally {
    await rename(moved, f.linked);
  }
  const { item } = await f.rpc(boardShowRpc, f.target);
  assert.deepEqual(item.delivery_receipts[0].recipients.map(({ status }) => status), ["accepted", "pending"]);
  await assert.rejects(f.rpc(boardActionRpc, action), /deliverable changed/);
  assert.deepEqual(f.messages.map(([id]) => id), ["lead", "parent"]);
});

test("sending defaults disabled and the daemon's decision cannot be changed by RPC or subsequent environment edits", async (t) => {
  const f = await fixture(t, false);
  process.env.AGENT_KIT_WORK_BOARD_SEND = "true";
  const preview = { ...await f.actionTarget(), kind: "claim" } as const;
  await assert.rejects(f.rpc(boardPreviewRpc, preview), /disabled by the host operator/);
  await assert.rejects(f.rpc(boardActionRpc, {
    ...preview, confirmedRecipients: [{ kind: "primary", agentId: "lead" }],
  }), /disabled by the host operator/);
  const { item } = await f.rpc(boardShowRpc, f.target);
  assert.equal(item.updated_at, preview.revision);
  assert.equal(item.claim, null);
  assert.deepEqual(item.delivery_receipts, []);
  assert.deepEqual(f.messages, []);
});

test("machine config is reread and explicit send=false overrides the legacy environment", async (t) => {
  const f = await fixture(t, false, "true");
  const preview = { ...await f.actionTarget(), kind: "claim" } as const;
  const confirmedRecipients = await f.confirmation(preview);
  await writeFile(f.machine, "[work_board]\nsend = false\n", { mode: 0o600 });
  await assert.rejects(f.rpc(boardPreviewRpc, preview), /disabled by the host operator/);
  await assert.rejects(f.rpc(boardActionRpc, { ...preview, confirmedRecipients }), /disabled by the host operator/);
  assert.equal((await f.actionTarget()).revision, preview.revision);
  assert.equal(f.messages.length, 0);
  await writeFile(f.machine, "[work_board]\nsend = true\n", { mode: 0o600 });
  await f.rpc(boardActionRpc, { ...preview, confirmedRecipients });
  assert.deepEqual(f.messages.map(([id]) => id), ["lead", "parent"]);
});

test("machine config executable takes precedence over PATH and rejects invalid explicit values", async (t) => {
  const f = await fixture(t, false);
  const executable = join(f.bin, "configured agent-kit");
  await rename(join(f.bin, "agent-kit"), executable);
  await writeFile(join(f.bin, "agent-kit"), "#!/bin/sh\nexit 99\n", { mode: 0o700 });
  await writeFile(f.machine, `[work_board]\nagent_kit = ${JSON.stringify(executable)}\n`, { mode: 0o600 });
  assert.equal((await f.rpc(boardShowRpc, f.target)).item.deliverable, "work");
  const blocked = join(f.bin, "non-executable");
  await writeFile(blocked, "", { mode: 0o600 });
  for (const invalid of ["relative", f.bin, blocked, executable + "-missing", false]) {
    await writeFile(f.machine, `[work_board]\nagent_kit = ${JSON.stringify(invalid)}\n`);
    await assert.rejects(f.rpc(boardShowRpc, f.target), /work_board\.agent_kit.*absolute.*executable/);
  }
  await writeFile(f.machine, "[work_board]\nsend = \"true\"\n");
  await assert.rejects(f.rpc(boardShowRpc, f.target), /work_board\.send.*boolean/);
});

test("machine config follows override, XDG and home precedence", async (t) => {
  const f = await fixture(t, false);
  const preview = { ...await f.actionTarget(), kind: "claim" } as const;
  for (const root of [join(f.base, ".config"), join(f.base, "xdg")]) {
    const config = join(root, "agent-kit");
    await mkdir(config, { recursive: true });
    await writeFile(join(config, "machine.toml"), "[work_board]\nsend = true\n");
  }
  await assert.rejects(f.rpc(boardPreviewRpc, preview), /disabled by the host operator/);
  delete process.env.AGENT_KIT_CONFIG_HOME;
  await f.confirmation(preview);
  await writeFile(join(f.base, "xdg", "agent-kit", "machine.toml"), "[work_board]\nsend = false\n");
  await assert.rejects(f.rpc(boardPreviewRpc, preview), /disabled by the host operator/);
  delete process.env.XDG_CONFIG_HOME;
  await f.confirmation(preview);
});
test("agent/page enumeration goes past 200 and refuses an incomplete cursor", async () => {
  const result = await collectPages(async (cursor) => {
    const start = Number(cursor ?? "0");
    const count = Math.min(100, 251 - start);
    const entries = Array.from({ length: count }, (_, index) => start + index);
    const next = start + count;
    return { entries, pageInfo: { hasMore: next < 251, nextCursor: next < 251 ? String(next) : null } };
  });
  assert.equal(result.length, 251);
  assert.equal(result[250], 250);
  await assert.rejects(collectPages(async () => ({
    entries: [], pageInfo: { hasMore: true, nextCursor: "repeated" },
  })), /incomplete directory/);
});

test("project view data honors done grace and overview bounds recent completions", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "done", "work");
  const done = boardItem.parse((await f.rpc(boardShowRpc, f.target)).item);
  const old = { ...done, deliverable: "old", derived: { ...done.derived, active: false, recently_done: false } };
  const postGrace = { ...done, deliverable: "post-grace", derived: { ...done.derived, active: false } };
  assert.deepEqual(projectItems([done, postGrace, old]).map(({ deliverable }) => deliverable), ["work"]);
  const rows = Array.from({ length: 12 }, (_, index) => ({
    item: { ...postGrace, deliverable: `row-${index}`, done_at: new Date(index * 1000).toISOString() },
  }));
  assert.deepEqual(recentlyDone([{ item: old }, ...rows]).map(({ item }) => item.deliverable),
    rows.slice(2).reverse().map(({ item }) => item.deliverable));
});

test("overview keeps an unconfirmed answer visible when its mutation removes the open question", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "with-owner", "work", "q-rate");
  const initial = (await f.rpc(boardShowRpc, f.target)).item;
  const preview = { ...await f.actionTarget(), kind: "answer", questionId: "q-rate" } as const;
  const action = { ...preview, text: "Per-IP", confirmedRecipients: await f.confirmation(preview) };
  const cache = new QueryClient();
  t.after(() => cache.clear());
  const board = ["board-test"] as const;
  const prefix = overviewAnswerMutationKey("host");
  cache.setQueryData(board, initial);
  const mutation = new MutationObserver(cache, {
    mutationKey: [...prefix, questionKey(initial, "q-rate")],
    mutationFn: () => f.rpc(boardActionRpc, action),
    onSuccess: ({ item }) => { cache.setQueryData(board, item); },
  });
  f.sendFailures.add("reviewer");
  assert.deepEqual(ownerQuestions(initial).map(({ id }) => id), ["q-rate"]);
  const saved = await mutation.mutate();
  mutation.reset();
  const updated = cache.getQueryData<typeof initial>(board)!;
  const successful = new Set(cache.getMutationCache().findAll({ mutationKey: prefix, status: "success" })
    .map(({ options }) => options.mutationKey?.at(-1)));
  assert.deepEqual(ownerQuestions(updated), []);
  assert.deepEqual(saved.deliveries.map(({ status }) => status), ["unconfirmed"]);
  assert.deepEqual(answerFeedback(updated, successful), [{ questionId: "q-rate", showAccepted: true }]);

  const refreshed = (await f.rpc(boardShowRpc, f.target)).item;
  cache.getMutationCache().clear();
  assert.deepEqual(answerFeedback(refreshed, new Set()), [{ questionId: "q-rate", showAccepted: false }]);
  const accepted = { ...refreshed, delivery_receipts: refreshed.delivery_receipts.map((receipt) => ({
    ...receipt, recipients: receipt.recipients.map((recipient) => ({ ...recipient, status: "accepted" as const })),
  })) };
  assert.deepEqual(answerFeedback(accepted, successful), [{ questionId: "q-rate", showAccepted: true }]);
  assert.deepEqual(answerFeedback(accepted, new Set()), []);
});

test("overview keeps an aged-out Done deliverable’s legacy answer reachable", async (t) => {
  const f = await fixture(t);
  f.cli(f.repo, "answer", "work", "q-rate", "--text", "Per-IP");
  f.cli(f.repo, "done", "work");
  const { item } = await f.rpc(boardShowRpc, f.target);
  const agedOut = { ...item, derived: { ...item.derived, active: false, recently_done: false } };
  const [legacy] = agedOut.questions;
  assert.equal(legacy.resolution, undefined);
  const now = Date.parse(legacy.answer!.at) + 8 * 86_400_000;
  assert.deepEqual(projectItems([agedOut]), []);
  assert.deepEqual(recentlyDone([{ item: agedOut }]), []);
  assert.deepEqual(ownerQuestions(agedOut), []);
  assert.deepEqual(overdueThreads(agedOut, now), [[legacy]]);
});

test("view data keeps thread history and warns at two hours while only open questions need answers", async (t) => {
  const f = await fixture(t);
  const show = async () => (await f.rpc(boardShowRpc, f.target)).item;
  f.cli(f.repo, "answer", "work", "q-rate", "--text", "Per-IP");
  const legacy = await show();
  const question = legacy.questions[0];
  const boundary = Date.parse(question.answer!.at) + 2 * 60 * 60_000;
  assert.equal(question.follow_up_to, undefined);
  assert.equal(question.resolution, undefined);
  assert.equal(questionState(question, boundary - 1), "waiting");
  assert.deepEqual(overdueThreads(legacy, boundary - 1), []);
  assert.equal(questionState(question, boundary), "overdue");
  assert.deepEqual(overdueThreads(legacy, boundary), [[question]]);
  assert.deepEqual(ownerQuestions(legacy), []);
  assert.equal(legacy.derived.open_question_count, 0);

  f.cli(f.linked, "ask", "work", "What about IPv6?", "--follow-up", "q-rate", "--by", "reviewer");
  f.cli(f.linked, "answer", "work", "q-1", "--text", "Aggregate by prefix");
  f.cli(f.linked, "ask", "work", "Which prefix length?", "--follow-up", "q-1", "--by", "reviewer");
  const thread = await show();
  const [first, second, third] = thread.questions;
  assert.deepEqual(questionThreads(thread.questions), [[first, second, third]]);
  assert.equal(questionState(first, boundary, true), "followed-up");
  assert.equal(questionState(second, boundary, true), "followed-up");
  assert.equal(questionState(third, boundary), "open");
  assert.deepEqual(overdueThreads(thread, boundary), []);
  assert.deepEqual(ownerQuestions(thread), []);
  assert.equal(thread.derived.open_question_count, 1);

  f.cli(f.repo, "answer", "work", "q-2", "--text", "64");
  f.cli(f.repo, "resolve", "work", "q-2", "--note", "Applied /64");
  const closed = await show();
  assert.equal(closed.questions[2].resolution?.note, "Applied /64");
  assert.equal(questionState(closed.questions[2], boundary), "resolved");
  assert.deepEqual(overdueThreads(closed, boundary), []);
  assert.deepEqual(ownerQuestions(closed), []);
  assert.equal(closed.derived.open_question_count, 0);
});

test("the shared CLI gate bounds running work and backlog, including after a failure", async () => {
  let release: () => void = () => {};
  const wait = new Promise<void>((ready) => { release = ready; });
  let active = 0;
  let peak = 0;
  const accepted = Array.from({ length: 36 }, (_, index) => runBoardProcess(async () => {
    active++;
    peak = Math.max(peak, active);
    await wait;
    active--;
    if (index === 0) throw new Error("failed process");
  }));
  const settled = Promise.allSettled(accepted);
  try {
    await assert.rejects(runBoardProcess(async () => {}), /busy/);
    assert.equal(active, 4);
  } finally {
    release();
  }
  assert.equal((await settled).filter(({ status }) => status === "fulfilled").length, 35);
  assert.equal(peak, 4);
});

test("a board read outlasts the write queue deadline and recovers when a slot opens", async (t) => {
  const f = await fixture(t);
  const cli = await BoardCli.forRequest();
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  const slots = Promise.all(Array.from({ length: 4 }, () => runBoardProcess(() => held)));
  const timer = t.mock.method(globalThis, "setTimeout");
  const write = runBoardProcess(async () => assert.fail("An expired write reached the CLI"));
  const expired = assert.rejects(write, /The work board is busy/);
  const read = cli.show(f.repo, "work");
  const recovered = read.then(() => null, (error: unknown) => error);
  const deadlines = timer.mock.calls;
  timer.mock.restore();
  try {
    // Fire the real write expiry callback while the read and all four slots are still waiting.
    const writeDeadline = deadlines[0];
    clearTimeout(writeDeadline.result);
    writeDeadline.arguments[0](undefined);
    await expired;
    assert.deepEqual(deadlines.map(({ arguments: [, milliseconds] }) => milliseconds), [5_000, 10_000]);
  } finally {
    release();
    await slots;
  }
  assert.ifError(await recovered);
  assert.equal((await read).item.deliverable, "work");
});


test("answer shortcuts submit once and preserve plain Enter", () => {
  const cases = [
    { name: "Cmd+Enter", key: { metaKey: true }, sends: 1, prevents: 1 },
    { name: "Ctrl+Enter", key: { ctrlKey: true }, sends: 1, prevents: 1 },
    { name: "plain Enter", key: {}, sends: 0, prevents: 0 },
    { name: "disabled", key: { metaKey: true }, disabled: true, sends: 0, prevents: 0 },
    { name: "key repeat", key: { metaKey: true, repeat: true }, sends: 0, prevents: 1 },
    { name: "composition", key: { ctrlKey: true, isComposing: true }, sends: 0, prevents: 0 },
    { name: "IME key code", key: { metaKey: true, keyCode: 229, isComposing: false }, sends: 0, prevents: 0 },
  ];

  for (const { name, key, disabled, sends, prevents } of cases) {
    let submitted = 0;
    let prevented = 0;
    submitOnModifiedEnter({
      nativeEvent: { key: "Enter", ...key },
      preventDefault: () => { prevented++; },
    }, disabled ? undefined : () => { submitted++; });
    assert.equal(submitted, sends, name);
    assert.equal(prevented, prevents, name);
  }
});

for (const providers of [["claude", "claude"], ["codex", "codex"], ["claude", "codex"]]) {
  test("registered mirror sync pins the displayed Decision for " + providers.join("/"), { timeout: 70_000 }, async t => {
    const f = await fixture(t);
    Object.assign(f.agents.get("reviewer")!, { provider: providers[0] });
    Object.assign(f.agents.get("lead")!, { provider: providers[1] });
    const symbol = Symbol.for("work-board-rehearsal-daemon");
    const global = globalThis as Record<symbol, unknown>;
    global[symbol] = f.paseo;
    const seam = registerHooks({
      resolve(specifier, context, next) {
        if (specifier === "@getpaseo/client" || specifier === "@getpaseo/client/node") {
          const code = [
            'export const createPaseoApi = () => globalThis[Symbol.for("work-board-rehearsal-daemon")];',
            'export const createHostClient = () => ({ connect: async () => {}, close: async () => {},',
            'getLastServerInfoMessage: () => ({ serverId: "fixture", version: "0.22.0" }) });',
          ].join("\n");
          return { url: "data:text/javascript," + encodeURIComponent(code), shortCircuit: true };
        }
        return next(specifier, context);
      },
    });
    f.onDispose(() => { seam.deregister(); delete global[symbol]; });
    await writeFile(join(f.bin, "paseo"),
      '#!/bin/sh\n[ "$1 $2 $3" = "daemon status --json" ] || exit 99\n' +
      'echo \'{"listen":"127.0.0.1:1","serverId":"fixture"}\'\n', { mode: 0o700 });
    const digest = (value: string) => createHash("sha256").update(value).digest("hex");
    const canonical = (value: unknown) => JSON.stringify(value, (_key, child) =>
      child && typeof child === "object" && !Array.isArray(child)
        ? Object.fromEntries(Object.keys(child).sort().map(key => [key, child[key]])) : child);
    const source = "11111111-1111-4111-8111-111111111111";
    const org = "fixture-org", project = "fixture-project", owner = "fixture-owner";
    const key = f.target.repositoryKey;
    const dir = join(process.env.XDG_STATE_HOME!, "agent-kit", "board-server");
    await mkdir(dir, { recursive: true, mode: 0o700 });
    const bindingPath = join(dir, key + ".json");
    const storedPath = join(dir, "../board", key + ".json");
    const form = (id: string, summary: string) => {
      const result = execFileSync(join(kit, "agent-kit"), ["board", "question-context", "work", id, "--json"], {
        cwd: f.repo, input: JSON.stringify({ summary }), encoding: "utf8", timeout: 5000,
        env: { ...process.env, PASEO_AGENT_ID: "reviewer" },
      });
      return boardQuestion.parse(JSON.parse(result).question);
    };
    const events: Record<string, unknown>[] = [];
    const proofs = new Map<number, Record<string, unknown>>();
    let completed = 0;
    let interrupted = false;
    let staleAuthorizations = 0;
    let raced = false;
    let streams = 0;
    let readyForTransient = false;
    let readyForDistinct = false;
    let readyAfterCleanup = false;
    let firstProofReads = 0;
    let refusedRecipient = false;
    let settled = false;
    const transientCursors: number[] = [];
    let wake = () => {};
    const mirror = createServer(async (req, res) => {
      const url = new URL(req.url!, "http://127.0.0.1");
      const respond = (value: unknown) => res.setHeader("Content-Type", "application/json").end(JSON.stringify(value));
      if (url.pathname.endsWith("/erasure-status") && req.method === "GET") {
        respond({ erasureRevision: 1 });
      } else if (url.pathname.endsWith("/erasure-check") && req.method === "POST") {
        const chunks: Buffer[] = [];
        for await (const chunk of req) chunks.push(chunk);
        const raw = Buffer.concat(chunks).toString();
        const request = JSON.parse(raw);
        const position = Object.keys(request.board).sort().indexOf("ext");
        respond({ org, project, source, version: 1, nonce: request.nonce, generation: request.generation,
          contentRevision: digest(raw), erasureRevision: 1, machine: false, positions: [[position, 0, 0]] });
      } else if (url.pathname === "/mirror-events/stream" && req.method === "POST") {
        req.resume();
        streams++;
        res.writeHead(200, { "Content-Type": "text/event-stream" }).write(": connected\n\n");
        const heartbeat = setInterval(() => res.write(": heartbeat\n\n"), 2_000).unref();
        res.on("close", () => clearInterval(heartbeat));
        wake = () => { if (!res.destroyed) res.write("data: [0]\n\n"); };
      } else if (url.pathname.endsWith("/events") && req.method === "GET") {
        const after = Number(url.searchParams.get("after"));
        const compatible = url.searchParams.has("receiptVersion");
        if (readyForDistinct && after === 5 && proofs.has(6)) firstProofReads++;
        if (after === 4 && readyForTransient) {
          transientCursors.push(after);
          if (transientCursors.length === 1) {
            res.writeHead(503).end();
            return;
          }
        }
        if (after === 4 && !readyForTransient) settled = true;
        const selected = events.filter(event => Number(event.sequence) > after &&
          (readyForTransient || event.sequence !== 5) && (readyForDistinct || Number(event.sequence) < 6) &&
          (readyAfterCleanup || Number(event.sequence) < 7));
        respond({ events: compatible ? selected.slice(0, 1).map(event => {
          const proof = proofs.get(Number(event.sequence));
          return proof ? { org, project, source, sequence: event.sequence, reference: event.reference,
            status: proof.status, reconcileOnly: true, proof } : event;
        }) : selected.map(({ retryOf, ...event }) => retryOf == null ? event : { ...event, retryOf }) });
      } else if (url.pathname.endsWith("/authorize") && req.method === "POST") {
        const sequence = Number(url.pathname.split("/").at(-2));
        const chunks: Buffer[] = [];
        for await (const chunk of req) chunks.push(chunk);
        const request = JSON.parse(Buffer.concat(chunks).toString());
        const compatible = request.receiptVersion === 1;
        const { status: _status, binding, ...event } = events.find(row => row.sequence === sequence)!;
        if (sequence === 1 && ++staleAuthorizations === (compatible ? 1 : 2)) {
          // The server has already computed the authorization from the displayed version.
          // Commit new local context before making that authorization visible to the sender.
          form("stale", "Republished after the authorization decision");
          raced = true;
        }
        if (sequence === 6) {
          f.hooks.onRefresh = id => {
            if (id !== "reviewer" || refusedRecipient) return;
            refusedRecipient = true;
            throw new Error("Fixture recipient refresh failed before send");
          };
        }
        if (compatible) respond({ authorized: true, event, binding });
        else respond({ authorized: true, consentRevision: 0 });
      } else if (/\/events\/\d+$/.test(url.pathname) && req.method === "PUT") {
        const sequence = Number(url.pathname.split("/").at(-1));
        const chunks: Buffer[] = [];
        for await (const chunk of req) chunks.push(chunk);
        const request = JSON.parse(Buffer.concat(chunks).toString());
        completed = sequence;
        if (request.receiptVersion === 1) {
          const event = events.find(row => row.sequence === sequence)!;
          const status = request.claim.outcome === "accepted" ? "delivered" : "blocked";
          const proof = { org, project, source, sequence, reference: event.reference, status, claim: request.claim };
          proofs.set(sequence, proof);
          if (sequence === 2 && !interrupted) {
            interrupted = true;
            res.destroy();
          } else respond(proof);
        } else res.writeHead(204).end();
      } else if (req.method === "PUT" && url.pathname.endsWith(source)) {
        req.resume();
        respond({ revision: 2, lastPushed: "2026-01-01T00:00:00Z", routingVersion: 2, receiptVersion: 1 });
      } else {
        res.writeHead(404).end();
      }
    });
    f.onDispose(() => { mirror.close(); mirror.closeAllConnections(); });
    mirror.listen(0, "127.0.0.1");
    await once(mirror, "listening");
    const address = mirror.address();
    assert.ok(address && typeof address !== "string");
    const origin = `http://127.0.0.1:${address.port}`;
    const token = "akm_" + randomBytes(32).toString("base64url");
    const account = digest(JSON.stringify([origin, org]) + "\0" + token);
    const binding = {
      origin, org, project, source, account, machine: "fixture", server_person: owner, revision: 1,
      storage: "file", mockups: "off", routing_version: 2, receipt_version: 1,
      generation: "a".repeat(32), test_loopback: true,
    };
    await writeFile(join(dir, account + ".secret"), token, { mode: 0o600 });
    await writeFile(bindingPath, JSON.stringify(binding), { mode: 0o600 });
    for (const [index, id] of ["stale", "clean", "large", "after-large", "after-outage", "repeated", "after-blocked"].entries()) {
      const question = id === "large" ? "Large review " + "details ".repeat(10_000) + "Proceed?" : "Proceed with " + id + "?";
      f.cli(f.repo, "ask", "work", question, "--id", id, "--by", "reviewer",
        "--requester", owner, "--to", owner, "--choice", "Proceed");
      f.cli(f.repo, "with-owner", "work", id);
      const q = form(id, "Displayed context");
      const questionVersion = digest(JSON.stringify([
        q.id, q.global_id, q.asked_by, q.asked_at, q.text, q.choices, q.free_text_allowed, [],
        "decision", owner, owner, "source_holder",
      ]));
      const displayVersion = digest(canonical([questionVersion, null, null, null, [], false, q.context]));
      const event = {
        org, project, source, sequence: index < 6 ? index + 1 : 8, reference: String(index < 6 ? index + 1 : 8).repeat(32),
        deliverable: "work", question: id, questionVersion, displayVersion,
        actor: owner, authorityPerson: owner, authorityKind: "source_holder", sourcePerson: owner,
        consentRevision: 0, text: "Proceed", note: null, other: false, routingVersion: 2,
        intent: "decision", retryOf: null,
      };
      events.push({ ...event, status: "pending", binding: digest(canonical(event)) });
      if (id === "repeated") {
        const second = { ...event, sequence: 7, reference: "7".repeat(32) };
        events.push({ ...second, status: "pending", binding: digest(canonical(second)) });
      }
    }
    const ready = bindingPath + ".ready";
    await writeFile(ready, JSON.stringify({ ...binding, checkout: f.repo }), { mode: 0o600 });
    await rename(ready, bindingPath);
    for (let attempt = 0; attempt < 600 && !settled; attempt++) {
      // Reconnect recovery of the deliberately lost acknowledgement can wait for its normal retry.
      await delay(50);
    }
    const state = JSON.parse(await readFile(storedPath, "utf8"));
    const answers = new Map(state.items.work.questions.map((q: { id: string; answer: unknown }) => [q.id, q.answer]));
    assert.ok(raced && completed === 4 && settled, "registered sync advanced past the large Decision " +
      JSON.stringify({ raced, completed, settled, streams, cursor: JSON.parse(await readFile(bindingPath, "utf8")).answer_cursor }));
    assert.equal(answers.get("stale"), null, "must reject a Decision for superseded displayed context");
    assert.equal((answers.get("clean") as { text: string }).text, "Proceed");
    assert.equal((answers.get("large") as { text: string }).text, "Proceed");
    assert.equal((answers.get("after-large") as { text: string }).text, "Proceed");
    assert.deepEqual(f.messages.map(([agent]) => agent), ["reviewer", "reviewer", "reviewer"]);
    assert.match(f.messages[1][1], /Large review .*….*→ Source holder/u);
    assert.ok(Buffer.byteLength(f.messages[1][1]) < 8_000);
    assert.ok(f.deliveryMessageIds[0]);
    assert.equal(proofs.get(1)?.status, "blocked");
    assert.equal(proofs.get(2)?.status, "delivered");
    assert.ok(interrupted, "server saved the proof before dropping the acknowledgement response");
    assert.equal(JSON.parse(await readFile(bindingPath, "utf8")).answer_cursor, 4);
    if (providers[0] === "claude" && providers[1] === "claude") {
      const activeStreams = streams;
      readyForTransient = true;
      wake();
      for (let attempt = 0; attempt < 450; attempt++) {
        if (JSON.parse(await readFile(bindingPath, "utf8")).answer_cursor === 5) break;
        await delay(50);
      }
      assert.equal(streams, activeStreams, "the SSE connection stayed open without a second wake");
      assert.ok(transientCursors.length >= 2);
      assert.equal(JSON.parse(await readFile(bindingPath, "utf8")).answer_cursor, 5);
      assert.equal(f.messages.length, 4);
    }
    const sentBeforeDistinct = f.messages.length;
    readyForDistinct = true;
    wake();
    for (let attempt = 0; attempt < 450; attempt++) {
      if (JSON.parse(await readFile(bindingPath, "utf8")).answer_cursor === 6) break;
      await delay(50);
    }
    assert.equal(JSON.parse(await readFile(bindingPath, "utf8")).answer_cursor, 6);
    const beforeCleanup = JSON.parse(await readFile(storedPath, "utf8"));
    const contacts = JSON.parse(await readFile(join(kit, "schemas", "fixtures", "work-board-contact.json"), "utf8"));
    const enriched = { ...beforeCleanup, ext: { "x-fixture": { text: contacts.entryPoints.extensionLabel } } };
    const cleanupPath = storedPath + ".cleanup";
    await writeFile(cleanupPath, JSON.stringify(enriched), { mode: 0o600 });
    await rename(cleanupPath, storedPath);
    const cleanup = await promisify(execFile)(join(kit, "agent-kit"), ["board", "server", "cleanup", "--json"], {
      cwd: f.repo, encoding: "utf8", timeout: 15_000, env: { ...process.env, PASEO_AGENT_ID: "" },
    });
    assert.deepEqual(JSON.parse(cleanup.stdout), { redacted: 1, pending: false });
    const cleaned = JSON.parse(await readFile(storedPath, "utf8"));
    assert.equal(cleaned.ext["x-fixture"].text, "deleted person");
    assert.equal(JSON.stringify(cleaned._relay_receipts), JSON.stringify(beforeCleanup._relay_receipts));
    assert.deepEqual(cleaned.items.work.delivery_receipts, beforeCleanup.items.work.delivery_receipts);
    readyAfterCleanup = true;
    wake();
    for (let attempt = 0; attempt < 450; attempt++) {
      if (JSON.parse(await readFile(bindingPath, "utf8")).answer_cursor === 8) break;
      await delay(50);
    }
    assert.equal(JSON.parse(await readFile(bindingPath, "utf8")).answer_cursor, 8);
    assert.ok(refusedRecipient && firstProofReads > 0);
    assert.equal((proofs.get(6)?.claim as { reason: string }).reason, "recipient");
    assert.equal((proofs.get(7)?.claim as { reason: string }).reason, "policy");
    assert.equal(proofs.get(8)?.status, "delivered");
    assert.equal(f.messages.length, sentBeforeDistinct + 1);
    assert.match(f.messages.at(-1)![1], /after-blocked/);
    const visible = (await f.rpc(boardShowRpc, f.target)).item;
    assert.equal(visible.activity.filter(row => row.text.includes("second Work Board Decision was blocked")).length, 1);
    assert.equal(visible.questions.find(q => q.id === "repeated")?.answer?.text, "Proceed");
    assert.equal(visible.delivery_receipts.filter(row => row.question_id === "repeated").length, 1);
  });
}
