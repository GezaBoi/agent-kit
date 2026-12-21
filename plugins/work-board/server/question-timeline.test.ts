import assert from "node:assert/strict";
import { test } from "node:test";
import { publishQuestions } from "./question-timeline";

type Timeline = Parameters<typeof publishQuestions>[0];
const row = { id: "repo/work/question", data: { repositoryKey: "repo", deliverable: "work", questionId: "question" } };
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
  await publishQuestions(timeline, [row]);
  assert.deepEqual(calls, [
    { direction: "tail", projection: "projected", limit: 100 },
    { direction: "before", cursor, projection: "projected", limit: 100 },
  ]);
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
