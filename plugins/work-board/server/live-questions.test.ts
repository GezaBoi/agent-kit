import assert from "node:assert/strict";
import { test } from "node:test";
import type { PluginPaseoApi } from "@getpaseo/plugin/client";
import { hostLiveDirectory, liveDirectory, liveSubmissionLimit, observeLiveQuestions } from "../client/live-question-directory";
import {
  checkLiveDispatch, liveCards, liveResponse, openLiveChat, submitLiveQuestion,
  type LiveAnswer, type LiveCard, type LiveEntry,
} from "../client/live-questions";

type Permission = LiveEntry["agent"]["pendingPermissions"][number];
const host = "sample-host";
const choose: LiveAnswer = { choices: [1], text: "" };
const example = {
  header: "Rollout",
  question: "Which rollout window?",
  options: [{ label: "Now", description: "Use the current window." }, { label: "Later" }],
};

function request(provider: "claude" | "codex", id = "permission-rollout"): Permission {
  const questions = [provider === "claude" ? { ...example, allowOther: true } : { ...example, id: "rollout" }];
  return {
    id, provider, kind: "question", name: provider === "claude" ? "AskUserQuestion" : "request_user_input",
    input: { questions }, ...(provider === "codex" ? { metadata: { questions } } : {}),
  };
}

function codexRequest(questions: unknown[]): Permission {
  return { ...request("codex"), input: { questions }, metadata: { questions } };
}

function entry(provider: string, pendingPermissions: Permission[], role = "Orchestrator", id = `${provider}-fixture`): LiveEntry {
  return {
    agent: { id, title: `${provider} fixture`, provider, labels: { role }, pendingPermissions },
    project: { projectName: "Sample project" },
  };
}

test("single-provider and mixed directories surface Claude and Codex orchestrators and open exact chats", () => {
  const sources = [entry("claude", [request("claude")]), entry("codex", [request("codex")])];
  for (const inventory of [[sources[0]], [sources[1]], sources]) {
    const cards = inventory.flatMap((agent) => liveCards(host, agent));
    assert.deepEqual(cards.map(({ form }) => form?.provider), inventory.map(({ agent }) => agent.provider));
    assert.deepEqual(cards.map(({ role }) => role), inventory.map(() => "Orchestrator"));
    const opened: { agentId: string; serverId: string }[] = [];
    for (const card of cards) openLiveChat({ openAgent: (ref) => opened.push(ref) }, card);
    assert.deepEqual(opened, inventory.map(({ agent }) => ({ agentId: agent.id, serverId: host })));
  }
  assert.notEqual(liveCards(host, sources[0])[0].key, liveCards(host, sources[1])[0].key);
  assert.notEqual(liveCards(host, sources[0])[0].key, liveCards("elsewhere", sources[0])[0].key);
});

test("Claude requires complete explicit fields and puts answer text only in values", () => {
  const question = request("claude");
  question.input = { questions: [
    { ...example, allowOther: true },
    { question: "What should be checked?", header: "Checks", options: [], allowOther: true },
  ] };
  const [card] = liveCards(host, entry("claude", [question]));
  assert.equal(liveResponse(card, [choose]), null);
  assert.equal(liveResponse(card, [choose, { choices: [], text: " " }]), null);
  assert.equal(liveResponse(card, [{ choices: [9], text: "" }, { choices: [], text: "Coverage" }]), null);
  const data = liveResponse(card, [choose, { choices: [], text: "__proto__" }]);
  assert.deepEqual(data, { requestId: question.id, response: {
    behavior: "allow", updatedInput: { answers: { "Which rollout window?": "Later", "What should be checked?": "__proto__" } },
  } });
});

test("Codex preserves exact header keys with allowed multiple choices and rejects defaulting inputs", () => {
  const question = codexRequest([{ ...example, header: " Rollout ", id: "rollout-id", multiSelect: true, isOther: true }]);
  const [card] = liveCards(host, entry("codex", [question]));
  assert.equal(liveResponse(card, [{ choices: [], text: " " }]), null);
  assert.equal(liveResponse(card, [{ choices: [2], text: "" }]), null);
  assert.equal(liveResponse(card, [{ choices: [0, 0], text: "" }]), null);
  assert.equal(liveResponse(card, [{ choices: [0], text: "extra, split" }]), null);
  assert.deepEqual(liveResponse(card, [{ choices: [0, 1], text: "After review" }]), {
    requestId: question.id, response: { behavior: "allow",
      updatedInput: { answers: { " Rollout ": "Now, Later, After review" } } },
  });
  const [single] = liveCards(host, entry("codex", [request("codex")]));
  assert.equal(liveResponse(single, [{ choices: [0, 1], text: "" }]), null);
  assert.equal(liveResponse(single, [{ choices: [], text: "Free text is unavailable" }]), null);
});

test("Codex requires both normalized copies, including retained headers and secret flags", () => {
  const live = request("codex");
  for (const metadata of [
    undefined,
    { questions: [{ ...example, id: "rollout", header: "Different header" }] },
    { questions: [{ ...example, id: "rollout", isSecret: true }] },
  ]) {
    const [card] = liveCards(host, entry("codex", [{ ...live, metadata }]));
    assert.equal(card.form, null);
    assert.equal(liveResponse(card, [choose]), null);
  }
  const [matching] = liveCards(host, entry("codex", [{ ...live, metadata: {
    questions: [{ id: "rollout", options: example.options, question: example.question, header: example.header }],
  } }]));
  assert.equal(matching.form?.provider, "codex");
});

test("both providers reject comma-delimited multi-select options and custom answers", () => {
  for (const provider of ["claude", "codex"] as const) {
    const make = (questions: unknown[]): Permission => provider === "codex"
      ? codexRequest(questions) : { ...request("claude"), input: { questions } };
    const fields = { ...example, ...(provider === "codex" ? { id: "rollout", isOther: true } : { allowOther: true }) };
    const [ambiguous] = liveCards(host, entry(provider, [make([
      { ...fields, multiSelect: true, options: [{ label: "Now, Later" }] },
    ])]));
    assert.equal(ambiguous.form, null);
    const [multi] = liveCards(host, entry(provider, [make([{ ...fields, multiSelect: true }])]));
    assert.ok(multi.form);
    assert.equal(liveResponse(multi, [{ choices: [0], text: "After review, then ship" }]), null);
    assert.ok(liveResponse(multi, [{ choices: [0], text: "After review" }]));
    const [single] = liveCards(host, entry(provider, [make([fields])]));
    assert.ok(liveResponse(single, [{ choices: [], text: "After review, then ship" }]));
  }
});

test("malformed, secret, ambiguous, asynchronous, and approval requests are chat-only", () => {
  const malformed: Permission[] = [
    { ...request("claude"), input: { questions: [example, { ...example, question: "Duplicate header?" }] } },
    { ...request("claude"), input: { questions: [{ ...example, question: "__proto__" }] } },
    { ...request("claude"), input: { questions: [{ ...example, options: [{ label: 7 }] }] } },
    { ...request("claude"), input: { questions: [{ ...example, options: [{ label: "Preview", preview: "content" }] }] } },
    codexRequest([{ ...example, id: "one", isSecret: true }]),
    codexRequest([{ ...example, id: "one" }, { ...example, id: "two" }]),
    codexRequest([{ ...example, id: "__proto__" }]),
    codexRequest([{ ...example, id: "one", header: "constructor" }]),
    { ...request("codex"), name: "request_user_input_async" },
    { ...request("codex"), kind: "tool" },
    { ...request("claude"), kind: "plan" },
    { ...request("claude"), provider: "unrecognized" },
  ];
  for (const permission of malformed) {
    const [card] = liveCards(host, entry(permission.provider, [permission]));
    assert.equal(card.form, null, JSON.stringify(permission));
    assert.equal(liveResponse(card, [choose]), null);
  }
  const duplicate = request("codex");
  const [card, ...rest] = liveCards(host, entry("codex", [duplicate, { ...duplicate, title: "Duplicate" }]));
  assert.equal(card.form, null);
  assert.equal(rest.length, 0);
});

function agentHandle(card: LiveCard, refreshed: LiveEntry | null, onRefresh?: () => void) {
  const sent: unknown[] = [];
  let reads = 0;
  const agents = {
    ref: (agentId: string) => {
      assert.equal(agentId, card.agentId);
      return {
        address: { agentId, serverId: card.hostId },
        refresh: async () => { reads++; onRefresh?.(); return refreshed; },
        respondToPermission: async (value: unknown) => { sent.push(value); },
      };
    },
  } as unknown as Pick<PluginPaseoApi["agents"], "ref">;
  return { agents, sent, reads: () => reads };
}

test("refresh checks the exact request and full payload before dispatching once", async () => {
  for (const provider of ["claude", "codex"] as const) {
    const live = request(provider);
    const original = entry(provider, [live], "Reviewer");
    const [card] = liveCards(host, original);
    const same = entry(provider, [{ input: live.input, name: live.name, kind: live.kind, provider, id: live.id,
      ...(live.metadata ? { metadata: live.metadata } : {}) }]);
    const client = agentHandle(card, same);
    assert.equal(await submitLiveQuestion(client.agents, card, [], () => true), "invalid");
    assert.equal(client.reads(), 0);
    assert.equal(await submitLiveQuestion(client.agents, card, [choose], () => true), "waiting");
    assert.equal(client.reads(), 1);
    assert.deepEqual(client.sent, [liveResponse(card, [choose])]);

    for (const changed of [entry(provider, []), entry(provider, [request(provider, "replacement")]),
      entry(provider, [{ ...live, description: "Changed after display" }]), { ...original, agent: { ...original.agent, id: "different" } }]) {
      const current = agentHandle(card, changed);
      assert.equal(await submitLiveQuestion(current.agents, card, [choose], () => true), "changed");
      assert.deepEqual(current.sent, []);
    }

    let visible = true;
    const competingChat = agentHandle(card, same, () => { visible = false; });
    assert.equal(await submitLiveQuestion(competingChat.agents, card, [choose], () => visible), "changed");
    assert.deepEqual(competingChat.sent, []);

    const foreign = { ...card, hostId: "another-host" };
    assert.equal(await submitLiveQuestion(client.agents, foreign, [choose], () => true), "changed");
    assert.equal(client.sent.length, 1);
  }
});

test("dispatch without a directory update stays unconfirmed after one exact read and is never retried", async () => {
  const snapshot = entry("codex", [request("codex")]);
  const [card] = liveCards(host, snapshot);
  const client = agentHandle(card, snapshot);
  // The final SDK read and permission dispatch are separate operations. A resolved send proves no delivery.
  assert.equal(await submitLiveQuestion(client.agents, card, [choose], () => true), "waiting");
  assert.equal(await checkLiveDispatch(client.agents, card), "unconfirmed");
  assert.equal(client.reads(), 2);
  assert.equal(client.sent.length, 1);
  const removed = agentHandle(card, entry("codex", [request("codex", "other-request")]));
  assert.equal(await checkLiveDispatch(removed.agents, card), "gone");
  assert.deepEqual(removed.sent, []);
  const failed = agentHandle(card, snapshot, () => { throw new Error("Read failed."); });
  assert.equal(await checkLiveDispatch(failed.agents, card), "unconfirmed");
  assert.deepEqual(failed.sent, []);
});

test("directory publishes the reconnect first page and newer removals while the tail is withheld", async () => {
  const first = entry("claude", [request("claude")]);
  const second = entry("codex", [request("codex")]);
  const third = entry("codex", [request("codex")], "Reviewer", "tail-agent");
  type Page = { entries: LiveEntry[]; pageInfo: { hasMore: boolean; nextCursor: string | null } };
  let resolvePage: (page: Page) => void = () => { throw new Error("Missing page resolver."); };
  const buffer = new Promise<Page>((resolve) => { resolvePage = resolve; });
  type Observer = {
    snapshot(page: Page): void;
    update(msg: unknown): void;
  };
  let listener: Observer | undefined;
  let released = 0;
  let unsubscribed = 0;
  const agents = {
    list: async (args: { subscribe?: object; page: { cursor?: string } }) => {
      if (!args.subscribe) {
        assert.equal(args.page.cursor, "next");
        return buffer;
      }
      return { subscription: {
        subscribe: (observer: Observer) => { listener = observer; return () => { unsubscribed++; }; },
        release: async () => { released++; },
      } };
    },
  } as unknown as Pick<PluginPaseoApi["agents"], "list">;
  const observed: { cards: LiveCard[]; complete: boolean }[] = [];
  const stop = observeLiveQuestions(agents, host, (cards, complete) => observed.push({ cards, complete }));
  const latest = () => ({ ids: observed.at(-1)?.cards.map(({ agentId }) => agentId), complete: observed.at(-1)?.complete });
  await Promise.resolve();
  assert.ok(listener);
  listener.snapshot({ entries: [second], pageInfo: { hasMore: false, nextCursor: null } });
  assert.deepEqual(latest(), { ids: [second.agent.id], complete: true });
  listener.snapshot({ entries: [first], pageInfo: { hasMore: true, nextCursor: "next" } });
  assert.deepEqual(latest(), { ids: [first.agent.id], complete: false });
  listener.update({ type: "agent_update", payload: { kind: "remove", agentId: first.agent.id } });
  listener.update({ type: "agent_update", payload: { kind: "remove", agentId: second.agent.id } });
  assert.deepEqual(latest(), { ids: [], complete: false });
  resolvePage({ entries: [second, third], pageInfo: { hasMore: false, nextCursor: null } });
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.deepEqual(latest(), { ids: [third.agent.id], complete: true });
  listener.snapshot({ entries: [second], pageInfo: { hasMore: false, nextCursor: null } });
  assert.deepEqual(latest(), { ids: [second.agent.id], complete: true });
  listener.update({ type: "agent_update", payload: { kind: "upsert", agent: { ...second.agent, pendingPermissions: [] } } });
  assert.deepEqual(latest(), { ids: [], complete: true });
  stop();
  assert.equal(unsubscribed, 1);
  assert.equal(released, 1);
});

type LivePage = { entries: LiveEntry[]; pageInfo: { hasMore: boolean; nextCursor: string | null } };
type LiveObserver = { snapshot(page: LivePage): void; error(error: unknown): void };
const lostConnection = () => Object.assign(new Error("Connection lost"), { code: "DAEMON_CONNECTION_LOST" });
const tickEventLoop = () => new Promise<void>((resolve) => setImmediate(resolve));
const livePage = (entries: LiveEntry[], cursor?: string): LivePage =>
  ({ entries, pageInfo: { hasMore: !!cursor, nextCursor: cursor ?? null } });

function liveTransport(readPage?: (signal: AbortSignal) => Promise<LivePage>, setup?: (signal: AbortSignal) => Promise<void>) {
  const observers: LiveObserver[] = [];
  const signals: AbortSignal[] = [];
  let releases = 0;
  let unsubscribes = 0;
  const agents = {
    list: async ({ subscribe, signal }: { subscribe?: object; signal: AbortSignal }) => {
      if (!subscribe) {
        assert.ok(readPage);
        return readPage(signal);
      }
      signals.push(signal);
      if (setup) await setup(signal);
      return { subscription: {
        subscribe: (observer: LiveObserver) => {
          observers.push(observer);
          return () => { unsubscribes++; };
        },
        release: async () => { releases++; },
      } };
    },
  } as unknown as PluginPaseoApi["agents"];
  return { agents, observers, signals, releases: () => releases, unsubscribes: () => unsubscribes };
}

test("a dropped continuation read recreates the live stream and rebuilds the full baseline", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const first = entry("claude", [request("claude")]);
  const tail = entry("codex", [request("codex")]);
  let pageReads = 0;
  const transport = liveTransport(async () => {
    if (++pageReads === 1) throw lostConnection();
    return livePage([tail]);
  });
  const directory = liveDirectory(transport.agents, host);
  const stop = directory.subscribe(() => {});
  t.after(stop);
  await Promise.resolve();
  transport.observers[0].snapshot(livePage([first], "next"));
  await tickEventLoop();
  assert.equal(transport.releases(), 1);
  assert.equal(transport.unsubscribes(), 1);
  assert.equal(directory.snapshot().recovering, true);

  t.mock.timers.tick(249);
  assert.equal(transport.signals.length, 1);
  t.mock.timers.tick(1);
  await Promise.resolve();
  transport.observers[0].snapshot(livePage([]));
  assert.equal(directory.snapshot().recovering, true);
  transport.observers[1].snapshot(livePage([first], "next"));
  await tickEventLoop();
  assert.equal(pageReads, 2);
  assert.equal(directory.snapshot().complete, true);
  assert.equal(directory.snapshot().recovering, undefined);
  assert.deepEqual(directory.snapshot().cards.map(({ agentId }) => agentId), [first.agent.id, tail.agent.id]);
});

test("an established stream failure aborts its page read and keeps the previous complete snapshot read-only", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let pendingSignal: AbortSignal | undefined;
  let finishPage!: (page: LivePage) => void;
  const pending = new Promise<LivePage>((resolve) => { finishPage = resolve; });
  const transport = liveTransport((signal) => { pendingSignal = signal; return pending; });
  const old = entry("claude", [request("claude")]);
  const fresh = entry("codex", [request("codex")]);
  const directory = liveDirectory(transport.agents, host);
  const stop = directory.subscribe(() => {});
  t.after(stop);
  await Promise.resolve();
  const original = transport.observers[0];
  original.snapshot(livePage([old]));
  const [cached] = directory.snapshot().cards;
  original.snapshot(livePage([], "next"));
  await tickEventLoop();
  original.error(lostConnection());
  original.error(lostConnection());
  assert.equal(pendingSignal?.aborted, true);
  assert.equal(transport.releases(), 1);
  assert.deepEqual(directory.snapshot().cards, [cached]);
  assert.equal(directory.submissionBlock(cached), "connection");
  assert.equal(directory.beginSubmission(cached), undefined);
  t.mock.timers.tick(250);
  await Promise.resolve();
  transport.observers[1].snapshot(livePage([fresh]));
  finishPage(livePage([old]));
  await tickEventLoop();
  assert.equal(transport.signals.length, 2);
  assert.deepEqual(directory.snapshot().cards.map(({ agentId }) => agentId), [fresh.agent.id]);
  assert.equal(directory.submissionBlock(directory.snapshot().cards[0]), undefined);
});

test("stopping live recovery cancels scheduled retries and releases a late setup handle", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let finishSetup!: () => void;
  const pending = new Promise<void>((resolve) => { finishSetup = resolve; });
  let setups = 0;
  const transport = liveTransport(undefined, async () => { if (++setups === 2) await pending; });
  const directory = liveDirectory(transport.agents, host);
  const stop = directory.subscribe(() => {});
  await tickEventLoop();
  transport.observers[0].error(lostConnection());
  t.mock.timers.tick(250);
  assert.equal(transport.signals.length, 2);
  stop();
  assert.equal(transport.signals[1].aborted, true);
  finishSetup();
  await tickEventLoop();
  assert.equal(transport.releases(), 2);
  assert.equal(transport.observers.length, 1);

  const stopAgain = directory.subscribe(() => {});
  await tickEventLoop();
  transport.observers[1].error(lostConnection());
  stopAgain();
  t.mock.timers.tick(5_000);
  assert.equal(transport.signals.length, 3);
});

test("incomplete baselines keep the live retry budget and permanent or offline failures bypass it", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const transport = liveTransport(async () => { throw lostConnection(); });
  const directory = liveDirectory(transport.agents, host);
  const stop = directory.subscribe(() => {});
  t.after(stop);
  await Promise.resolve();
  for (const [round, delay] of [250, 500, 1000, 5_000].entries()) {
    transport.observers[round].snapshot(livePage([], "next"));
    await tickEventLoop();
    t.mock.timers.tick(delay);
    await Promise.resolve();
  }
  assert.equal(transport.signals.length, 4);
  assert.ok(directory.snapshot().error);
  for (const failure of [new Error("Permission denied"), new Error("Paseo host is disconnected: fixture-host")]) {
    const failing = liveTransport();
    const retry = liveDirectory(failing.agents, host);
    const end = retry.subscribe(() => {});
    await Promise.resolve();
    failing.observers[0].error(failure);
    t.mock.timers.tick(5_000);
    assert.equal(failing.signals.length, 1);
    assert.ok(retry.snapshot().error);
    end();
  }
});

test("fresh complete snapshots do not replenish the retry budget while the stream flaps", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 0 });
  const transport = liveTransport();
  const directory = liveDirectory(transport.agents, host);
  const stop = directory.subscribe(() => {});
  t.after(stop);
  await Promise.resolve();
  for (const [round, delay] of [250, 500, 1000, 5_000].entries()) {
    const observer = transport.observers[round];
    observer.snapshot(livePage([]));
    assert.equal(directory.snapshot().complete, true);
    observer.error(lostConnection());
    t.mock.timers.tick(delay);
    await Promise.resolve();
  }
  assert.equal(transport.signals.length, 4);
  assert.equal(transport.releases(), 4);
  assert.ok(directory.snapshot().error);
});

for (const snapshot of ["complete", "partial"] as const) {
  test(`an outage after a stable stream and a ${snapshot} snapshot gets a fresh retry budget`, async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 0 });
    const transport = liveTransport();
    const directory = liveDirectory(transport.agents, host);
    const stop = directory.subscribe(() => {});
    t.after(stop);
    await Promise.resolve();
    for (const [round, delay] of [250, 500, 1000].entries()) {
      transport.observers[round].error(lostConnection());
      t.mock.timers.tick(delay);
      await Promise.resolve();
    }
    const stable = transport.observers[3];
    stable.snapshot(livePage([]));
    t.mock.timers.tick(10_000);
    stable.snapshot(livePage([], snapshot === "partial" ? "next" : undefined));
    stable.error(lostConnection());
    assert.equal(directory.snapshot().error, undefined);
    t.mock.timers.tick(249);
    assert.equal(transport.signals.length, 4);
    t.mock.timers.tick(1);
    await Promise.resolve();
    assert.equal(transport.signals.length, 5);
    transport.observers[4].snapshot(livePage([]));
    assert.equal(directory.snapshot().complete, true);
  });
}

test("reopening a live directory drops the previous connection's requests", async () => {
  type Observer = { snapshot(page: { entries: LiveEntry[]; pageInfo: { hasMore: false } }): void };
  const observers: Observer[] = [];
  let releases = 0;
  const agents = {
    list: async () => ({ subscription: {
      subscribe: (observer: Observer) => { observers.push(observer); return () => {}; },
      release: async () => { releases++; },
    } }),
  } as unknown as Pick<PluginPaseoApi["agents"], "list">;
  const directory = liveDirectory(agents, host);
  const stop = directory.subscribe(() => {});
  await Promise.resolve();
  const [disconnected] = observers;
  const prior = entry("claude", [request("claude")]);
  disconnected.snapshot({ entries: [prior], pageInfo: { hasMore: false } });
  assert.equal(directory.snapshot().cards.length, 1);
  stop();
  assert.equal(releases, 1);
  const stopAgain = directory.subscribe(() => {});
  try {
    await Promise.resolve();
    disconnected.snapshot({ entries: [prior], pageInfo: { hasMore: false } });
    assert.deepEqual(directory.snapshot(), { cards: [], complete: false });
    const [, reconnected] = observers;
    reconnected.snapshot({ entries: [entry("codex", [request("codex")])], pageInfo: { hasMore: false } });
    assert.deepEqual(directory.snapshot().cards.map(({ form }) => form?.provider), ["codex"]);
  } finally {
    stopAgain();
  }
});

for (const timing of ["after dispatch", "in flight"] as const) {
  test(`reconnect keeps the live answer guard if disconnect happens ${timing}`, async () => {
    const permission = request("codex");
    const same = entry("codex", [permission]);
    const [card] = liveCards(host, same);
    type Observer = { snapshot(page: { entries: LiveEntry[]; pageInfo: { hasMore: false } }): void };
    const observers: Observer[] = [];
    let sent = 0;
    let dispatched!: () => void;
    let finishDispatch!: () => void;
    const started = new Promise<void>((resolve) => { dispatched = resolve; });
    const pending = new Promise<void>((resolve) => { finishDispatch = resolve; });
    const agents = {
      list: async () => ({ subscription: {
        subscribe: (observer: Observer) => { observers.push(observer); return () => {}; },
        release: async () => {},
      } }),
      ref: () => ({
        address: { agentId: card.agentId, serverId: host },
        refresh: async () => same,
        respondToPermission: async () => { sent++; dispatched(); await pending; },
      }),
    } as unknown as PluginPaseoApi["agents"];
    const directory = liveDirectory(agents, host);
    const submit = async () => {
      let attempt: ReturnType<typeof directory.beginSubmission>;
      const result = await submitLiveQuestion(agents, card, [choose], () => true, () => {
        attempt = directory.beginSubmission(card);
        return Boolean(attempt);
      });
      if (attempt && (result === "waiting" || result === "unconfirmed")) {
        directory.finishSubmission(attempt, result);
      }
      return result;
    };
    const stop = directory.subscribe(() => {});
    await Promise.resolve();
    observers[0].snapshot({ entries: [same], pageInfo: { hasMore: false } });
    const first = submit();
    await started;
    if (timing === "after dispatch") {
      finishDispatch();
      assert.equal(await first, "waiting");
    }
    stop();
    assert.equal(directory.submissionStatus(card), "unconfirmed");

    const stopAgain = directory.subscribe(() => {});
    try {
      await Promise.resolve();
      observers[1].snapshot({ entries: [same], pageInfo: { hasMore: false } });
      assert.equal(await submit(), "invalid");
      assert.equal(sent, 1);
      finishDispatch();
      assert.equal(await first, "waiting");
      assert.equal(directory.submissionStatus(card), "unconfirmed");

      const replacement = entry("codex", [{ ...permission, description: "Updated question" }]);
      observers[1].snapshot({ entries: [replacement], pageInfo: { hasMore: false } });
      assert.equal(directory.submissionStatus(card), undefined);
      const [next] = directory.snapshot().cards;
      assert.ok(directory.beginSubmission(next));
    } finally {
      finishDispatch();
      stopAgain();
    }
  });
}

test("incomplete live snapshots cap reservations without eviction until the whole directory is available", async () => {
  const permissions = Array.from({ length: liveSubmissionLimit + 1 }, (_, index) => request("codex", `request-${index}`));
  const full = entry("codex", permissions);
  type Page = { entries: LiveEntry[]; pageInfo: { hasMore: boolean; nextCursor: string | null } };
  type Observer = { snapshot(page: Page): void; update(message: unknown): void };
  let resolveTail!: (page: Page) => void;
  const tail = new Promise<Page>((resolve) => { resolveTail = resolve; });
  let observer!: Observer;
  const agents = {
    list: async ({ subscribe }: { subscribe?: object }) => subscribe ? { subscription: {
      subscribe: (next: Observer) => { observer = next; return () => {}; },
      release: async () => {},
    } } : tail,
  } as unknown as PluginPaseoApi["agents"];
  const directory = liveDirectory(agents, host);
  const stop = directory.subscribe(() => {});
  try {
    await Promise.resolve();
    observer.snapshot({ entries: [full], pageInfo: { hasMore: true, nextCursor: "tail" } });
    const cards = directory.snapshot().cards;
    const candidate = cards.at(-1)!;
    for (const card of cards.slice(0, -1)) assert.ok(directory.beginSubmission(card));
    assert.equal(directory.submissionBlock(candidate), "capacity");
    assert.equal(directory.beginSubmission(candidate), undefined);
    observer.update({ type: "agent_update", payload: {
      kind: "upsert", agent: { ...full.agent, pendingPermissions: permissions.slice(1) },
    } });
    assert.equal(directory.snapshot().complete, false);
    assert.equal(directory.submissionStatus(cards[0]), "waiting");
    assert.equal(directory.beginSubmission(candidate), undefined);

    resolveTail({ entries: [], pageInfo: { hasMore: false, nextCursor: null } });
    await new Promise<void>((resolve) => setImmediate(resolve));
    assert.equal(directory.snapshot().complete, true);
    assert.equal(directory.submissionStatus(cards[0]), undefined);
    assert.equal(directory.submissionBlock(candidate), undefined);
    assert.ok(directory.beginSubmission(candidate));
  } finally {
    stop();
  }
});

test("overlapping live wrappers share requests, and only the active fresh directory can retire reservations", async () => {
  type Page = { entries: LiveEntry[]; pageInfo: { hasMore: false } };
  type Observer = { snapshot(page: Page): void };
  function wrapper() {
    const observers: Observer[] = [];
    const api = { agents: { list: async () => ({ subscription: {
      subscribe: (observer: Observer) => { observers.push(observer); return () => {}; },
      release: async () => {},
    } }) } } as unknown as PluginPaseoApi;
    return { observers, directory: hostLiveDirectory(api, host) };
  }
  const old = wrapper();
  const next = wrapper();
  const shown = entry("codex", ["first", "second", "third"].map((id) => request("codex", id)));
  const first = request("codex", "first");
  const baseline = (entries: LiveEntry[]): Page => ({ entries, pageInfo: { hasMore: false } });
  const oldStop = old.directory.subscribe(() => {});
  let stopNext: (() => void) | undefined;
  try {
    await Promise.resolve();
    old.observers[0].snapshot(baseline([entry("codex", [first])]));
    const [existing] = old.directory.snapshot().cards;
    assert.ok(old.directory.beginSubmission(existing));

    stopNext = next.directory.subscribe(() => {});
    await Promise.resolve();
    next.observers[0].snapshot(baseline([shown]));
    const [, newCard, unused] = next.directory.snapshot().cards;
    const reserved = next.directory.beginSubmission(newCard)!;
    assert.ok(reserved);
    assert.deepEqual(old.directory.snapshot().cards, next.directory.snapshot().cards);
    assert.equal(old.directory.submissionBlock(unused), "connection");
    assert.equal(old.directory.beginSubmission(unused), undefined);
    old.observers[0].snapshot(baseline([]));
    old.directory.interruptSubmissions();
    assert.equal(next.directory.finishSubmission(reserved, "waiting"), true);

    stopNext();
    stopNext = undefined;
    await Promise.resolve();
    assert.equal(old.directory.submissionStatus(newCard), "unconfirmed");
    assert.equal(old.directory.snapshot().complete, false);
    assert.equal(old.directory.beginSubmission(unused), undefined);
    old.observers[0].snapshot(baseline([]));
    next.observers[0].snapshot(baseline([]));
    assert.equal(old.directory.submissionStatus(newCard), "unconfirmed");
    old.observers[1].snapshot(baseline([]));
    assert.equal(old.directory.submissionStatus(newCard), undefined);
  } finally {
    stopNext?.();
    oldStop();
  }
});

test("inactive live hosts release empty state and retain unresolved reservations", async () => {
  const hosts = new Map();
  type Observer = { snapshot(page: { entries: LiveEntry[]; pageInfo: { hasMore: false } }): void };
  let observer!: Observer;
  const agents = { list: async () => ({ subscription: {
    subscribe: (next: Observer) => { observer = next; return () => {}; },
    release: async () => {},
  } }) } as unknown as PluginPaseoApi["agents"];
  const directory = liveDirectory(agents, host, hosts);
  const stop = directory.subscribe(() => {});
  await Promise.resolve();
  observer.snapshot({ entries: [entry("codex", [request("codex")])], pageInfo: { hasMore: false } });
  assert.ok(directory.beginSubmission(directory.snapshot().cards[0]));
  stop();
  assert.equal(hosts.size, 1);
  const stopAgain = directory.subscribe(() => {});
  await Promise.resolve();
  observer.snapshot({ entries: [], pageInfo: { hasMore: false } });
  stopAgain();
  assert.equal(hosts.size, 0);
});

test("directory retries transient setup and stops retrying after its budget", { timeout: 5000 }, async (t) => {
  const transient = new Error("Transport closed (code 1006)");
  let attempts = 0;
  let failing = false;
  const agents = {
    list: async () => {
      attempts++;
      if (failing || attempts === 1) throw transient;
      return { subscription: {
        subscribe: (observer: { snapshot(page: unknown): void }) => {
          observer.snapshot({ entries: [entry("codex", [request("codex")])], pageInfo: { hasMore: false } });
          return () => {};
        },
        release: async () => {},
      } };
    },
  } as unknown as Pick<PluginPaseoApi["agents"], "list">;
  await new Promise<void>((resolve, reject) => {
    t.after(observeLiveQuestions(agents, host, (cards, complete, error) => {
      if (error) return reject(error);
      if (!complete) return;
      assert.equal(cards.length, 1);
      resolve();
    }));
  });
  assert.equal(attempts, 2);

  failing = true;
  const error = await new Promise<Error | undefined>((resolve) => {
    t.after(observeLiveQuestions(agents, host, (_cards, _complete, failure) => {
      if (failure) resolve(failure);
    }));
  });
  assert.match(error?.message ?? "", /Could not load live questions/);
  assert.equal(attempts, 6);
});

test("directory cancels old setup and releases a late subscription after reconnect", async (t) => {
  let finishOld!: (result: unknown) => void;
  const oldSetup = new Promise((resolve) => { finishOld = resolve; });
  let oldSignal: AbortSignal | undefined;
  let attempts = 0;
  let oldReleased = 0;
  let oldListeners = 0;
  let newReleased = 0;
  const agents = {
    list: async ({ signal }: { signal: AbortSignal }) => {
      if (++attempts === 1) {
        oldSignal = signal;
        return oldSetup;
      }
      return { subscription: {
        subscribe: (observer: { snapshot(page: unknown): void }) => {
          observer.snapshot({ entries: [], pageInfo: { hasMore: false } });
          return () => {};
        },
        release: async () => { newReleased++; },
      } };
    },
  } as unknown as Pick<PluginPaseoApi["agents"], "list">;
  const stop = observeLiveQuestions(agents, host, () => assert.fail("Superseded reader reported data"));
  stop();
  assert.equal(oldSignal?.aborted, true);
  await new Promise<void>((resolve) => {
    t.after(observeLiveQuestions(agents, host, (_cards, complete) => {
      assert.equal(complete, true);
      resolve();
    }));
  });
  finishOld({ subscription: {
    subscribe: () => { oldListeners++; },
    release: async () => { oldReleased++; },
  } });
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(attempts, 2);
  assert.equal(oldListeners, 0);
  assert.equal(oldReleased, 1);
  assert.equal(newReleased, 0);
});
