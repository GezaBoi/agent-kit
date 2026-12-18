import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { deliverRecordedAnswer, messageIdentity } from "./answer-delivery";
import { connectLocalDaemon, durableQueue } from "./local-daemon";
import { BoardCli } from "./cli";
import type { Daemon } from "./scope";

test("local answer replay uses the same durable Paseo message ID and different answer revisions do not collide", async () => {
  const repository = "fixture-repository";
  const revision = "2026-01-02T03:04:05Z";
  const id = messageIdentity(repository, "fixture", "q-1", revision);
  assert.notEqual(id, messageIdentity(repository, "fixture", "q-2", revision));
  assert.notEqual(id, messageIdentity(repository, "fixture", "q-1", revision + "1"));
  const sent: string[] = [];
  const agent = { id: "agent-alpha", workspaceId: "workspace-alpha", cwd: "/fixture" };
  const handle = {
    refresh: async () => ({ agent }),
    send: async (_message: string, options: { messageId: string; activeTurnBehavior: string }) => {
      assert.equal(options.activeTurnBehavior, "queue");
      sent.push(options.messageId);
    },
  };
  const paseo = { workspaces: { ref: () => ({ refresh: async () => ({
    id: agent.workspaceId, projectKind: "git", workspaceDirectory: "/fixture",
  }) }) } } as unknown as Daemon;
  const cli = { checkoutIdentities: async () => new Map([["/fixture", { repositoryKey: repository, checkoutRoot: "/fixture" }]]) } as unknown as BoardCli;
  const recipient = { handle: handle as unknown as ReturnType<Daemon["agents"]["ref"]>,
    agentId: agent.id, workspaceId: agent.workspaceId };
  assert.equal(await deliverRecordedAnswer(paseo, cli, repository, recipient, "Answer", id), "accepted");
  assert.equal(await deliverRecordedAnswer(paseo, cli, repository, recipient, "Answer",
    messageIdentity(repository, "fixture", "q-1", revision)), "accepted");
  assert.deepEqual(sent, [id, id]);
  assert.equal(durableQueue("0.20.0"), false);
  assert.equal(durableQueue("0.21.5"), false);
  assert.equal(durableQueue("0.21.6"), true);
  assert.equal(durableQueue("0.21.6-beta"), false);
});

const fixtureAgent = process.env.AGENT_KIT_ANSWER_FIXTURE_AGENT;
const fixtureReceipts = process.env.AGENT_KIT_ANSWER_FIXTURE_RECEIPTS;

test("isolated Paseo delivers a replayed answer once across connections", {
  skip: !fixtureAgent || !fixtureReceipts, timeout: 20_000,
}, async () => {
  assert.ok(fixtureAgent && fixtureReceipts && process.env.PASEO_HOME);
  const cli = await BoardCli.forRequest();
  const revision = randomUUID();
  const answer = "Fixture answer " + revision;
  const marker = "Fixture next revision " + revision;
  const id = (value: string) => messageIdentity("fixture", "deliverable", "question", value);

  async function send(messages: [string, string][]) {
    const daemon = await connectLocalDaemon();
    try {
      assert.equal(daemon.durable, true);
      const handle = daemon.paseo.agents.ref(fixtureAgent!);
      const result = await handle.refresh();
      assert.ok(result?.agent.workspaceId);
      assert.equal(result.agent.provider, "board-answer-fixture");
      const repository = (await cli.checkoutIdentities([result.agent.cwd])).get(result.agent.cwd);
      assert.ok(repository);
      const recipient = { handle, agentId: result.agent.id, workspaceId: result.agent.workspaceId };
      for (const [message, messageId] of messages) {
        assert.equal(await deliverRecordedAnswer(daemon.paseo, cli, repository.repositoryKey, recipient, message, messageId),
          "accepted");
      }
    } finally {
      await daemon.close();
    }
  }

  async function receipts(expected: string) {
    for (let attempt = 0; attempt < 75; attempt++) {
      const rows = (await readFile(fixtureReceipts!, "utf8")).split("\n");
      if (rows.some(row => row.includes(expected))) return rows;
      await delay(100);
    }
    assert.fail("The isolated provider never received " + expected);
  }

  await send([[answer, id(revision)]]);
  await receipts(answer);
  await send([[answer, id(revision)], [marker, id(revision + "-next")]]);
  const rows = await receipts(marker);
  assert.equal(rows.filter(row => row.includes(answer)).length, 1);
  assert.equal(rows.filter(row => row.includes(marker)).length, 1);
});
