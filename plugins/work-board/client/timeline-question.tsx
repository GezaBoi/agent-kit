import { AnswerForm } from "./answer-form";
import { answerVersion } from "./answer-draft";
import {
  openExternalUrl, useAgent, useHosts, useWorkspace, type PluginTimelineItemProps, type PluginScreenProps,
} from "@getpaseo/plugin/client";
import type { z } from "zod";
import { View } from "react-native";
import type { BoardItem } from "../shared/board";
import { questionCopy } from "../shared/question-copy";
import { isOrchestratorRole } from "../shared/roles";
import { BoardActions, confirmation, DeliveryStatus, useDelivery, usePreview } from "./actions";
import { BoardText, itemFileTarget } from "./board-links";
import { isQueueOnlyQuestion, ownerQuestions, questionTimelineRef } from "../shared/question-timeline";
import { boardReadError, errorText, useBoardList } from "./data";
import { Disclosure } from "./board-summary";
import { linkedDesignReview } from "./design-review";
import { QuestionDiscussion } from "./question-discussion";
import { QuestionPreviewLinks, RequestPoints } from "./question-details";
import { BoardAppearance, Card, Copy, styles } from "./ui";
import { ownerRequests } from "./view-data";
import { WalkthroughContext, type WalkthroughTarget } from "./walkthrough-context";

type TimelineProps = PluginTimelineItemProps<z.infer<typeof questionTimelineRef>> & Pick<PluginScreenProps, "openScreen">;

export function TimelineQuestion(props: TimelineProps) {
  const { agentId, host } = props;
  const workspaceId = useAgent(agentId, (agent) =>
    agent.background || agent.hostId !== host.id ? null : agent.workspaceId);
  const orchestrator = useAgent(agentId, (agent) => agent.hostId === host.id && isOrchestratorRole(agent.labels.role));
  return workspaceId ? <WorkspaceTimelineQuestion {...props} workspaceId={workspaceId} orchestrator={!!orchestrator} /> : null;
}

type WorkspaceTimelineProps = TimelineProps & { workspaceId: string; orchestrator: boolean };

function WorkspaceTimelineQuestion({ host, workspaceId, item, ...props }: WorkspaceTimelineProps) {
  const isProject = useWorkspace(workspaceId, (workspace) =>
    workspace.projectKind === "git" && Boolean(workspace.projectId) && !workspace.archivingAt);
  const online = useHosts().some((entry) => entry.serverId === host.id && entry.status === "online");
  const scope = { kind: "workspace", workspaceId } as const;
  const board = useBoardList(host.id, scope, item.data.deliverable, { enabled: !!isProject && online, refreshMs: 5_000 });
  if (!isProject) return null;
  return <TimelineQuestionContent {...props} host={host} workspaceId={workspaceId} item={item} online={online} board={board} />;
}

export function TimelineQuestionContent({ host, agentId, workspaceId, orchestrator, theme, layout, openScreen, item: { data: ref },
  online, board }: WorkspaceTimelineProps & { online: boolean; board: Pick<ReturnType<typeof useBoardList>, "data" | "error"> }) {
  if (isQueueOnlyQuestion(ref.deliverable, ref.questionId)) return null;
  const scope = { kind: "workspace", workspaceId } as const;
  const { data } = board;
  const readError = boardReadError(board);
  const item = data?.repositories.find((repo) => repo.repository_key === ref.repositoryKey)?.items
    .find((row) => row.deliverable === ref.deliverable);
  const question = item?.questions.find(({ id }) => id === ref.questionId);
  const message = !online ? `Reconnect to Work Board to ${question ? "answer" : "load this question"}.`
    : readError ? errorText(readError)
    : question ? null
    : data ? "Work Board question no longer available" : "Loading Work Board question…";
  const navigation = {
    openAgent: ({ agentId, serverId = host.id }: { agentId: string; serverId?: string }) =>
      openExternalUrl(`paseo://h/${encodeURIComponent(serverId)}/agent/${encodeURIComponent(agentId)}`),
  };
  const canAnswer = item && (item.owner === agentId || orchestrator) && item.status !== "done"
    && question && ownerQuestions(item).includes(question);
  return <BoardAppearance.Provider value={{ theme, layout, openScreen }}>
    <BoardActions.Provider value={{ host }}>
      {item && question ? <TimelineQuestionCard item={item} question={question}
        target={{ scope, repositoryKey: ref.repositoryKey, deliverable: ref.deliverable }}
        readOnly={!online || Boolean(readError)} canAnswer={Boolean(canAnswer)} host={host} navigation={navigation} /> : null}
      {message && <Copy tone={online && readError ? "warning" : "muted"}>{message}</Copy>}
    </BoardActions.Provider>
  </BoardAppearance.Provider>;
}

type Question = BoardItem["questions"][number];

function TimelineQuestionCard({ host, navigation, item, question, target, readOnly, canAnswer }: {
  host: TimelineProps["host"];
  navigation: { openAgent: (ref: { agentId: string; serverId?: string }) => Promise<void> };
  item: BoardItem;
  question: Question;
  target: WalkthroughTarget;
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
  const context = question.context;
  const questionBody = <>
    <RequestPoints parts={parts} target={files} />
    {details && <BoardText text={details} target={files} />}
  </>;

  function send(text: string, other?: true, note?: string) {
    if (!input || !recipients || disabled) return;
    void delivery.submit({ ...input, confirmedRecipients: recipients, text, other, note });
  }

  return <Card muted={Boolean(question.answer)}>
    <View style={styles.split}>
      <BoardText tone="muted" text={item.title} target={files} />
      <Copy tone={question.answer ? "success" : "muted"}>{question.answer ? "Answered" : canAnswer ? "Waiting on you" : "Question closed or no longer waiting here"}</Copy>
    </View>
    <BoardText heading="section" text={headline} target={files} />
    {context ? <WalkthroughContext context={context} hostId={host.id} target={target} text={[...parts, details]}
      exclude={[question.preview?.tailnet_url ?? undefined, question.preview?.local_url, review?.url]} /> : questionBody}
    <QuestionPreviewLinks preview={question.preview} reviewUrl={review?.url} />
    {question.answer ? <View accessibilityLiveRegion="polite" style={styles.stack}>
      <BoardText text={question.answer.text} target={files} />
      {question.answer.note && <BoardText tone="muted" text={question.answer.note} target={files} />}
      <DeliveryStatus item={item} questionId={question.id} />
    </View> : canAnswer ? <>
      {item.owner_wait?.question_id === question.id && item.owner_wait.design_preview_status &&
        <Copy tone="warning">{item.owner_wait.design_preview_status}</Copy>}
      <AnswerForm key={answerVersion(question, item.owner_wait)} item={item} question={question} optionNotes={context?.optionNotes}
        target={files} disabled={disabled} busy={busy} submit={send} />
      <View style={styles.row}>
        {ownerRequests(item).some(({ question: asked }) => asked?.id === question.id) &&
          <QuestionDiscussion target={target} item={item} question={question} disabled={readOnly || busy}
            host={host} navigation={navigation} />}
      </View>
      <View accessibilityLiveRegion="polite">
        {!readOnly && preview.isError && <Copy tone="warning">{errorText(preview.error)}</Copy>}
        {delivery.isError && <Copy tone="warning">{errorText(delivery.error)} Check the refreshed board before answering again.</Copy>}
      </View>
    </> : null}
    {context && (parts.length > 0 || details) && <Disclosure label="Question background">{questionBody}</Disclosure>}
  </Card>;
}
