import { useHosts } from "@getpaseo/plugin/client";
import { useQuery, useQueryClient, type QueryKey, type UseQueryOptions } from "@tanstack/react-query";
import { useEffect } from "react";
import { boardReadRetry, refreshAfterHostReconnect } from "./query-recovery";

export function useBoardQuery<TQueryFnData, TError = Error, TData = TQueryFnData, TQueryKey extends QueryKey = QueryKey>(
  hostId: string | undefined,
  options: UseQueryOptions<TQueryFnData, TError, TData, TQueryKey>,
) {
  const cache = useQueryClient();
  const hosts = useHosts();
  useEffect(() => {
    if (hostId) {
      void refreshAfterHostReconnect(cache, hostId, hosts.find((host) => host.serverId === hostId)?.status === "online");
    } else {
      // The sidebar props omit the installation host ID. Only a transport
      // failure makes its queries eligible for recovery on these transitions.
      for (const host of hosts) {
        void refreshAfterHostReconnect(cache, host.serverId, host.status === "online");
      }
    }
  }, [cache, hostId, hosts]);
  return useQuery({
    ...options,
    ...boardReadRetry,
    meta: { ...options.meta, workBoardHostId: hostId ?? null },
  });
}
