import { useState } from "react";
import { View } from "react-native";
import { BoardLinks, Choice } from "./board-links";
import { boardLinkLabels } from "../shared/board-links";
import { ownerRequestCopy } from "../shared/question-copy";
import type { LiveSubmissionBlock } from "./live-question-directory";
import { liveResponse, type LiveAnswer, type LiveCard } from "./live-questions";
import type { QueueProject } from "./queue-data";
import { QueueCardHeader, QueueDisclosure, type QueuePager } from "./queue-layout";
import { Button, Card, Copy, Input, styles, SubmitHint } from "./ui";

type Props = {
  card: LiveCard;
  project: QueueProject;
  pager: QueuePager;
  busy: boolean;
  compact: boolean;
  status?: "waiting" | "unconfirmed";
  submissionBlock?: LiveSubmissionBlock;
  answer: (draft: readonly LiveAnswer[]) => void;
  openChat?: () => void;
  skip: () => void;
};

export function LiveQuestionCard({ card, project, pager, busy, compact, status, submissionBlock, answer, openChat, skip }: Props) {
  const form = card.form;
  const target = { agentId: card.agentId, requestId: card.requestId };
  const [draft, setDraft] = useState<{ signature: string; answers: readonly LiveAnswer[] }>();
  const [expanded, setExpanded] = useState<number>();
  const answers = draft?.signature === form?.signature && draft
    ? draft.answers : form?.fields.map(() => ({ choices: [], text: "" })) ?? [];
  const disabled = busy || !!status || !!submissionBlock;
  const title = ownerRequestCopy(card.title, "Review the live request");
  const canSend = !disabled && liveResponse(card, answers) !== null;

  function send() {
    if (canSend) answer(answers);
  }

  function change(index: number, entry: LiveAnswer) {
    if (!form || disabled) return;
    setDraft({ signature: form.signature, answers: answers.map((value, i) => i === index ? entry : value) });
  }

  return <Card>
    <QueueCardHeader project={project} pager={pager}>
      <Copy tone="muted">{card.agent}{card.role && card.role !== card.agent && ` · ${card.role}`}</Copy>
    </QueueCardHeader>
    {!form && <Copy heading="section"><BoardLinks text={title.headline} target={target} /></Copy>}
    {form ? form.fields.map((field, index) => {
      const fieldAnswer = answers[index];
      const { headline, details } = ownerRequestCopy(field.question, "Review the live question");
      return <View style={styles.stack} key={index}>
        <Copy heading={index === 0 ? "section" : "item"}><BoardLinks text={headline} target={target} /></Copy>
        {details && <QueueDisclosure label="Question background" expanded={index === expanded}
          press={() => setExpanded(index === expanded ? undefined : index)}>
          <Copy><BoardLinks text={details} target={target} /></Copy>
        </QueueDisclosure>}
        {field.multiSelect && field.options.length > 0 && <Copy tone="muted">Select one or more options.</Copy>}
        {field.options.map(({ label, description }, optionIndex) => {
          const selected = fieldAnswer.choices.includes(optionIndex);
          return <View key={optionIndex} style={styles.stack}>
            <Choice text={label} target={target} radio={!field.multiSelect} selected={selected} disabled={disabled}
              press={() => {
                const choices = !field.multiSelect ? [optionIndex] : selected
                  ? fieldAnswer.choices.filter((choice) => choice !== optionIndex)
                  : [...fieldAnswer.choices, optionIndex];
                change(index, { choices, text: field.multiSelect ? fieldAnswer.text : "" });
              }} />
            {description && <Copy tone="muted"><BoardLinks text={description} target={target} /></Copy>}
          </View>;
        })}
        {field.freeText && <Input label={`Answer for ${boardLinkLabels(field.header)}`}
          placeholder={field.options.length ? "Write another answer" : "Your answer"} value={fieldAnswer.text}
          disabled={disabled} submit={canSend ? send : undefined} change={(text) => change(index, { text, choices: field.multiSelect ? fieldAnswer.choices : [] })} />}
        {field.multiSelect && fieldAnswer.text.includes(",") &&
          <Copy tone="warning">Enter one custom answer without commas, or open chat.</Copy>}
      </View>;
    }) : <Copy tone="muted">Open chat to review and respond.</Copy>}
    {!form && title.details && <QueueDisclosure label="Background" expanded={expanded === 0}
      press={() => setExpanded(expanded === 0 ? undefined : 0)}>
      <Copy><BoardLinks text={title.details} target={target} /></Copy>
    </QueueDisclosure>}
    {status && <View accessibilityLiveRegion="polite">
      <Copy tone={status === "unconfirmed" ? "warning" : "muted"}>
        {status === "waiting" ? "Waiting for Paseo to update this request." : "Response unconfirmed. Open chat to check the request."}
      </Copy>
    </View>}
    {!status && submissionBlock && <View accessibilityLiveRegion="polite">
      <Copy tone="warning">{submissionBlock === "capacity"
        ? "Queue has reached its limit for unconfirmed live responses. Open chat to respond."
        : "This connection can’t send live responses. Open chat to respond."}
      </Copy>
    </View>}
    <View style={styles.row}>
      {form && <Button label="Submit answers" primary disabled={!canSend} press={send} />}
      {form?.fields.some((field) => field.freeText) && <SubmitHint compact={compact} />}
      {openChat && <Button label="Open chat" quiet disabled={busy} press={openChat} />}
      <Button label="Skip" quiet disabled={busy} press={skip} />
    </View>
  </Card>;
}
