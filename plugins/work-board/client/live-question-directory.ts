import type { PluginPaseoApi } from "@getpaseo/plugin/client";
import { collectPages } from "../shared/pages";
import { liveCards, type LiveCard, type LiveEntry } from "./live-questions";
import { boardReadRetry } from "./query-recovery";

const query = { scope: "active", filter: { includeArchived: false }, page: { limit: 100 } } as const;

export function observeLiveQuestions(
  agents: Pick<PluginPaseoApi["agents"], "list">,
  hostId: string,
  update: (cards: LiveCard[], complete: boolean, error?: Error) => void,
) {
  let stopped = false;
  let generation = 0;
  let entries = new Map<string, LiveEntry>();
  let duringBaseline: Map<string, LiveEntry | null> | null = null;
  let complete = false;
  let error: Error | undefined;
  let setupRequest: AbortController | undefined;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let pageRequest: AbortController | undefined;
  let release: (() => void) | undefined;

  function report() {
    if (!stopped) update([...entries.values()].flatMap((entry) => liveCards(hostId, entry)), complete, error);
  }
  function failed() {
    if (stopped) return;
    error = new Error("Could not load live questions from this Paseo host.");
    report();
  }

  async function subscribe(attempt = 0) {
    const controller = new AbortController();
    setupRequest = controller;
    let result;
    try {
      result = await agents.list({ ...query, signal: controller.signal, subscribe: {} });
    } catch (failure) {
      if (stopped) return;
      if (boardReadRetry.retry(attempt, failure)) {
        retryTimer = setTimeout(() => { void subscribe(attempt + 1).catch(failed); }, boardReadRetry.retryDelay(attempt));
      } else {
        failed();
      }
      return;
    } finally {
      setupRequest = undefined;
    }
    const { subscription } = result;
    if (stopped) {
      void subscription.release().catch(() => {});
      return;
    }
    let unsubscribe: (() => void) | undefined;
    release = () => {
      unsubscribe?.();
      void subscription.release().catch(() => {});
    };
    unsubscribe = subscription.subscribe({
      snapshot: (first) => {
        if (stopped) return;
        const loading = ++generation;
        pageRequest?.abort();
        entries = new Map(first.entries.map((entry) => [entry.agent.id, entry]));
        error = undefined;
        complete = !first.pageInfo.hasMore;
        duringBaseline = complete ? null : new Map();
        report();
        if (complete) return;

        // Replay updates received while fetching later pages, including removals.
        const controller = new AbortController();
        pageRequest = controller;
        void collectPages<LiveEntry>((cursor) => cursor
          ? agents.list({ ...query, signal: controller.signal, page: { ...query.page, cursor } })
          : Promise.resolve(first)).then((all) => {
          if (stopped || loading !== generation) return;
          entries = new Map(all.map((entry) => [entry.agent.id, entry]));
          for (const [id, entry] of duringBaseline ?? []) {
            if (entry) entries.set(id, entry);
            else entries.delete(id);
          }
          duringBaseline = null;
          complete = true;
          report();
        }).catch(() => {
          if (stopped || loading !== generation) return;
          duringBaseline = null;
          failed();
        });
      },
      update: (message) => {
        if (stopped || message.type !== "agent_update") return;
        const event = message.payload;
        if (event.kind === "remove") {
          entries.delete(event.agentId);
          duringBaseline?.set(event.agentId, null);
        } else {
          const project = event.project === undefined ? entries.get(event.agent.id)?.project : event.project;
          const entry = { agent: event.agent, project };
          entries.set(event.agent.id, entry);
          duringBaseline?.set(event.agent.id, entry);
        }
        report();
      },
      error: () => {
        generation++;
        pageRequest?.abort();
        duringBaseline = null;
        complete = false;
        entries.clear();
        failed();
      },
    });
  }

  void subscribe().catch(failed);
  return () => {
    stopped = true;
    clearTimeout(retryTimer);
    setupRequest?.abort();
    pageRequest?.abort();
    release?.();
  };
}
