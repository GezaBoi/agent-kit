import { useState } from "react";
import { View } from "react-native";
import type { BoardItem } from "../shared/board";
import type { FileTarget } from "../shared/file-preview";
import { Disclosure } from "./board-summary";
import { questionCopy } from "../shared/question-copy";
import { boardLinkLabels, parseBoardLinks } from "../shared/board-links";
import { BoardLinks } from "./board-links";
import { QueueDisclosure } from "./queue-layout";
import { Copy, styles } from "./ui";

type Question = BoardItem["questions"][number];
type OutsideAnswer = NonNullable<BoardItem["outside_answers"]>[number];

export function QuestionSummary({ question, target, heading = "item", itemTitle, hideSummary }: {
  question: Question; target: FileTarget; heading?: "item" | "section"; itemTitle?: string; hideSummary?: boolean;
}) {
  const { headline, parts, details } = questionCopy(question, itemTitle ? `Review the request for ${boardLinkLabels(itemTitle)}` : undefined);
  const linkedSummary = hideSummary ? [headline, ...parts].filter((text) =>
    parseBoardLinks(text).some(({ path, href }) => path || href)) : [];
  return <>
    {!hideSummary && <Copy heading={heading}><BoardLinks text={headline} target={target} /></Copy>}
    {!hideSummary && <RequestPoints parts={parts} target={target} />}
    {(details || linkedSummary.length > 0) && <Disclosure label="Question background">
      {linkedSummary.map((text, index) => <Copy key={index}><BoardLinks text={text} target={target} /></Copy>)}
      {details && <Copy><BoardLinks text={details} target={target} /></Copy>}
    </Disclosure>}
  </>;
}

export function RequestPoints({ parts, target }: { parts: string[]; target: FileTarget }) {
  if (!parts.length) return null;
  return <View role="list" style={styles.stack}>
    {parts.map((part, index) => <View key={index} role="listitem" style={{ flexDirection: "row", gap: 6 }}>
        <Copy>•</Copy>
      <View style={{ flex: 1, minWidth: 0 }}><Copy><BoardLinks text={part} target={target} /></Copy></View>
    </View>)}
  </View>;
}

export function QuestionBlocks({ text, target }: { text?: string; target: FileTarget }) {
  return text ? <Copy tone="muted">Blocks · <BoardLinks text={text} target={target} /></Copy> : null;
}

export function OutsideAnswers({ answers, target }: { answers?: OutsideAnswer[]; target: FileTarget }) {
  return answers?.map(({ person, text, by, at }, index) => <View key={index} style={styles.stack}>
    <Copy tone="muted">Reply from {person} · Recorded by {by} · {new Date(at).toLocaleDateString()}</Copy>
    <Copy><BoardLinks text={text} target={target} /></Copy>
  </View>);
}

function identityLabel(identity: Question["asker_identity"]): string | undefined {
  if (!identity) return undefined;
  if ("name" in identity && identity.name) return identity.name;
  if ("id" in identity && identity.id) return identity.id;
  if (identity.kind === "role") return identity.role;
  if (identity.kind === "legacy") return identity.raw;
  return undefined;
}

export function QuestionDetails({ question, target }: { question: Question; target: FileTarget }) {
  const [expanded, setExpanded] = useState(false);
  const fields = [
    ["Question", question.id],
    ["Global ID", question.global_id],
    ["Asked by", identityLabel(question.asker_identity) || question.asked_by],
    ["Recipient", identityLabel(question.recipient_identity)],
    ["Origin host", question.origin_host],
  ];
  return <QueueDisclosure label="Question details" expanded={expanded} press={() => setExpanded(!expanded)}>
    <View style={styles.stack}>
      {fields.map(([label, value]) => value && <Copy key={label} tone="muted">{label} · {value}</Copy>)}
      {question.notes?.map(({ by, at, text }, index) => <Copy key={index} tone="muted">
        {by} · {new Date(at).toLocaleDateString()} · <BoardLinks text={text} target={target} />
      </Copy>)}
      <OutsideAnswers answers={question.outside_answers} target={target} />
      {question.feedback_notes?.map(note => <View key={note.source.message_ref} style={styles.stack}>
        <Copy tone="muted">Mock-up feedback · {new Date(note.recorded_at).toLocaleDateString()}</Copy>
        <Copy>{note.text}</Copy>
        {note.pins?.map((pin, index) => <Copy key={index} tone="muted">
          Pin {index + 1} · {Math.round(pin.x * 100)}% across, {Math.round(pin.y * 100)}% down
          {pin.kind === "html" ? ` · ${pin.screen} · ${pin.viewport_width}×${pin.viewport_height}` : ""}
        </Copy>)}
      </View>)}
    </View>
  </QueueDisclosure>;
}
