import type { PluginHandlerContext, PluginServerContext } from "@getpaseo/plugin/server";
import { isOrchestratorRole } from "../shared/roles";
import {
  questionPlacementId, questionTimelineKind, questionTimelineRef, questionTimelineVersion, timelineQuestions, walkthroughQuestion,
} from "../shared/question-timeline";
import { BoardCli } from "./cli";
import { resolveScope, verifiedWorkspaceCheckout } from "./scope";

type Timeline = ReturnType<PluginHandlerContext["paseo"]["agents"]["ref"]>["timeline"];
type TimelinePage = Awaited<ReturnType<Timeline["refetch"]>>;
type History = {
  epoch?: string;
  seen: Set<string>;
  before?: NonNullable<TimelinePage["startCursor"]>;
};
const olderPagesPerTurn = 2;
const rememberedChats = 64;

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

function verifiedPage(page: TimelinePage) {
  if (page.error || page.gap || page.staleCursor) throw new Error("Could not verify Work Board timeline history.");
  if (page.hasOlder && !page.startCursor) throw new Error("Missing Work Board timeline history cursor.");
  return page;
}

function rememberRows(page: TimelinePage, seen: Set<string>, automatic: boolean) {
  for (const { item } of page.entries) {
    if (item.type !== "plugin" || item.pluginId !== "work-board") continue;
    seen.add(item.id);
    if (automatic && item.id.startsWith("walkthrough/") && item.kind === questionTimelineKind && item.version === questionTimelineVersion) {
      const ref = questionTimelineRef.safeParse(item.data);
      if (ref.success) seen.add(questionPlacementId(ref.data));
    }
  }
}

export async function publishQuestions(timeline: Timeline, rows: ReturnType<typeof timelineQuestions>, history?: History) {
  if (!rows.length || typeof timeline?.append !== "function") return;
  const options = { projection: "projected", limit: 100 } as const;
  const tail = verifiedPage(await timeline.refetch({ ...options, direction: "tail" }));
  const seen = history?.seen ?? new Set<string>();
  if (history && history.epoch !== tail.epoch) {
    history.epoch = tail.epoch;
    history.before = tail.hasOlder ? tail.startCursor ?? undefined : undefined;
    seen.clear();
  }
  rememberRows(tail, seen, Boolean(history));
  if (history) {
    // Keep an automatic card at its first placement. Resume the initial scan on
    // a later turn if this chat has more older pages than the per-turn budget.
    for (let pages = 0; history.before && pages < olderPagesPerTurn && rows.some(({ id }) => !seen.has(id)); pages++) {
      const cursor = history.before;
      const page = verifiedPage(await timeline.refetch({ ...options, direction: "before", cursor }));
      if (page.epoch !== cursor.epoch || (page.startCursor && page.startCursor.seq >= cursor.seq)) {
        history.epoch = undefined;
        throw new Error("Work Board timeline history changed during reconciliation.");
      }
      rememberRows(page, seen, true);
      history.before = page.hasOlder ? page.startCursor ?? undefined : undefined;
    }
    if (history.before) return;
  }
  // An explicit card belongs to this turn. Paseo also uses its stable ID to
  // replace a replay of the same row, even when it has left the recent page.
  for (const row of rows) {
    if (seen.has(row.id)) continue;
    await timeline.append({ type: "plugin", kind: questionTimelineKind, version: questionTimelineVersion, ...row });
    seen.add(row.id);
  }
}

export function registerQuestionTimeline(server: PluginServerContext) {
  const histories = new Map<string, History>();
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
      if (turnId && outcome.kind === "completed" && typeof handle.timeline?.append === "function"
        && board.items.some((item) => item.questions.some(({ state }) => state === "with_owner"))) {
        const verified = await handle.refresh().catch(() => null);
        if (verified?.agent.id === agent.id && verified.agent.workspaceId === agent.workspaceId
          && !verified.agent.archivedAt && !verified.agent.internal && verified.project?.projectKey === projectId
          && isOrchestratorRole(verified.agent.labels.role)) {
          const selection = await walkthroughSelection(handle.timeline, turnId);
          if (selection !== undefined) {
            if (selection) await publishQuestions(handle.timeline,
              walkthroughQuestion(board.items, board.repository_key, selection.deliverable, selection.questionId, turnId));
            return;
          }
        }
      }
      const rows = timelineQuestions(board.items, board.repository_key, agent.id);
      if (!rows.length) return;
      const history = histories.get(agent.id) ?? { seen: new Set<string>() };
      histories.delete(agent.id);
      histories.set(agent.id, history);
      if (histories.size > rememberedChats) histories.delete(histories.keys().next().value!);
      await publishQuestions(handle.timeline, rows, history);
    } catch (error) {
      console.warn("Could not reconcile Work Board timeline questions.", error);
    }
  });
}
