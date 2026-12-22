import type { PluginHandlerContext, PluginServerContext } from "@getpaseo/plugin/server";
import { isOrchestratorRole } from "../shared/roles";
import {
  questionPlacementId, questionTimelineKind, questionTimelineRef, questionTimelineVersion, timelineQuestions, walkthroughQuestion,
} from "../shared/question-timeline";
import { BoardCli } from "./cli";
import { resolveScope, verifiedWorkspaceCheckout } from "./scope";

type Timeline = ReturnType<PluginHandlerContext["paseo"]["agents"]["ref"]>["timeline"];
type TimelinePage = Awaited<ReturnType<Timeline["refetch"]>>;
type Cursor = NonNullable<TimelinePage["startCursor"]>;
type History = {
  epoch?: string;
  seen: Set<string>;
  before?: Cursor;
  through?: Cursor;
};
const extraPagesPerTurn = 2;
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

function rememberRows(page: TimelinePage, seen: Set<string>) {
  for (const { item } of page.entries) {
    if (item.type !== "plugin" || item.pluginId !== "work-board") continue;
    seen.add(item.id);
    if (item.id.startsWith("walkthrough/") && item.kind === questionTimelineKind && item.version === questionTimelineVersion) {
      const ref = questionTimelineRef.safeParse(item.data);
      if (ref.success) seen.add(questionPlacementId(ref.data));
    }
  }
}

const pageOptions = { projection: "projected", limit: 100 } as const;

function hasInterveningRows(tail: TimelinePage, through: Cursor | undefined) {
  return Boolean(tail.startCursor && through && tail.startCursor.seq > through.seq + 1);
}

async function reconcileHistory(timeline: Timeline, tail: TimelinePage, history: History, rows: ReturnType<typeof timelineQuestions>) {
  // An old chat can have gaps both before the first tail and between recent tails.
  // Keep the cursors so ordinary turns share the work and preserve first placement.
  for (let pages = 0; pages < extraPagesPerTurn && rows.some(({ id }) => !history.seen.has(id)); pages++) {
    const forward = hasInterveningRows(tail, history.through);
    const cursor = forward ? history.through : history.before;
    if (!cursor) break;
    const page = verifiedPage(await timeline.refetch({ ...pageOptions, direction: forward ? "after" : "before", cursor }));
    const next = forward ? page.endCursor : page.startCursor;
    if (page.epoch !== cursor.epoch || (forward ? !next || next.seq <= cursor.seq : next && next.seq >= cursor.seq)) {
      history.epoch = undefined;
      throw new Error("Work Board timeline history changed during reconciliation.");
    }
    rememberRows(page, history.seen);
    if (forward) history.through = next ?? undefined;
    else history.before = page.hasOlder ? next ?? undefined : undefined;
  }
  if (hasInterveningRows(tail, history.through)) return false;
  if (tail.endCursor && (!history.through || tail.endCursor.seq > history.through.seq)) history.through = tail.endCursor;
  return !history.before;
}

export async function publishQuestions(timeline: Timeline, rows: ReturnType<typeof timelineQuestions>,
  history: History = { seen: new Set<string>() }, placement: "automatic" | "walkthrough" = "automatic") {
  if (!rows.length || typeof timeline?.append !== "function") return;
  const tail = verifiedPage(await timeline.refetch({ ...pageOptions, direction: "tail" }));
  if (history.epoch !== tail.epoch) {
    history.epoch = tail.epoch;
    history.before = tail.hasOlder ? tail.startCursor ?? undefined : undefined;
    history.through = tail.endCursor ?? undefined;
    history.seen.clear();
  }
  rememberRows(tail, history.seen);
  if (placement === "automatic" && !await reconcileHistory(timeline, tail, history, rows)) return;
  // An explicit card belongs to this turn. Paseo also uses its stable ID to
  // replace a replay of the same row, even when it has left the recent page.
  for (const row of rows) {
    if (history.seen.has(row.id)) continue;
    const appended = await timeline.append({ type: "plugin", kind: questionTimelineKind, version: questionTimelineVersion, ...row });
    if (appended.epoch !== history.epoch) {
      history.epoch = undefined;
      return;
    }
    history.seen.add(row.id);
    if (placement === "walkthrough") history.seen.add(questionPlacementId(row.data));
  }
}

export function registerQuestionTimeline(server: PluginServerContext) {
  const histories = new Map<string, History>();
  const publications = new Map<string, Promise<void>>();
  function publish(agentId: string, timeline: Timeline, rows: ReturnType<typeof timelineQuestions>, placement: "automatic" | "walkthrough") {
    if (!rows.length) return;
    const pending = publications.get(agentId) ?? Promise.resolve();
    const write = pending.catch(() => {}).then(async () => {
      const history = histories.get(agentId) ?? { seen: new Set<string>() };
      histories.delete(agentId);
      histories.set(agentId, history);
      if (histories.size > rememberedChats) histories.delete(histories.keys().next().value!);
      await publishQuestions(timeline, rows, history, placement);
    }).finally(() => {
      if (publications.get(agentId) === write) publications.delete(agentId);
    });
    publications.set(agentId, write);
    return write;
  }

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
            if (selection) await publish(agent.id, handle.timeline,
              walkthroughQuestion(board.items, board.repository_key, selection.deliverable, selection.questionId, turnId), "walkthrough");
            return;
          }
        }
      }
      await publish(agent.id, handle.timeline, timelineQuestions(board.items, board.repository_key, agent.id), "automatic");
    } catch (error) {
      console.warn("Could not reconcile Work Board timeline questions.", error);
    }
  });
}
