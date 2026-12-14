import type { RpcInput } from "@getpaseo/plugin";
import { useRpc } from "@getpaseo/plugin/client";
import type { QueryClient } from "@tanstack/react-query";
import type { output } from "zod";
import { boardAttentionRpc, boardGoalListRpc, boardListRpc, boardShowRpc, type BoardItem } from "../shared/board";
import { useBoardQuery } from "./query";
import { boardRefreshDelay, earliestActivation, itemActivationTimes } from "./refresh";
import { boardRefreshMs } from "./scope";

export type Repository = output<typeof boardListRpc.output>["repositories"][number];
export type Target = RpcInput<typeof boardShowRpc>;

export const boardKey = (hostId: string) => ["work-board", hostId] as const;
export const attentionKey = (hostId: string) => [...boardKey(hostId), "attention"] as const;
// The SDK isolates the query cache per host installation, including sidebar views.
export const goalKey = ["work-board-goals"] as const;

export function refreshBoardLists(cache: QueryClient, hostId: string) {
  void cache.invalidateQueries({ queryKey: [...boardKey(hostId), "list"] });
  void cache.invalidateQueries({ queryKey: attentionKey(hostId) });
  void cache.invalidateQueries({ queryKey: goalKey });
}

export function useGoalList(input: RpcInput<typeof boardGoalListRpc>, hostId?: string) {
  const list = useRpc(boardGoalListRpc);
  return useBoardQuery(hostId, {
    queryKey: [...goalKey, "list", input],
    queryFn: () => list(input),
    refetchInterval: (query) => boardRefreshDelay(query, earliestActivation(query.state.data?.repositories.flatMap(
      (repo) => repo.goals.flatMap((goal) => goal.status === "done" ? [] : itemActivationTimes(goal.deliverables)),
    ) ?? []), Date.now()),
  });
}

export function useBoardList(hostId: string, scope: RpcInput<typeof boardListRpc>["scope"], deliverable?: string) {
  const list = useRpc(boardListRpc);
  return useBoardQuery(hostId, {
    queryKey: [...boardKey(hostId), "list", scope, deliverable],
    queryFn: () => list({ scope, deliverable }),
    refetchInterval: (query) => boardRefreshDelay(query, earliestActivation(query.state.data?.repositories.flatMap(
      (repo) => itemActivationTimes(repo.items),
    ) ?? []), Date.now()),
  });
}

export function useBoardAttention(hostId: string) {
  const attention = useRpc(boardAttentionRpc);
  return useBoardQuery(hostId, {
    queryKey: attentionKey(hostId),
    queryFn: () => attention({}),
    // Keep sidebar rows on one poll schedule, even when they mount at different times.
    staleTime: boardRefreshMs,
    refetchInterval: (query) => boardRefreshDelay(query, earliestActivation([query.state.data?.next_activation]), Date.now()),
  });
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
