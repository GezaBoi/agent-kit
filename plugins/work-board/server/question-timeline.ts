import type { PluginHandlerContext, PluginServerContext } from "@getpaseo/plugin/server";
import { isOrchestratorRole } from "../shared/roles";
import { timelineQuestions, walkthroughQuestion, questionTimelineKind, questionTimelineVersion } from "../shared/question-timeline";
import { BoardCli } from "./cli";
import { resolveScope, verifiedWorkspaceCheckout } from "./scope";

type Timeline = ReturnType<PluginHandlerContext["paseo"]["agents"]["ref"]>["timeline"];

async function walkthroughSelection(timeline: Timeline, turnId: string) {
  const page = await timeline.refetch({ direction: "tail", limit: 1, wholeTurns: true, projection: "projected" });
  if (page.error || page.gap || page.staleCursor) throw new Error("Could not verify the Work Board walk-through turn.");
  const finalMessage = page.entries.flatMap(({ turnId: id, item }) =>
    id === turnId && item.type === "assistant_message" && item.text.trim() ? [item.text] : []).at(-1);
  const lastLine = finalMessage?.trimEnd().split("\n").at(-1)?.trim();
  if (lastLine === "Say continue for the next Work Board item.") return null;
  if (!lastLine || !/^Work Board walk-through\s*·/.test(lastLine)) return undefined;
  const match = lastLine.match(/^Work Board walk-through · ([a-z0-9][a-z0-9_-]{0,99})\/([a-z0-9][a-z0-9_-]{0,99})$/);
  return match ? { deliverable: match[1], questionId: match[2] } : null;
}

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
  return server.addHook("agent.turn.after", async ({ agent, turnId, outcome }, { paseo }) => {
    if (!agent.workspaceId || agent.background) return;
    try {
      const { cwd, projectId } = await resolveScope(paseo, { kind: "workspace", workspaceId: agent.workspaceId });
      const cli = await BoardCli.forRequest();
      const checked = await cli.checkoutIdentities([...new Set([cwd, agent.cwd])]);
      const workspace = verifiedWorkspaceCheckout(checked, cwd);
      if (!workspace || checked.get(agent.cwd)?.repositoryKey !== workspace.repositoryKey) return;
      const board = await cli.list(workspace.cwd);
      if (board.repository_key !== workspace.repositoryKey) return;
      const handle = paseo.agents.ref(agent.id);
      let rows = timelineQuestions(board.items, board.repository_key, agent.id);
      if (turnId && outcome.kind === "completed" && typeof handle.timeline?.append === "function"
        && board.items.some((item) => item.questions.some(({ state }) => state === "with_owner"))) {
        const verified = await handle.refresh().catch(() => null);
        if (verified?.agent.id === agent.id && verified.agent.workspaceId === agent.workspaceId
          && !verified.agent.archivedAt && !verified.agent.internal && verified.project?.projectKey === projectId
          && isOrchestratorRole(verified.agent.labels.role)) {
          const selection = await walkthroughSelection(handle.timeline, turnId);
          if (selection !== undefined) rows = selection
            ? walkthroughQuestion(board.items, board.repository_key, selection.deliverable, selection.questionId) : [];
        }
      }
      await publishQuestions(handle.timeline, rows);
    } catch (error) {
      console.warn("Could not reconcile Work Board timeline questions.", error);
    }
  });
}
