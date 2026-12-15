import type { PluginPaseoApi } from "@getpaseo/plugin/client";
import { collectPages } from "../shared/pages";
import { liveCards, type LiveCard, type LiveEntry } from "./live-questions";
import { boardReadRetry } from "./query-recovery";

const query = { scope: "active", filter: { includeArchived: false }, page: { limit: 100 } } as const;
const stableObservationMs = 10_000;
type Observation = { setup?: AbortController; pages?: AbortController; release?: () => void; completeSince?: number };

export function observeLiveQuestions(
  agents: Pick<PluginPaseoApi["agents"], "list">,
  hostId: string,
  update: (cards: LiveCard[], complete: boolean, error?: Error, recovering?: true) => void,
) {
  let stopped = false;
  let active: Observation | undefined;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let failures = 0;
  let recovering = false;
  let lastComplete: LiveCard[] = [];

  function dispose() {
    const previous = active;
    active = undefined;
    previous?.setup?.abort();
    previous?.pages?.abort();
    previous?.release?.();
  }

  function resetFailuresIfStable(observation: Observation) {
    if (observation.completeSince !== undefined && Date.now() - observation.completeSince >= stableObservationMs) {
      failures = 0;
    }
  }

  function failed(observation: Observation, error: unknown) {
    if (stopped || active !== observation) return;
    dispose();
    recovering = true;
    // The host hook unsubscribes when the host goes offline. The SDK may also report it first.
    const offline = error instanceof Error && error.message.startsWith("Paseo host is disconnected: ");
    resetFailuresIfStable(observation);
    const attempt = failures++;
    if (!offline && boardReadRetry.retry(attempt, error)) {
      retryTimer = setTimeout(() => {
        retryTimer = undefined;
        if (!stopped) void subscribe();
      }, boardReadRetry.retryDelay(attempt));
      update(lastComplete, false, undefined, true);
    } else {
      update(lastComplete, false, new Error("Could not load live questions from this Paseo host."), true);
    }
  }

  async function subscribe() {
    const setup = new AbortController();
    const observation: Observation = { setup };
    active = observation;
    const current = () => !stopped && active === observation;
    let entries = new Map<string, LiveEntry>();
    let duringBaseline: Map<string, LiveEntry | null> | null = null;
    let complete = false;

    function report() {
      if (!current()) return;
      if (recovering && !complete) return;
      const cards = [...entries.values()].flatMap((entry) => liveCards(hostId, entry));
      if (complete) {
        lastComplete = cards;
        observation.completeSince ??= Date.now();
        recovering = false;
      }
      update(cards, complete);
    }

    try {
      const { subscription } = await agents.list({ ...query, signal: setup.signal, subscribe: {} });
      delete observation.setup;
      if (!current()) {
        void subscription.release().catch(() => {});
        return;
      }
      let unsubscribe: (() => void) | undefined;
      observation.release = () => {
        unsubscribe?.();
        void subscription.release().catch(() => {});
      };
      unsubscribe = subscription.subscribe({
        snapshot: (first) => {
          if (!current()) return;
          observation.pages?.abort();
          delete observation.pages;
          entries = new Map(first.entries.map((entry) => [entry.agent.id, entry]));
          complete = !first.pageInfo.hasMore;
          if (!complete) {
            resetFailuresIfStable(observation);
            delete observation.completeSince;
          }
          duringBaseline = complete ? null : new Map();
          const controller = complete ? null : new AbortController();
          if (controller) observation.pages = controller;
          report();
          if (!controller) return;

          // Replay updates received while fetching later pages, including removals.
          const ownsPages = () => current() && observation.pages === controller;
          if (!ownsPages()) return;
          void collectPages<LiveEntry>((cursor) => {
            if (!ownsPages()) throw new Error("The live snapshot changed.");
            return cursor ? agents.list({ ...query, signal: controller.signal, page: { ...query.page, cursor } })
              : Promise.resolve(first);
          }).then((all) => {
            if (!ownsPages()) return;
            delete observation.pages;
            entries = new Map(all.map((entry) => [entry.agent.id, entry]));
            for (const [id, entry] of duringBaseline ?? []) {
              if (entry) entries.set(id, entry);
              else entries.delete(id);
            }
            duringBaseline = null;
            complete = true;
            report();
          }).catch((failure) => {
            if (ownsPages()) failed(observation, failure);
          });
        },
        update: (message) => {
          if (!current() || message.type !== "agent_update") return;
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
        error: (failure) => failed(observation, failure),
      });
      if (!current()) unsubscribe();
    } catch (failure) {
      failed(observation, failure);
    }
  }

  void subscribe();
  return () => {
    stopped = true;
    clearTimeout(retryTimer);
    dispose();
  };
}

export type LiveDirectory = { cards: LiveCard[]; complete: boolean; error?: Error; recovering?: true };
const empty: LiveDirectory = { cards: [], complete: false };

type SubmissionStatus = "waiting" | "unconfirmed";
type Submission = { key: string; state: "dispatching" | SubmissionStatus };
export type LiveSubmissionBlock = "capacity" | "connection";
export const liveSubmissionLimit = 64;
const submissionKey = ({ key, form }: LiveCard) => JSON.stringify([key, form?.signature]);

type LiveRegistration = { start: (host: LiveHost) => void; stop: () => void; notify: () => void };
type LiveHost = {
  authority?: LiveRegistration;
  registrations: Set<LiveRegistration>;
  snapshot: LiveDirectory;
  latest: LiveDirectory;
  hidden: Map<string, string>;
  submissions: Map<string, Submission>;
};

function publish(host: LiveHost) {
  host.snapshot = {
    ...host.latest,
    cards: host.latest.cards.filter(({ key, form }) => !form || host.hidden.get(key) !== form.signature),
  };
  for (const registration of host.registrations) registration.notify();
}

function interrupt(host: LiveHost) {
  let updated = false;
  for (const entry of host.submissions.values()) {
    if (entry.state === "unconfirmed") continue;
    entry.state = "unconfirmed";
    updated = true;
  }
  return updated;
}

function activate(host: LiveHost, registration?: LiveRegistration) {
  host.authority?.stop();
  host.authority = registration;
  interrupt(host);
  host.hidden.clear();
  host.latest = empty;
  registration?.start(host);
  publish(host);
}

export function liveDirectory(
  agents: Pick<PluginPaseoApi["agents"], "list">, hostId: string, hosts = new Map<string, LiveHost>(),
) {
  let stop: (() => void) | undefined;
  const listeners = new Set<() => void>();
  const registration: LiveRegistration = {
    start(host) {
      stop = observeLiveQuestions(agents, hostId, (cards, complete, error, recovering) => {
        if (host.authority !== registration) return;
        host.latest = { cards, complete, error, ...(recovering ? { recovering } : {}) };
        if (recovering) interrupt(host);
        if (complete) {
          const signatures = new Map(cards.map(({ key, form }) => [key, form?.signature]));
          for (const [key, signature] of host.hidden) {
            if (signatures.get(key) !== signature) host.hidden.delete(key);
          }
          if (host.submissions.size) {
            const current = new Set(cards.map(submissionKey));
            for (const key of host.submissions.keys()) {
              if (!current.has(key)) host.submissions.delete(key);
            }
          }
        }
        publish(host);
      });
    },
    stop() {
      stop?.();
      stop = undefined;
    },
    notify() {
      for (const listener of listeners) listener();
    },
  };

  function authoritativeHost() {
    const host = hosts.get(hostId);
    return host?.authority === registration ? host : undefined;
  }

  function submissionBlock(card: LiveCard): LiveSubmissionBlock | undefined {
    const host = authoritativeHost();
    if (!host || host.latest.recovering) return "connection";
    if (host.submissions.size >= liveSubmissionLimit && !host.submissions.has(submissionKey(card))) return "capacity";
  }

  return {
    snapshot: () => hosts.get(hostId)?.snapshot ?? empty,
    subscribe(listener: () => void) {
      const first = listeners.size === 0;
      listeners.add(listener);
      if (first) {
        let host = hosts.get(hostId);
        if (!host) {
          host = { registrations: new Set(), snapshot: empty, latest: empty, hidden: new Map(), submissions: new Map() };
          hosts.set(hostId, host);
        }
        host.registrations.add(registration);
        activate(host, registration);
      }
      return () => {
        listeners.delete(listener);
        if (listeners.size) return;
        const host = hosts.get(hostId);
        if (!host?.registrations.delete(registration)) return;
        if (host.authority === registration) activate(host, [...host.registrations].at(-1));
        if (!host.registrations.size && !host.submissions.size) hosts.delete(hostId);
      };
    },
    hide(key: string, signature: string) {
      const host = authoritativeHost();
      if (!host || host.latest.recovering) return;
      host.hidden.set(key, signature);
      publish(host);
    },
    submissionStatus(card: LiveCard): SubmissionStatus | undefined {
      const state = hosts.get(hostId)?.submissions.get(submissionKey(card))?.state;
      return state === "dispatching" ? "waiting" : state;
    },
    submissionBlock,
    beginSubmission(card: LiveCard) {
      const host = authoritativeHost();
      const signature = card.form?.signature;
      if (!host || !signature || submissionBlock(card)) return;
      const key = submissionKey(card);
      if (host.submissions.has(key) || !host.snapshot.cards.some((current) =>
        current.key === card.key && current.form?.signature === signature)) return;
      const entry: Submission = { key, state: "dispatching" };
      host.submissions.set(key, entry);
      publish(host);
      return entry;
    },
    finishSubmission(entry: Submission, state: SubmissionStatus) {
      const host = authoritativeHost();
      if (!host || host.submissions.get(entry.key) !== entry || entry.state !== "dispatching") return false;
      entry.state = state;
      publish(host);
      return state === "waiting";
    },
    isWaiting(entry: Submission) {
      return authoritativeHost()?.submissions.get(entry.key) === entry && entry.state === "waiting";
    },
    markUnconfirmed(entry: Submission) {
      const host = authoritativeHost();
      if (!host || host.submissions.get(entry.key) !== entry || entry.state !== "waiting") return;
      entry.state = "unconfirmed";
      publish(host);
    },
    interruptSubmissions() {
      const host = authoritativeHost();
      if (host && interrupt(host)) publish(host);
    },
    refresh() {
      const host = authoritativeHost();
      if (host) activate(host, registration);
    },
  };
}

const directories = new WeakMap<PluginPaseoApi, Map<string, ReturnType<typeof liveDirectory>>>();
const liveHosts = new Map<string, LiveHost>();

export function hostLiveDirectory(paseo: PluginPaseoApi, hostId: string) {
  let hosts = directories.get(paseo);
  if (!hosts) {
    hosts = new Map();
    directories.set(paseo, hosts);
  }
  let directory = hosts.get(hostId);
  if (!directory) {
    directory = liveDirectory(paseo.agents, hostId, liveHosts);
    hosts.set(hostId, directory);
  }
  return directory;
}
