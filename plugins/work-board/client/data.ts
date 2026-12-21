import type { RpcInput } from "@getpaseo/plugin";
import { useRpc } from "@getpaseo/plugin/client";
import { queryOptions, type QueryClient } from "@tanstack/react-query";
import type { output } from "zod";
import { boardGoalListRpc, boardListRpc, boardShowRpc, type BoardItem } from "../shared/board";
import { useBoardQuery } from "./query";
import { boardRefreshDelay, earliestActivation, itemActivationTimes } from "./refresh";
import { boardRefreshMs } from "./scope";

export { boardReadError, errorText } from "./query-recovery";

export type BoardList = output<typeof boardListRpc.output>;
export type Repository = BoardList["repositories"][number];
export type QueueWorkspace = NonNullable<BoardList["workspaces"]>[number];
export type Target = RpcInput<typeof boardShowRpc>;

export const boardKey = (hostId: string) => ["work-board", hostId] as const;
// The SDK isolates the query cache per host installation, including sidebar views.
export const goalKey = ["work-board-goals"] as const;

type BoardShow = output<typeof boardShowRpc.output>;
type NextProjection = Pick<BoardItem, "updated_at" | "next" | "next_updated_at">;

function nextEvidenceRevision({ updated_at, next, next_updated_at }: NextProjection) {
  // A checkpoint can update the projected Next without writing the board item.
  return [updated_at, next, next_updated_at ?? null] as const;
}

export function nextEvidenceOptions(hostId: string, show: (input: Target) => Promise<BoardShow>, target: Target, item: NextProjection) {
  return queryOptions({
    queryKey: [...boardKey(hostId), "next-finding", target, ...nextEvidenceRevision(item)],
    queryFn: () => show({ ...target, nextFinding: true }),
    refetchInterval: boardRefreshMs,
  });
}

export function currentNextFinding(item: NextProjection, result?: BoardShow) {
  if (!result) return undefined;
  const revision = nextEvidenceRevision(item);
  return nextEvidenceRevision(result.item).every((part, index) => part === revision[index])
    ? result.next_finding : undefined;
}

export function refreshBoardLists(cache: QueryClient, hostId: string) {
  void cache.invalidateQueries({ queryKey: [...boardKey(hostId), "list"] });
  void cache.invalidateQueries({ queryKey: goalKey });
}

export function useGoalList(input: RpcInput<typeof boardGoalListRpc>, hostId?: string, enabled = true) {
  const list = useRpc(boardGoalListRpc);
  return useBoardQuery(hostId, {
    queryKey: [...goalKey, "list", input],
    queryFn: () => list(input),
    enabled,
    refetchInterval: (query) => boardRefreshDelay(query, earliestActivation(query.state.data?.repositories.flatMap(
      (repo) => repo.goals.flatMap((goal) => goal.status === "done" ? [] : itemActivationTimes(goal.deliverables)),
    ) ?? []), Date.now()),
  });
}

type BoardListInput = RpcInput<typeof boardListRpc>;
type BoardListOptions = { queue?: true; enabled?: boolean; refreshMs?: number };

export function boardListOptions(
  hostId: string, list: (input: BoardListInput) => Promise<BoardList>, scope: BoardListInput["scope"], deliverable?: string,
  { queue, enabled, refreshMs }: BoardListOptions = {},
) {
  return queryOptions({
    queryKey: [...boardKey(hostId), "list", scope, deliverable, queue ? "queue" : "full"],
    queryFn: () => list({ scope, deliverable, queue }),
    enabled,
    staleTime: scope.kind === "global" ? boardRefreshMs : 0,
    refetchInterval: (query) => boardRefreshDelay(query, earliestActivation(query.state.data?.repositories.flatMap(
      (repo) => itemActivationTimes(repo.items),
    ) ?? []), Date.now(), refreshMs),
  });
}

export function useBoardList(hostId: string, scope: BoardListInput["scope"], deliverable?: string, options?: BoardListOptions) {
  return useBoardQuery(hostId, boardListOptions(hostId, useRpc(boardListRpc), scope, deliverable, options));
}

export function updateBoardItem(cache: QueryClient, hostId: string, item: BoardItem) {
  cache.setQueriesData<output<typeof boardListRpc.output>>({ queryKey: [...boardKey(hostId), "list"] }, (data) => (
    data && {
      ...data,
      repositories: data.repositories.map((repo) => repo.repository_key === item.repository_key ? {
        ...repo,
        items: repo.items.map((row) => row.deliverable === item.deliverable && item.updated_at >= row.updated_at ? item : row),
      } : repo),
    }
  ));
}
