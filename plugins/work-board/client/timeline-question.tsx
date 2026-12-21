import { AnswerForm } from "./answer-form";
import { answerVersion } from "./answer-draft";
import {
  openExternalUrl, useAgent, useHosts, useWorkspace, type PluginTimelineItemProps, type PluginScreenProps,
} from "@getpaseo/plugin/client";
import type { z } from "zod";
import { View } from "react-native";
import type { BoardItem } from "../shared/board";
import { questionCopy } from "../shared/question-copy";
import { BoardActions, confirmation, DeliveryStatus, useDelivery, usePreview } from "./actions";
import { BoardLinks, itemFileTarget } from "./board-links";
import { ownerQuestions, questionTimelineRef } from "../shared/question-timeline";
import { errorText, useBoardList, type Target } from "./data";
import { linkedDesignReview } from "./design-review";
import { QuestionDiscussion } from "./question-discussion";
import { RequestPoints } from "./question-details";
import { BoardAppearance, Card, Copy, styles } from "./ui";
import { ownerRequests } from "./view-data";

type TimelineProps = PluginTimelineItemProps<z.infer<typeof questionTimelineRef>> & Pick<PluginScreenProps, "openScreen">;

export function TimelineQuestion(props: TimelineProps) {
  const { agentId, host } = props;
  const workspaceId = useAgent(agentId, (agent) =>
    agent.background || agent.hostId !== host.id ? null : agent.workspaceId);
  return workspaceId ? <WorkspaceTimelineQuestion {...props} workspaceId={workspaceId} /> : null;
}

function WorkspaceTimelineQuestion({ host, agentId, workspaceId, theme, layout, openScreen, item: { data: ref } }:
  TimelineProps & { workspaceId: string }) {
  const isProject = useWorkspace(workspaceId, (workspace) =>
    workspace.projectKind === "git" && Boolean(workspace.projectId) && !workspace.archivingAt);
  const online = useHosts().some((entry) => entry.serverId === host.id && entry.status === "online");
  const scope = { kind: "workspace", workspaceId } as const;
  const { data, isError } = useBoardList(host.id, scope, ref.deliverable, { enabled: !!isProject && online, refreshMs: 5_000 });
  const item = data?.repositories.find((repo) => repo.repository_key === ref.repositoryKey)?.items
    .find((row) => row.deliverable === ref.deliverable);
  const question = item?.questions.find(({ id }) => id === ref.questionId);
  const navigation = {
    openAgent: ({ agentId, serverId = host.id }: { agentId: string; serverId?: string }) =>
      openExternalUrl(`paseo://h/${encodeURIComponent(serverId)}/agent/${encodeURIComponent(agentId)}`),
  };
  if (!isProject) return null;
  const canAnswer = item?.owner === agentId && item.status !== "done" && question && ownerQuestions(item).includes(question);
  return <BoardAppearance.Provider value={{ theme, layout, openScreen }}>
    <BoardActions.Provider value={{ host }}>
      {item && question ? <TimelineQuestionCard item={item} question={question}
        target={{ scope, repositoryKey: ref.repositoryKey, deliverable: ref.deliverable }}
        readOnly={!online || isError} canAnswer={Boolean(canAnswer)} host={host} navigation={navigation} />
        : <Copy tone="muted">{!online || isError ? "Work Board question unavailable" : data ? "Work Board question no longer available" : "Loading Work Board question…"}</Copy>}
    </BoardActions.Provider>
  </BoardAppearance.Provider>;
}

type Question = BoardItem["questions"][number];

function TimelineQuestionCard({ host, navigation, item, question, target, readOnly, canAnswer }: {
  host: TimelineProps["host"];
  navigation: { openAgent: (ref: { agentId: string; serverId?: string }) => Promise<void> };
  item: BoardItem;
  question: Question;
  target: Target;
  readOnly: boolean;
  canAnswer: boolean;
}) {
  const input = !readOnly && canAnswer
    ? { ...target, revision: item.updated_at, kind: "answer" as const, questionId: question.id }
    : null;
  const preview = usePreview(input);
  const delivery = useDelivery(preview);
  const recipients = confirmation(preview);
  const busy = delivery.isPending;
  const disabled = !input || !recipients || busy;
  const { headline, parts, details } = questionCopy(question);
  const files = itemFileTarget(item, target.scope);
  const review = linkedDesignReview(question.id, item.owner_wait);

  function send(text: string, other?: true, note?: string) {
    if (!input || !recipients || disabled) return;
    void delivery.submit({ ...input, confirmedRecipients: recipients, text, other, note });
  }

  return <Card muted={Boolean(question.answer)}>
    <View style={styles.split}>
      <Copy tone="muted"><BoardLinks text={item.title} target={files} /></Copy>
      <Copy tone={question.answer ? "success" : "muted"}>{question.answer ? "Answered" : canAnswer ? "Waiting on you" : "Question closed or no longer waiting here"}</Copy>
    </View>
    <Copy heading="section"><BoardLinks text={headline} target={files} /></Copy>
    {question.answer ? <View accessibilityLiveRegion="polite" style={styles.stack}>
      <Copy><BoardLinks text={question.answer.text} target={files} /></Copy>
      {question.answer.note && <Copy tone="muted"><BoardLinks text={question.answer.note} target={files} /></Copy>}
      <DeliveryStatus item={item} questionId={question.id} />
    </View> : canAnswer ? <>
      <RequestPoints parts={parts} target={files} />
      {details && <Copy><BoardLinks text={details} target={files} /></Copy>}
      {review && <Copy><BoardLinks text={`[Review design](${review.url})`} /></Copy>}
      {item.owner_wait?.question_id === question.id && item.owner_wait.design_preview_status &&
        <Copy tone="warning">{item.owner_wait.design_preview_status}</Copy>}
      <AnswerForm key={answerVersion(question, item.owner_wait)} item={item} question={question}
        target={files} disabled={disabled} busy={busy} submit={send} />
      <View style={styles.row}>
        {ownerRequests(item).some(({ question: asked }) => asked?.id === question.id) &&
          <QuestionDiscussion target={target} item={item} question={question} disabled={readOnly || busy}
            host={host} navigation={navigation} />}
      </View>
      <View accessibilityLiveRegion="polite">
        {readOnly && <Copy tone="muted">Reconnect to Work Board to answer.</Copy>}
        {!readOnly && preview.isError && <Copy tone="warning">{errorText(preview.error)}</Copy>}
        {delivery.isError && <Copy tone="warning">{errorText(delivery.error)} Check the refreshed board before answering again.</Copy>}
      </View>
    </> : null}
  </Card>;
}
