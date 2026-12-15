import assert from "node:assert/strict";
import { test } from "node:test";
import type { PluginPaseoApi } from "@getpaseo/plugin/client";
import { observeLiveQuestions } from "../client/live-question-directory";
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
      assert.equal(complete, true);
      assert.equal(cards.length, 1);
      resolve();
    }));
  });
  assert.equal(attempts, 2);

  failing = true;
  const error = await new Promise<Error | undefined>((resolve) => {
    t.after(observeLiveQuestions(agents, host, (_cards, _complete, failure) => resolve(failure)));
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
