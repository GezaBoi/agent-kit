import { useState } from "react";
import { View } from "react-native";
import type { MergeApprovalCard } from "./queue-data";
import { Button, Card, Copy, styles } from "./ui";

export function ApproveMergeCard({ card, busy, approve, skip }: {
  card: MergeApprovalCard;
  busy: boolean;
  approve: () => void;
  skip: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const { repository, number, head, approver } = card.approval;

  return <Card>
    <Copy tone="muted">{card.repo.project} · {card.item.title}</Copy>
    <Copy heading="section">Approve merge</Copy>
    <Copy>{card.wait.reason}</Copy>
    <Copy>{repository} #{number}</Copy>
    <Copy>Head commit {head}</Copy>
    {confirming && <Copy>Submit a GitHub approving review as @{approver} for this exact commit?</Copy>}
    <View style={styles.row}>
      {confirming ? <>
        <Button label="Confirm approval" primary disabled={busy} press={() => { setConfirming(false); approve(); }} />
        <Button label="Cancel" disabled={busy} press={() => setConfirming(false)} />
      </> : <>
        <Button label="Review approval" primary disabled={busy} press={() => setConfirming(true)} />
        <Button label="Skip" disabled={busy} press={skip} />
      </>}
    </View>
  </Card>;
}
