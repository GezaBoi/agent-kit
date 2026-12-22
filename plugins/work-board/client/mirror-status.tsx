import { useRpc } from "@getpaseo/plugin/client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { View } from "react-native";
import { mirrorApproveRpc, mirrorStatusRpc } from "../shared/mirror";
import { boardKey, errorText } from "./data";
import { Disclosure } from "./board-summary";
import { useBoardQuery } from "./query";
import { Button, Copy, styles } from "./ui";

const reasons: Record<string, string> = {
  offline: "The server is unavailable. Work Board will retry.",
  conflict: "The server revision changed. Review the mirror before publishing again.",
  credential: "The server refused this machine’s credential.",
  refused: "The server refused the update.",
  disclosure: "New outside-person entries need your approval.",
};

function lagSince(timestamp: Date) {
  const minutes = Math.max(0, Math.floor((Date.now() - timestamp.getTime()) / 60_000));
  if (minutes < 1) return "less than 1 min";
  if (minutes < 60) return `${minutes} min`;
  if (minutes < 1440) return `${Math.floor(minutes / 60)} hr`;
  const days = Math.floor(minutes / 1440);
  return `${days} ${days === 1 ? "day" : "days"}`;
}

export function MirrorStatus({ hostId, repositoryKey }: { hostId: string; repositoryKey: string }) {
  const [deferred, setDeferred] = useState<string | null>(null);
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
  if (!mirror?.linked || (!mirror.pending_since && !mirror.erasure_pending)) return null;
  const disclosure = mirror.disclosure;
  const entries = mirror.disclosure_entries ?? [];
  const destination = new URL(mirror.origin).host;
  const timestamp = mirror.pending_since ? new Date(mirror.pending_since) : null;
  return <View style={[styles.section, { marginBottom: 16 }]}>
    {mirror.erasure_pending && <Copy tone="warning">Server erasure recorded. Local history cleanup is pending.</Copy>}
    {timestamp && <>
      <Copy tone="warning">Server copy {lagSince(timestamp)} behind</Copy>
      <Copy tone="muted">Changes pending since {timestamp.toLocaleString()} · {destination}</Copy>
    </>}
    {mirror.reason && <Copy>{mirror.reason === "disclosure" && mirror.disclosure_includes_mockups
      ? "The first mock-up upload needs your approval. Files can contain private information."
      : reasons[mirror.reason] ?? reasons.refused}</Copy>}
    {mirror.disclosure_interactive && <Copy>
      Interactive mock-ups can navigate away and expose mock-up data, the viewer’s IP address and viewing time.
    </Copy>}
    {disclosure && entries.length > 0 && (deferred === disclosure
      ? <View style={styles.row}>
        <Copy>Publishing remains paused.</Copy>
        <Button label="Review new entries" press={() => setDeferred(null)} />
      </View>
      : <>
        <Disclosure key={disclosure} label={`Show ${entries.length} new ${entries.length === 1 ? "entry" : "entries"}`}
          expandedLabel={`Hide ${entries.length} new ${entries.length === 1 ? "entry" : "entries"}`}
          initiallyExpanded={entries.length <= 3}>
          <View role="list" style={styles.stack}>
            {entries.map((entry, index) => <View role="listitem" key={index}><Copy>{entry}</Copy></View>)}
          </View>
        </Disclosure>
        <Copy>Sending includes the complete board.</Copy>
        <View style={styles.row}>
          <Button label={`Send to ${destination}`} primary disabled={approve.isPending}
            press={() => approve.mutate(disclosure)} />
          <Button label="Not now" quiet disabled={approve.isPending} press={() => setDeferred(disclosure)} />
        </View>
      </>)}
    {approve.error && <Copy tone="warning">{errorText(approve.error)}</Copy>}
  </View>;
}
