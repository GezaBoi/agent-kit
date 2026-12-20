import {
  openExternalUrl, useAgent, useHosts, useWorkspace, type PluginChatFooterItemProps,
} from "@getpaseo/plugin/client";
import { useEffect, useMemo, useState } from "react";
import { View } from "react-native";
import type { BoardItem } from "../shared/board";
import { choiceNeedsNote, questionCopy } from "../shared/question-copy";
import { BoardActions, confirmation, DeliveryStatus, useDelivery, usePreview } from "./actions";
import { BoardLinks, Choice, itemFileTarget } from "./board-links";
import { chatQuestions } from "./chat-question-data";
import { errorText, useBoardList, type Target } from "./data";
import { linkedDesignReview } from "./design-review";
import { QuestionDiscussion } from "./question-discussion";
import { RequestPoints } from "./question-details";
import { BoardAppearance, Button, Card, Copy, Input, styles } from "./ui";
import { ownerRequests } from "./view-data";

export function ChatQuestions(props: PluginChatFooterItemProps) {
  const { agentId, host } = props;
  const workspaceId = useAgent(agentId, (agent) =>
    agent.background || agent.hostId !== host.id ? null : agent.workspaceId);
  return workspaceId
    ? <WorkspaceChatQuestions key={JSON.stringify([host.id, workspaceId, agentId])} {...props} workspaceId={workspaceId} />
    : null;
}

function WorkspaceChatQuestions({ host, agentId, workspaceId, theme, layout, openScreen }:
  PluginChatFooterItemProps & { workspaceId: string }) {
  const isProject = useWorkspace(workspaceId, (workspace) =>
    workspace.projectKind === "git" && Boolean(workspace.projectId) && !workspace.archivingAt);
  const online = useHosts().some((entry) => entry.serverId === host.id && entry.status === "online");
  const scope = { kind: "workspace", workspaceId } as const;
  const { data, isError } = useBoardList(host.id, scope, undefined, { enabled: !!isProject && online, refreshMs: 5_000 });
  const items = data?.repositories[0]?.items;
  const [shown, setShown] = useState<ReadonlySet<string>>(() => new Set());
  const cards = useMemo(() => chatQuestions(items ?? [], agentId, shown), [items, agentId, shown]);
  useEffect(() => {
    const current = cards.map(({ key }) => key);
    if (current.length === shown.size && current.every((key) => shown.has(key))) return;
    setShown(new Set(current));
  }, [cards, shown]);

  if (!isProject || !cards.length) return null;
  const navigation = {
    openAgent: ({ agentId, serverId = host.id }: { agentId: string; serverId?: string }) =>
      openExternalUrl(`paseo://h/${encodeURIComponent(serverId)}/agent/${encodeURIComponent(agentId)}`),
  };
  return <BoardAppearance.Provider value={{ theme, layout, openScreen }}>
    <BoardActions.Provider value={{ host }}>
      <View style={[styles.section, { paddingHorizontal: layout.compact ? 14 : 22, paddingVertical: 8 }]}>
        {cards.map(({ item, question, key }) => <ChatQuestionCard key={key} item={item} question={question}
          target={{ scope, repositoryKey: item.repository_key, deliverable: item.deliverable }}
          readOnly={!online || isError} host={host} navigation={navigation} />)}
      </View>
    </BoardActions.Provider>
  </BoardAppearance.Provider>;
}

type Question = BoardItem["questions"][number];

function ChatQuestionCard({ host, navigation, item, question, target, readOnly }: {
  host: PluginChatFooterItemProps["host"];
  navigation: { openAgent: (ref: { agentId: string; serverId?: string }) => Promise<void> };
  item: BoardItem;
  question: Question;
  target: Target;
  readOnly: boolean;
}) {
  const [selected, setSelected] = useState<number | "other" | null>(null);
  const [draft, setDraft] = useState("");
  const [note, setNote] = useState("");
  const input = !readOnly && !question.answer
    ? { ...target, revision: item.updated_at, kind: "answer" as const, questionId: question.id }
    : null;
  const preview = usePreview(input);
  const delivery = useDelivery(preview);
  const recipients = confirmation(preview);
  const busy = delivery.isPending;
  const disabled = !input || !recipients || busy;
  const choiceIndex = typeof selected === "number" ? selected : null;
  const other = selected === "other" && question.free_text_allowed;
  const freeText = !question.choices.length && question.free_text_allowed;
  const text = choiceIndex !== null ? question.choices[choiceIndex] : other || freeText ? draft.trim() : "";
  const explanation = choiceIndex !== null ? note.trim() : "";
  const needsNote = choiceIndex !== null && choiceNeedsNote(question, choiceIndex, item.owner_wait);
  const canSend = !disabled && Boolean(text) && !text.includes("\0") && !explanation.includes("\0")
    && (!needsNote || Boolean(explanation));
  const { headline, parts, details } = questionCopy(question);
  const files = itemFileTarget(item, target.scope);
  const review = linkedDesignReview(question.id, item.owner_wait);

  function send() {
    if (!input || !recipients || !canSend || !text) return;
    void delivery.submit({ ...input, confirmedRecipients: recipients, text,
      ...(other ? { other: true } : {}), ...(explanation ? { note: explanation } : {}) });
  }

  return <Card muted={Boolean(question.answer)}>
    <View style={styles.split}>
      <Copy tone="muted"><BoardLinks text={item.title} target={files} /></Copy>
      <Copy tone={question.answer ? "success" : "muted"}>{question.answer ? "Answered" : "Waiting on you"}</Copy>
    </View>
    <Copy heading="section"><BoardLinks text={headline} target={files} /></Copy>
    {question.answer ? <View accessibilityLiveRegion="polite" style={styles.stack}>
      <Copy><BoardLinks text={question.answer.text} target={files} /></Copy>
      {question.answer.note && <Copy tone="muted"><BoardLinks text={question.answer.note} target={files} /></Copy>}
      <DeliveryStatus item={item} questionId={question.id} />
    </View> : <>
      <RequestPoints parts={parts} target={files} />
      {details && <Copy><BoardLinks text={details} target={files} /></Copy>}
      {review && <Copy><BoardLinks text={`[Review design](${review.url})`} /></Copy>}
      {item.owner_wait?.question_id === question.id && item.owner_wait.design_preview_status &&
        <Copy tone="warning">{item.owner_wait.design_preview_status}</Copy>}
      {question.choices.length > 0 && <View accessibilityRole="radiogroup" accessibilityLabel="Your answer" style={styles.stack}>
        {question.choices.map((choice, index) => <Choice key={index} text={choice} target={files}
          selected={selected === index} disabled={disabled} radio androidTouchTarget press={() => setSelected(index)}
          recommended={question.choice_details?.[index]?.recommended} consequence={question.choice_details?.[index]?.consequence} />)}
        {question.free_text_allowed && <Button label="Other" selected={other} disabled={disabled} radio androidTouchTarget press={() => setSelected("other")} />}
      </View>}
      {(other || freeText) && <Input label="Your answer" value={draft} change={setDraft} disabled={disabled} submit={send} androidTouchTarget />}
      {question.choices.length > 0 && !other && <>
        <Copy>{needsNote ? "Add a note (required)" : "Add a note (optional)"}</Copy>
        <Input label="Answer note" placeholder="Rationale or next steps" value={note} change={setNote} disabled={disabled} />
      </>}
      <View style={styles.row}>
        <Button label={busy ? "Sending…" : "Send answer"} primary androidTouchTarget disabled={!canSend} press={send} />
        {ownerRequests(item).some(({ question: asked }) => asked?.id === question.id) &&
          <QuestionDiscussion target={target} item={item} question={question} disabled={readOnly || busy}
            host={host} navigation={navigation} />}
      </View>
      <View accessibilityLiveRegion="polite">
        {readOnly && <Copy tone="muted">Reconnect to Work Board to answer.</Copy>}
        {!readOnly && preview.isError && <Copy tone="warning">{errorText(preview.error)}</Copy>}
        {delivery.isError && <Copy tone="warning">{errorText(delivery.error)} Check the refreshed board before answering again.</Copy>}
      </View>
    </>}
  </Card>;
}
