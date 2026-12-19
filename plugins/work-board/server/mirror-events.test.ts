import assert from "node:assert/strict";
import { setTimeout as delay } from "node:timers/promises";
import { test } from "node:test";
import { mirrorEvent, type MirrorEvent, type MirrorLink } from "../shared/mirror";
import type { BoardCli } from "./cli";
import { mirrorEventSessions } from "./mirror-events";

test("feedback events validate comment length in Unicode code points", () => {
  const event = (comment: string) => ({ sequence: 1, status: "pending", feedback: { comment, pins: [] } });
  assert.equal(mirrorEvent.safeParse(event("😀".repeat(4000))).success, true);
  assert.equal(mirrorEvent.safeParse(event("😀".repeat(4001))).success, false);
});

test("answer streams multiplex by origin and resume feedback from the acknowledged cursor", async t => {
  const link = (label: string, origin: string, receives = true): MirrorLink => ({
    key: label.repeat(64), checkout: "/fixture/" + label, file: label + ".json", source: label, origin, receives,
  });
  const origin = "https://board.example.test";
  const alpha = link("a", origin);
  const beta = link("b", origin);
  const gamma = link("c", "https://other.example.test");
  const disabled = link("d", origin, false);
  const links = [alpha, beta, gamma, disabled];
  const streams = new Map<string, {
    keys: string[]; ready: () => void; wake: (keys: string[]) => void; disconnect: () => void;
  }>();
  const cursors = new Map<string, number>();
  const reads: [string, number][] = [];
  const deliveries: [string, number, string][] = [];
  const acknowledgements: [string, number, string | undefined][] = [];
  const pending: MirrorEvent[] = [{ sequence: 1, status: "pending" }, { sequence: 2, status: "withdrawn" }];
  const feedback: MirrorEvent = { sequence: 3, status: "pending", feedback: {
    comment: "Increase the spacing",
    pins: [{ kind: "html", attachment_hash: "1".repeat(64), x: 0.25, y: 0.75, screen: "main",
      viewport_width: 390, viewport_height: 540 }],
  } };
  const receivedFeedback: Array<MirrorEvent["feedback"]> = [];
  let releaseDelivery = () => {};
  const delivery = new Promise<void>(resolve => { releaseDelivery = resolve; });
  t.after(() => releaseDelivery());
  const cli: Pick<BoardCli, "mirrorEvents" | "acknowledgeMirrorEvent" | "mirrorTransport"> = {
    mirrorTransport(address, subscriptions, ready, wake) {
      let close = () => {};
      const closed = new Promise<void>(resolve => { close = resolve; });
      streams.set(address, { keys: subscriptions.map(({ key }) => key), ready, wake, disconnect: close });
      return { closed, close };
    },
    async mirrorEvents(binding) {
      const cursor = cursors.get(binding.key) ?? 0;
      reads.push([binding.source, cursor]);
      return { events: binding === alpha ? pending.filter(event => event.sequence > cursor) : [], server_person: binding.source };
    },
    async acknowledgeMirrorEvent(binding, sequence, outcome) {
      acknowledgements.push([binding.source, sequence, outcome]);
      cursors.set(binding.key, sequence);
      return { cursor: sequence };
    },
  };
  const worker = mirrorEventSessions(async () => cli as BoardCli, async (binding, event, actor) => {
    deliveries.push([binding.source, event.sequence, actor]);
    if (event.feedback) receivedFeedback.push(event.feedback);
    await delivery;
    return "delivered";
  });
  t.after(worker.close);

  async function until(predicate: () => boolean) {
    for (let attempt = 0; attempt < 160 && !predicate(); attempt++) await delay(25);
    assert.ok(predicate());
  }

  worker.reconcile(links);
  await until(() => streams.size === 2);
  const first = streams.get(origin)!;
  assert.deepEqual(first.keys, [alpha.key, beta.key]);
  assert.deepEqual(streams.get(gamma.origin)?.keys, [gamma.key]);
  first.wake([alpha.key, gamma.key, disabled.key]);
  await until(() => deliveries.length === 1);
  first.wake([alpha.key]);
  assert.deepEqual(reads, [["a", 0]]);
  assert.deepEqual(acknowledgements, []);
  releaseDelivery();
  await until(() => acknowledgements.length === 2);
  assert.deepEqual(acknowledgements, [["a", 1, "delivered"], ["a", 2, undefined]]);

  first.disconnect();
  pending.push(feedback);
  await until(() => streams.get(origin) !== first);
  const resumed = streams.get(origin)!;
  const priorReads = reads.length;
  resumed.ready();
  await until(() => reads.length >= priorReads + 2);
  assert.deepEqual(reads.slice(priorReads, priorReads + 2), [["a", 2], ["b", 0]]);
  await until(() => acknowledgements.length === 3);
  assert.deepEqual(acknowledgements[2], ["a", 3, "delivered"]);
  const afterFeedback = reads.length;
  resumed.wake([alpha.key]);
  await until(() => reads.length > afterFeedback);
  assert.deepEqual(deliveries, [["a", 1, "a"], ["a", 3, "a"]]);
  assert.deepEqual(receivedFeedback, [feedback.feedback]);
});
