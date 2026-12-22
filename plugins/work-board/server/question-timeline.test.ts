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
    refetch: async () => ({ entries: [{ item: { type: "plugin", pluginId: "other-plugin", id: row.id } }], hasOlder: false }),
    append: async (item: unknown) => { appended.push(item); },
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
