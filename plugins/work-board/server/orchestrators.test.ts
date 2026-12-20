import assert from "node:assert/strict";
import { test } from "node:test";
import { listProjectOrchestrators, openOwnerOrchestrator, startOwnerWalkthrough } from "../client/orchestrators";

type Directory = Parameters<typeof listProjectOrchestrators>[0];
type Entry = Awaited<ReturnType<Directory["list"]>>["entries"][number];
const projectId = "registered-project";

function entry(id: string, role = "Orchestrator", projectKey = projectId): Entry {
  return {
    agent: { id, title: `Agent ${id}`, labels: { role }, archivedAt: null },
    project: { projectKey },
  };
}

function directory(...entries: Entry[]): Directory {
  return {
    async list({ filter, page }) {
      assert.deepEqual(filter?.projectKeys, [projectId]);
      assert.equal(filter?.includeArchived, false);
      // Include project mismatches and archived records to exercise client-side filtering too.
      const matches = entries.filter(({ agent }) => agent.labels.role === filter?.labels?.role);
      const index = Number(page?.cursor ?? 0);
      const hasMore = index + 1 < matches.length;
      return {
        entries: matches.slice(index, index + 1),
        pageInfo: { hasMore, nextCursor: hasMore ? String(index + 1) : null, prevCursor: null },
      };
    },
  };
}

test("no orchestrator matches when agents are Leads, internal, or in a different project", async () => {
  const internal = entry("internal");
  internal.agent.internal = true;
  assert.deepEqual(await listProjectOrchestrators(
    directory(entry("lead", "Lead"), entry("other-project", "Orchestrator", "other"), internal), projectId,
  ), []);
});

test("one live project orchestrator is the sole candidate", async () => {
  assert.deepEqual(await listProjectOrchestrators(directory(entry("current", "Main Orchestrator")), projectId), [
    { agentId: "current", title: "Agent current" },
  ]);
});

test("several live orchestrators remain available for the owner to choose, including later pages", async () => {
  const agents = directory(entry("first"), entry("second"), entry("third", "main-orchestrator"));
  const candidates = await listProjectOrchestrators(agents, projectId);
  assert.deepEqual(candidates.map(({ agentId }) => agentId), ["first", "second", "third"]);
});

test("orchestrator discovery stays provider-neutral for Claude and Codex candidates", async () => {
  const claude = entry("claude-orchestrator") as Entry & { agent: Entry["agent"] & { provider: "claude" } };
  claude.agent.title = "Claude Orchestrator";
  claude.agent.provider = "claude";
  const codex = entry("codex-orchestrator", "Main Orchestrator") as Entry & { agent: Entry["agent"] & { provider: "codex" } };
  codex.agent.title = "Codex Orchestrator";
  codex.agent.provider = "codex";
  assert.deepEqual(await listProjectOrchestrators(directory(claude, codex), projectId), [
    { agentId: "claude-orchestrator", title: "Claude Orchestrator" },
    { agentId: "codex-orchestrator", title: "Codex Orchestrator" },
  ]);
});

test("archived orchestrators are excluded", async () => {
  const archived = entry("archived");
  archived.agent.archivedAt = "2026-12-13T10:00:00Z";
  assert.deepEqual(await listProjectOrchestrators(directory(archived), projectId), []);
  const candidates = await listProjectOrchestrators(directory(archived, entry("current")), projectId);
  assert.deepEqual(candidates.map(({ agentId }) => agentId), ["current"]);
});

function walkthroughOptions() {
  const repo = { repository_key: "repository", projectId };
  return {
    repo,
    refreshProject: async () => ({ repositories: [repo] }),
    refreshOrchestrators: async () => [{ agentId: "first" }, { agentId: "second" }],
    agentId: "second",
    explicitlyChosen: true,
    send: async () => assert.fail("Unexpected send"),
    openAgent: () => assert.fail("Unexpected navigation"),
  } satisfies Parameters<typeof startOwnerWalkthrough>[0];
}

test("the explicitly chosen agent receives exactly /o with queue behavior before its chat opens", async () => {
  const calls: unknown[][] = [];
  const result = await startOwnerWalkthrough({
    ...walkthroughOptions(),
    send: async (...args) => { calls.push(args); },
    openAgent: () => { calls.push(["open"]); },
  });
  assert.deepEqual(result, { kind: "opened" });
  assert.deepEqual(calls, [["/o", { activeTurnBehavior: "queue" }], ["open"]]);
});

test("opening the sole orchestrator revalidates and opens without sending", async () => {
  const calls: string[] = [];
  const result = await openOwnerOrchestrator({
    ...walkthroughOptions(),
    explicitlyChosen: false,
    refreshOrchestrators: async () => [{ agentId: "second" }],
    openAgent: () => { calls.push("open"); },
  });
  assert.deepEqual(result, { kind: "opened" });
  assert.deepEqual(calls, ["open"]);
});

test("a chosen orchestrator is opened without sending and a stale choice returns current chooser state", async () => {
  const calls: string[] = [];
  assert.deepEqual(await openOwnerOrchestrator({
    ...walkthroughOptions(),
    openAgent: () => { calls.push("open"); },
  }), { kind: "opened" });
  assert.deepEqual(calls, ["open"]);

  assert.deepEqual(await openOwnerOrchestrator({
    ...walkthroughOptions(),
    refreshOrchestrators: async () => [{ agentId: "first" }, { agentId: "third" }],
    openAgent: () => assert.fail("Stale choice must not open"),
  }), { kind: "changed", multiple: true });
});

test("go-to revalidation rejects a stale project mapping before opening", async () => {
  let opened = false;
  await assert.rejects(openOwnerOrchestrator({
    ...walkthroughOptions(),
    refreshProject: async () => ({ repositories: [{ repository_key: "repository", projectId: "replacement-project" }] }),
    openAgent: () => { opened = true; },
  }), /repository mapping changed/);
  assert.equal(opened, false);
});

test("a failed navigation is reported without sending", async () => {
  let opened = false;
  const result = await openOwnerOrchestrator({
    ...walkthroughOptions(),
    refreshOrchestrators: async () => [{ agentId: "second" }],
    explicitlyChosen: false,
    openAgent: () => { opened = true; throw new Error("Navigation failed"); },
  });
  assert.deepEqual(result, { kind: "navigation-failed" });
  assert.equal(opened, true);
});

test("no prompt is sent if the project mapping changes or becomes ambiguous", async () => {
  const options = walkthroughOptions();
  for (const projectId of ["other-project", null]) {
    await assert.rejects(startOwnerWalkthrough({
      ...options,
      refreshProject: async () => ({ repositories: [{ ...options.repo, projectId }] }),
    }), /repository mapping changed/);
  }
});

test("an implicit target needs to still be the sole orchestrator", async () => {
  const options = walkthroughOptions();
  assert.deepEqual(await startOwnerWalkthrough({ ...options, explicitlyChosen: false }), { kind: "changed", multiple: true });
  assert.deepEqual(await startOwnerWalkthrough({ ...options, refreshOrchestrators: async () => [] }), {
    kind: "changed", multiple: false,
  });
});

test("a failed send does not open the orchestrator chat", async () => {
  await assert.rejects(startOwnerWalkthrough({
    ...walkthroughOptions(),
    send: async () => { throw new Error("Send failed"); },
  }), /Send failed/);
});

test("walkthrough buttons require a fresh recipient read before sending or opening chat", async () => {
  const failure = new Error("Transport closed (code 1006)");
  const options = {
    ...walkthroughOptions(),
    refreshOrchestrators: async () => { throw failure; },
  };
  await assert.rejects(startOwnerWalkthrough(options), failure);
  await assert.rejects(openOwnerOrchestrator(options), failure);
});
