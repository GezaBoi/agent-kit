import assert from "node:assert/strict";
import { test } from "node:test";
import { publishQuestions } from "./question-timeline";

type Timeline = Parameters<typeof publishQuestions>[0];
const repositoryKey = "a".repeat(64);
const row = { id: `${repositoryKey}/work/question`, data: { repositoryKey, deliverable: "work", questionId: "question" } };
const cursor = { epoch: "history", seq: 10 };

test("a question found on an older projected page stays at its first placement", async () => {
  const calls: unknown[] = [];
  const timeline = {
    async refetch(options: unknown) {
      calls.push(options);
      return calls.length === 1 ? { epoch: cursor.epoch, entries: [], startCursor: cursor, hasOlder: true }
        : { epoch: cursor.epoch, entries: [{ item: { type: "plugin", pluginId: "work-board", id: row.id } }], hasOlder: false };
    },
    append: () => assert.fail("Appended a question already in projected history"),
  } as unknown as Timeline;
  await publishQuestions(timeline, [row], { seen: new Set() });
  assert.deepEqual(calls, [
    { direction: "tail", projection: "projected", limit: 100 },
    { direction: "before", cursor, projection: "projected", limit: 100 },
  ]);
});

test("an automatic question resumes a bounded history scan without moving a previous placement", async () => {
  const cursors: number[] = [];
  const timeline = {
    async refetch(options: { direction: string; cursor?: { seq: number } }) {
      const seq = options.cursor ? options.cursor.seq - 100 : 500;
      cursors.push(seq);
      return seq === 100
        ? { epoch: cursor.epoch, entries: [{ item: { type: "plugin", pluginId: "work-board", id: row.id } }], hasOlder: false }
        : { epoch: cursor.epoch, entries: [], startCursor: { epoch: cursor.epoch, seq }, hasOlder: true };
    },
    append: () => assert.fail("Appended a question before verifying its first placement"),
  } as unknown as Timeline;
  const history = { seen: new Set<string>() };
  await publishQuestions(timeline, [row], history);
  assert.deepEqual(cursors, [500, 400, 300]);
  await publishQuestions(timeline, [row], history);
  assert.deepEqual(cursors, [500, 400, 300, 500, 200, 100]);
  await publishQuestions(timeline, [row], history);
  assert.deepEqual(cursors, [500, 400, 300, 500, 200, 100, 500]);
});

test("only this plugin's existing stable item suppresses publication", async () => {
  const appended: unknown[] = [];
  const timeline = {
    refetch: async () => ({ epoch: cursor.epoch,
      entries: [{ item: { type: "plugin", pluginId: "other-plugin", id: row.id } }], hasOlder: false }),
    append: async (item: unknown) => {
      appended.push(item);
      return cursor;
    },
  } as unknown as Timeline;
  await publishQuestions(timeline, [row]);
  assert.deepEqual(appended, [{ type: "plugin", kind: "board-question", version: 1, ...row }]);
});

test("an automatic question keeps an earlier explicit presentation as its first placement", async () => {
  const timeline = {
    refetch: async () => ({ epoch: cursor.epoch, hasOlder: false, entries: [{
      item: { ...row, type: "plugin", pluginId: "work-board", kind: "board-question", version: 1, id: "walkthrough/first" },
    }] }),
    append: () => assert.fail("Appended an automatic copy after the question was presented explicitly"),
  } as unknown as Timeline;
  await publishQuestions(timeline, [row], { seen: new Set() });
});

const explicit = { ...row, id: "walkthrough/first" };
const explicitEntry = { item: { ...explicit, type: "plugin", pluginId: "work-board", kind: "board-question", version: 1 } };

test("an automatic question checks the gap between disjoint tails within the shared page budget", async () => {
  const at = (seq: number) => ({ epoch: cursor.epoch, seq });
  const scanned: number[] = [];
  let latest = 100;
  const writes: unknown[] = [];
  const timeline = {
    async refetch({ direction, cursor }: { direction: string; cursor?: { seq: number } }) {
      if (direction === "tail") return { epoch: at(latest).epoch, entries: [], startCursor: at(latest - 99), endCursor: at(latest), hasOlder: latest > 100 };
      assert.equal(direction, "after");
      assert.ok(cursor);
      scanned.push(cursor.seq);
      return { epoch: at(latest).epoch, startCursor: at(cursor.seq + 1), endCursor: at(cursor.seq + 100),
        entries: cursor.seq === 300 ? [explicitEntry] : [] };
    },
    async append(item: { id: string }) {
      writes.push(item.id);
      return at(100);
    },
  } as unknown as Timeline;
  const history = { seen: new Set<string>() };
  await publishQuestions(timeline, [{ ...row, id: "an-initial-card" }], history);
  latest = 500;
  await publishQuestions(timeline, [row], history);
  assert.deepEqual(scanned, [100, 200]);
  assert.deepEqual(writes, ["an-initial-card"]);
  await publishQuestions(timeline, [row], history);
  assert.deepEqual(scanned, [100, 200, 300]);
  assert.deepEqual(writes, ["an-initial-card"]);
});

test("a walkthrough is remembered beyond the latest page and a cold replay replaces its stable row", async () => {
  const saved = new Map<string, unknown>();
  let writes = 0;
  let tail = 100;
  const timeline = {
    async refetch({ direction }: { direction: string }) {
      assert.equal(direction, "tail");
      return { epoch: cursor.epoch, startCursor: { ...cursor, seq: tail - 99 }, endCursor: { ...cursor, seq: tail },
        entries: [], hasOlder: tail > 100 };
    },
    async append(item: { id: string }) {
      assert.equal(item.id, explicit.id);
      writes++;
      // The Paseo projection keeps only the last row for a plugin-local ID.
      saved.set(item.id, item);
      return { ...cursor, seq: tail + 1 };
    },
  } as unknown as Timeline;
  const history = { seen: new Set<string>() };
  await publishQuestions(timeline, [explicit], history, "walkthrough");
  tail = 600;
  await publishQuestions(timeline, [row], history);
  await publishQuestions(timeline, [explicit], history, "walkthrough");
  assert.equal(writes, 1);
  await publishQuestions(timeline, [explicit], undefined, "walkthrough");
  assert.equal(writes, 2);
  assert.equal(saved.size, 1);
});

test("resumable history discards the old cursor and placements on timeline epoch replacement", async () => {
  const scanned: string[] = [];
  let epoch = "before-replacement";
  let writes = 0;
  const timeline = {
    async refetch({ direction, cursor }: { direction: string; cursor?: { seq: number; epoch: string } }) {
      if (epoch === "replacement") {
        assert.equal(direction, "tail");
        return { epoch, entries: [], hasOlder: false };
      }
      const seq = cursor ? cursor.seq - 100 : 500;
      if (cursor) scanned.push(cursor.epoch);
      return { epoch, entries: [], hasOlder: true, startCursor: { epoch, seq } };
    },
    async append(item: { id: string }) {
      assert.equal(item.id, row.id);
      writes++;
      return { epoch, seq: 1 };
    },
  } as unknown as Timeline;
  const history = { seen: new Set<string>() };
  await publishQuestions(timeline, [row], history);
  assert.deepEqual(scanned, ["before-replacement", "before-replacement"]);
  assert.equal(writes, 0);
  epoch = "replacement";
  await publishQuestions(timeline, [row], history);
  assert.equal(writes, 1);
});
