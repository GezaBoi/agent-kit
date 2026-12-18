import assert from "node:assert/strict";
import { test } from "node:test";
import { deliverRecordedAnswer, messageIdentity } from "./answer-delivery";
import { durableQueue } from "./local-daemon";
import type { BoardCli } from "./cli";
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
