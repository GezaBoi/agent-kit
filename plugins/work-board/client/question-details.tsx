import { useState } from "react";
import { View } from "react-native";
import type { BoardItem } from "../shared/board";
import type { FileTarget } from "../shared/file-preview";
import { BoardLinks } from "./board-links";
import { QueueDisclosure } from "./queue-layout";
import { Copy, styles } from "./ui";

type Question = BoardItem["questions"][number];
type OutsideAnswer = NonNullable<BoardItem["outside_answers"]>[number];

export function QuestionBlocks({ text, target }: { text?: string; target: FileTarget }) {
  return text ? <Copy tone="muted">Blocks · <BoardLinks text={text} target={target} /></Copy> : null;
}

export function OutsideAnswers({ answers, target }: { answers?: OutsideAnswer[]; target: FileTarget }) {
  return answers?.map(({ person, text, by, at }, index) => <View key={index} style={styles.stack}>
    <Copy tone="muted">Reply from {person} · Recorded by {by} · {new Date(at).toLocaleDateString()}</Copy>
    <Copy><BoardLinks text={text} target={target} /></Copy>
  </View>);
}

export function QuestionDetails({ question, target }: { question: Question; target: FileTarget }) {
  const [expanded, setExpanded] = useState(false);
  const fields = [
    ["Question", question.id],
    ["Global ID", question.global_id],
    ["Asked by", question.asker_identity?.name || question.asker_identity?.id || question.asked_by],
    ["Recipient", question.recipient_identity?.name || question.recipient_identity?.id],
    ["Origin host", question.origin_host],
  ];
  return <QueueDisclosure label="Question details" expanded={expanded} press={() => setExpanded(!expanded)}>
    <View style={styles.stack}>
      {fields.map(([label, value]) => value && <Copy key={label} tone="muted">{label} · {value}</Copy>)}
      {question.notes?.map(({ by, at, text }, index) => <Copy key={index} tone="muted">
        {by} · {new Date(at).toLocaleDateString()} · <BoardLinks text={text} target={target} />
      </Copy>)}
      <OutsideAnswers answers={question.outside_answers} target={target} />
    </View>
  </QueueDisclosure>;
}
