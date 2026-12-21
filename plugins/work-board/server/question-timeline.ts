import type { PluginHandlerContext, PluginServerContext } from "@getpaseo/plugin/server";
import { timelineQuestions, questionTimelineKind, questionTimelineVersion } from "../shared/question-timeline";
import { BoardCli } from "./cli";
import { resolveScope, verifiedWorkspaceCheckout } from "./scope";

type Timeline = ReturnType<PluginHandlerContext["paseo"]["agents"]["ref"]>["timeline"];

export async function publishQuestions(timeline: Timeline, rows: ReturnType<typeof timelineQuestions>) {
  if (!rows.length || typeof timeline?.append !== "function") return;
  const missing = new Map(rows.map((row) => [row.id, row]));
  let page = await timeline.refetch({ direction: "tail", projection: "projected", limit: 100 });
  while (true) {
    if (page.error || page.gap || page.staleCursor) throw new Error("Could not verify Work Board timeline history.");
    for (const { item } of page.entries) {
      if (item.type === "plugin" && item.pluginId === "work-board") missing.delete(item.id);
    }
    if (!missing.size) return;
    if (!page.hasOlder) break;
    const cursor = page.startCursor;
    if (!cursor) throw new Error("Missing Work Board timeline history cursor.");
    page = await timeline.refetch({ direction: "before", cursor, projection: "projected", limit: 100 });
    if (page.epoch !== cursor.epoch || (page.startCursor && page.startCursor.seq >= cursor.seq)) {
      throw new Error("Work Board timeline history changed during reconciliation.");
    }
  }
  for (const row of missing.values()) {
    await timeline.append({ type: "plugin", kind: questionTimelineKind, version: questionTimelineVersion, ...row });
  }
}

export function registerQuestionTimeline(server: PluginServerContext) {
  return server.addHook("agent.turn.after", async ({ agent }, { paseo }) => {
    if (!agent.workspaceId || agent.background) return;
    try {
      const { cwd } = await resolveScope(paseo, { kind: "workspace", workspaceId: agent.workspaceId });
      const cli = await BoardCli.forRequest();
      const checked = await cli.checkoutIdentities([cwd, agent.cwd]);
      const workspace = verifiedWorkspaceCheckout(checked, cwd);
      const checkout = verifiedWorkspaceCheckout(checked, agent.cwd);
      if (!workspace || !checkout || workspace.repositoryKey !== checkout.repositoryKey) return;
      const board = await cli.list(workspace.cwd);
      if (board.repository_key !== workspace.repositoryKey) return;
      await publishQuestions(paseo.agents.ref(agent.id).timeline, timelineQuestions(board.items, board.repository_key, agent.id));
    } catch (error) {
      console.warn("Could not reconcile Work Board timeline questions.", error);
    }
  });
}
