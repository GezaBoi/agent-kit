import { useRpc } from "@getpaseo/plugin/client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { View } from "react-native";
import { mirrorApproveRpc, mirrorStatusRpc } from "../shared/mirror";
import { boardKey, errorText } from "./data";
import { useBoardQuery } from "./query";
import { Button, Copy, styles } from "./ui";

const reasons: Record<string, string> = {
  offline: "The server is unavailable. Work Board will retry.",
  conflict: "The server revision changed. Review the mirror before publishing again.",
  credential: "The server refused this machine’s credential.",
  refused: "The server refused the update.",
  disclosure: "New outside-person entries were detected. Confirm before the complete board is sent.",
};

export function MirrorStatus({ hostId, repositoryKey }: { hostId: string; repositoryKey: string }) {
  const status = useRpc(mirrorStatusRpc);
  const allow = useRpc(mirrorApproveRpc);
  const cache = useQueryClient();
  const key = [...boardKey(hostId), "mirror", repositoryKey];
  const query = useBoardQuery(hostId, {
    queryKey: key,
    queryFn: () => status({ repositoryKey }),
    refetchInterval: 8_000,
  });
  const approve = useMutation({
    mutationFn: (disclosure: string) => allow({ repositoryKey, disclosure }),
    onSuccess: value => cache.setQueryData(key, value),
    onError: () => { void query.refetch(); },
  });
  const mirror = query.data;
  if (!mirror?.linked || !mirror.pending_since) return null;
  const disclosure = mirror.disclosure;
  const timestamp = new Date(mirror.pending_since);
  return <View style={styles.section}>
    <Copy tone="warning">Server copy out of date since {timestamp.toLocaleString()}</Copy>
    {mirror.reason && <Copy>{reasons[mirror.reason] ?? reasons.refused}</Copy>}
    {disclosure && <Button label="Confirm and push board" disabled={approve.isPending}
      press={() => approve.mutate(disclosure)} />}
    {approve.error && <Copy tone="warning">{errorText(approve.error)}</Copy>}
  </View>;
}
