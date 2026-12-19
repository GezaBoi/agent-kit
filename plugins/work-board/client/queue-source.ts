import { useHosts, usePaseo } from "@getpaseo/plugin/client";
import { useSyncExternalStore } from "react";
import { useBoardList } from "./data";
import { hostLiveDirectory } from "./live-question-directory";
import { offlineLive, queueSourceModel } from "./queue-data";

export const globalQueueScope = { kind: "global" } as const;
const offlineSnapshot = () => offlineLive;
const subscribeOffline = () => () => {};

export function useQueueSource(hostId: string) {
  const online = useHosts().find(({ serverId }) => serverId === hostId)?.status === "online";
  const paseo = usePaseo();
  const directory = hostLiveDirectory(paseo, hostId);
  const snapshot = online ? directory.snapshot : offlineSnapshot;
  const live = useSyncExternalStore(online ? directory.subscribe : subscribeOffline, snapshot, snapshot);
  const board = useBoardList(hostId, globalQueueScope, undefined, { queue: true, enabled: online });
  return { board, directory, live, online, ...queueSourceModel(board.data, live, online, board.dataUpdatedAt || Date.now()) };
}
