import type { RpcInput } from "@getpaseo/plugin";
import { useRpc } from "@getpaseo/plugin/client";
import { queryOptions, type QueryClient } from "@tanstack/react-query";
import type { output } from "zod";
import { boardGoalListRpc, boardListRpc, boardShowRpc, type BoardItem } from "../shared/board";
import { useBoardQuery } from "./query";
import { boardRefreshDelay, earliestActivation, itemActivationTimes } from "./refresh";
import { boardRefreshMs } from "./scope";

export type BoardList = output<typeof boardListRpc.output>;
export type Repository = BoardList["repositories"][number];
export type QueueWorkspace = NonNullable<BoardList["workspaces"]>[number];
export type Target = RpcInput<typeof boardShowRpc>;

export const boardKey = (hostId: string) => ["work-board", hostId] as const;
// The SDK isolates the query cache per host installation, including sidebar views.
export const goalKey = ["work-board-goals"] as const;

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
type BoardListOptions = { queue?: true; enabled?: boolean };

export function boardListOptions(
  hostId: string, list: (input: BoardListInput) => Promise<BoardList>, scope: BoardListInput["scope"], deliverable?: string,
  { queue, enabled }: BoardListOptions = {},
) {
  return queryOptions({
    queryKey: [...boardKey(hostId), "list", scope, deliverable, queue ? "queue" : "full"],
    queryFn: () => list({ scope, deliverable, queue }),
    enabled,
    staleTime: scope.kind === "global" ? boardRefreshMs : 0,
    refetchInterval: (query) => boardRefreshDelay(query, earliestActivation(query.state.data?.repositories.flatMap(
      (repo) => itemActivationTimes(repo.items),
    ) ?? []), Date.now()),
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

export function recipientName(recipient: { agentId: string; title: string }) {
  return recipient.title === recipient.agentId ? recipient.agentId
    : `${recipient.title} · ${recipient.agentId.slice(0, 8)}`;
}

export function errorText(error: unknown) {
  return error instanceof Error ? error.message : "The board request failed.";
}
