import type { BoardItem } from "../shared/board";
import { boardRefreshMs } from "./scope";

export function earliestActivation(stamps: Iterable<string | undefined>) {
  let earliest: number | undefined;
  for (const stamp of stamps) {
    if (!stamp) continue;
    const at = Date.parse(stamp);
    if (Number.isFinite(at) && (earliest === undefined || at < earliest)) earliest = at;
  }
  return earliest;
}

export function itemActivationTimes(items: readonly BoardItem[], now = Date.now()) {
  return items.flatMap((item) => item.status === "done" ? []
    : [
      ...[item.owner_wait, ...item.questions].flatMap((row) =>
        row?.derived?.scheduled ? [row.derived.activation_at] : []),
      ...item.questions.flatMap(({ agent_check }) => agent_check?.state === "checking" ? [agent_check.deadline] : []),
      ...(item.waiting_on_others ?? []).map(({ next_check_in_at }) => next_check_in_at)
        .filter((at) => Date.parse(at) > now),
    ]);
}

type RefreshQuery = {
  state: {
    dataUpdatedAt: number;
    dataUpdateCount: number;
    errorUpdatedAt: number;
    fetchStatus: "idle" | "fetching" | "paused";
  };
};

const boundaryRetries = new WeakMap<RefreshQuery, { activation: number; dataUpdateCount: number }>();
const boundaryRetryMs = 250;

export function boardRefreshDelay(query: RefreshQuery, activation: number | undefined, now: number, interval = boardRefreshMs) {
  const { dataUpdatedAt, dataUpdateCount, errorUpdatedAt } = query.state;
  const lastRequest = Math.max(dataUpdatedAt, errorUpdatedAt);
  const poll = lastRequest ? Math.max(1000, lastRequest + interval - now) : interval;
  if (activation === undefined || query.state.fetchStatus !== "idle") return poll;
  if (activation > lastRequest) return Math.min(poll, Math.max(1, activation - now));
  if (errorUpdatedAt >= dataUpdatedAt) return poll;

  // A pre-activation projection can arrive after the deadline. Share one retry
  // across observers and return to polling if the next response still advertises it.
  let retry = boundaryRetries.get(query);
  if (retry?.activation !== activation) {
    retry = { activation, dataUpdateCount };
    boundaryRetries.set(query, retry);
  }
  return retry.dataUpdateCount === dataUpdateCount
    ? Math.min(poll, Math.max(1, dataUpdatedAt + boundaryRetryMs - now)) : poll;
}
