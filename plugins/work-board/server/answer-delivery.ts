import { createHash } from "node:crypto";
import type { BoardCli } from "./cli";
import { verifyRecipientCheckout } from "./recipients";
import type { Daemon } from "./scope";

export function messageIdentity(...scope: readonly (string | number)[]) {
  return createHash("sha256").update(JSON.stringify(["work-board-answer", ...scope])).digest("hex");
}

type Recipient = {
  handle: ReturnType<Daemon["agents"]["ref"]>;
  agentId: string;
  workspaceId: string;
};

export async function deliverRecordedAnswer(
  paseo: Daemon, cli: BoardCli, repository: string, recipient: Recipient, message: string, messageId?: string,
): Promise<"accepted" | "unconfirmed" | "not_sent"> {
  try {
    const agent = (await recipient.handle.refresh())?.agent;
    if (agent?.id !== recipient.agentId || agent.workspaceId !== recipient.workspaceId ||
        agent.internal || agent.archivedAt) return "not_sent";
    await verifyRecipientCheckout(paseo, cli, repository, recipient.workspaceId, agent.cwd);
  } catch {
    return "not_sent";
  }
  try {
    await recipient.handle.send(message, {
      activeTurnBehavior: "queue",
      ...(messageId ? { messageId } : {}),
    });
    return "accepted";
  } catch {
    return "unconfirmed";
  }
}
