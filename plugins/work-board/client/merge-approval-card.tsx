import { useState } from "react";
import { View } from "react-native";
import { ownerRequestCopy } from "../shared/question-copy";
import { BoardLinks, itemFileTarget } from "./board-links";
import { deliverableAbout } from "./deliverable-data";
import type { MergeApprovalCard, QueueProject } from "./queue-data";
import { QueueCardHeader, QueueDisclosure, type QueuePager } from "./queue-layout";
import { age, Button, Card, Copy, styles } from "./ui";
import { activeSince } from "./view-data";

export function ApproveMergeCard({ card, project, pager, busy, approve, skip }: {
  card: MergeApprovalCard;
  project: QueueProject;
  pager: QueuePager;
  busy: boolean;
  approve: () => void;
  skip: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [showBackground, setShowBackground] = useState(false);
  const { repository, number, head, approver } = card.approval;
  const { headline, details } = ownerRequestCopy(card.wait.reason, "Approve merge");
  const about = deliverableAbout(card.item);
  const files = itemFileTarget(card.item);
  return <Card>
    <Copy heading="section"><BoardLinks text={headline} target={files} /></Copy>
    <Copy tone="muted">for <BoardLinks text={card.item.title} target={files} /></Copy>
    <QueueCardHeader project={project} pager={pager}>
      <Copy tone="muted">{card.item.role || "Board agent"} · {age(activeSince(card.wait.since, card.wait.derived?.activation_at))}</Copy>
    </QueueCardHeader>
    {about.map((point, index) => <Copy key={index}><BoardLinks text={point} target={files} /></Copy>)}
    {confirming && <Copy>Submit an approving review on GitHub as @{approver}?</Copy>}
    <View style={styles.row}>
      {confirming ? <>
        <Button label="Confirm approval" primary disabled={busy} press={() => { setConfirming(false); approve(); }} />
        <Button label="Cancel" disabled={busy} press={() => setConfirming(false)} />
      </> : <>
        <Button label="Review approval" primary disabled={busy} press={() => {
          setConfirming(true);
          setShowBackground(true);
        }} />
        <Button label="Skip" quiet disabled={busy} press={skip} />
      </>}
    </View>
    <QueueDisclosure label="Review details" expanded={showBackground} press={() => setShowBackground(!showBackground)}>
      {details && <Copy><BoardLinks text={details} target={files} /></Copy>}
      <Copy>{repository} #{number}</Copy>
      <Copy>Commit {head}</Copy>
    </QueueDisclosure>
  </Card>;
}
