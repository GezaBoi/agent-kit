import type { RpcInput } from "@getpaseo/plugin";
import { useRpc } from "@getpaseo/plugin/client";
import { useQuery, type QueryClient } from "@tanstack/react-query";
import type { output } from "zod";
import { boardGoalListRpc, boardListRpc, boardShowRpc, type BoardItem } from "../shared/board";
import { boardRefreshMs } from "./scope";

export type Repository = output<typeof boardListRpc.output>["repositories"][number];
export type Target = RpcInput<typeof boardShowRpc>;

export const boardKey = (hostId: string) => ["work-board", hostId] as const;
// The SDK isolates the query cache per host installation, including sidebar views.
export const goalKey = ["work-board-goals"] as const;

export function useGoalList(input: RpcInput<typeof boardGoalListRpc>) {
  const list = useRpc(boardGoalListRpc);
  return useQuery({
    queryKey: [...goalKey, "list", input],
    queryFn: () => list(input),
    retry: false,
    refetchInterval: boardRefreshMs,
  });
}

export function useBoardList(hostId: string, scope: RpcInput<typeof boardListRpc>["scope"], deliverable?: string) {
  const list = useRpc(boardListRpc);
  return useQuery({
    queryKey: [...boardKey(hostId), "list", scope, deliverable],
    queryFn: () => list({ scope, deliverable }),
    retry: false,
    refetchInterval: boardRefreshMs,
  });
}

export function updateBoardItem(cache: QueryClient, hostId: string, item: BoardItem) {
  cache.setQueriesData<output<typeof boardListRpc.output>>({ queryKey: [...boardKey(hostId), "list"] }, (data) => (
    data && {
      repositories: data.repositories.map((repo) => repo.repository_key === item.repository_key ? {
        ...repo,
        items: repo.items.map((row) => row.deliverable === item.deliverable ? item : row),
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
