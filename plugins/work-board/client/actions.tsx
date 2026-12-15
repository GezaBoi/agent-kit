import { BoardLinks, Choice, itemFileTarget } from "./board-links";
import type { RpcInput } from "@getpaseo/plugin";
import type { PluginScreenProps } from "@getpaseo/plugin/client";
import { useRpc } from "@getpaseo/plugin/client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useState } from "react";
import { Text, View } from "react-native";
import { boardActionRpc, boardChatRpc, boardPreviewRpc, type BoardItem } from "../shared/board";
import { boardKey, errorText, goalKey, recipientName, refreshBoardLists, updateBoardItem, type Target } from "./data";
import { useBoardQuery } from "./query";
import { linkedDesignReview, openDesignReview } from "./design-review";
import { QuestionBlocks, QuestionDetails, QuestionSummary } from "./question-details";
import { age, Button, Card, Chip, Copy, Input, styles, useColors } from "./ui";
import { overviewAnswerMutationKey, questionKey, questionState, questionThreads } from "./view-data";

export const BoardActions = createContext<Pick<PluginScreenProps, "host" | "navigation"> | null>(null);

export function useBoardActions() {
  const actions = useContext(BoardActions);
  if (!actions) throw new Error("Missing work board actions.");
  return actions;
}

export function ChatButton({ target, destination, label = "Open chat", disabled, quiet }: {
  target: Target | null;
  destination: RpcInput<typeof boardChatRpc>["destination"];
  label?: string;
  disabled?: boolean;
  quiet?: boolean;
}) {
  const { host, navigation } = useBoardActions();
  const chat = useRpc(boardChatRpc);
  const lookup = useMutation({
    mutationFn: chat,
    retry: false,
    onSuccess: ({ agentId }) => navigation?.openAgent({ agentId, serverId: host.id }),
  });
  if (!target || !navigation) return null;
  return <View style={styles.stack}>
    <Button quiet={quiet} label={lookup.isPending ? "Finding chat…" : label} disabled={disabled || lookup.isPending}
      press={() => lookup.mutate({ ...target, destination })} />
    {lookup.isError && <Copy tone="warning">{errorText(lookup.error)}</Copy>}
  </View>;
}

type Preview = RpcInput<typeof boardPreviewRpc>;
type Action = RpcInput<typeof boardActionRpc>;

export function useDelivery(preview: ReturnType<typeof usePreview>, overviewQuestionKey?: string) {
  const { host } = useBoardActions();
  const call = useRpc(boardActionRpc);
  const cache = useQueryClient();
  const mutation = useMutation({
    mutationKey: overviewQuestionKey ? [...overviewAnswerMutationKey(host.id), overviewQuestionKey] : undefined,
    mutationFn: async (action: Action) => {
      await cache.cancelQueries({ queryKey: [...boardKey(host.id), "list"] });
      await cache.cancelQueries({ queryKey: goalKey });
      return call(action);
    },
    networkMode: "always",
    retry: false,
    onSuccess: ({ item: updated }) => {
      updateBoardItem(cache, host.id, updated);
    },
    onError: () => {
      void preview.refetch();
    },
    onSettled: () => {
      refreshBoardLists(cache, host.id);
    },
  });
  return mutation;
}

export function DeliveryStatus({ item, questionId, showAccepted = true }: {
  item: BoardItem; questionId?: string; showAccepted?: boolean;
}) {
  const relevant = item.delivery_receipts.filter((receipt) =>
    questionId ? receipt.question_id === questionId : receipt.kind !== "answer");
  const visible = relevant.flatMap((receipt, index) => receipt.recipients
    .filter(({ status }) => status !== "accepted" || (showAccepted && index === relevant.length - 1))
    .map((recipient) => ({ key: receipt.id + "/" + recipient.agentId, recipient, kind: receipt.kind })));
  if (!visible.length) return null;
  return <View accessibilityLiveRegion="polite" style={styles.stack}>
    <Copy tone="muted">Saved to the board</Copy>
    {visible.map(({ key, recipient, kind }) => <Copy key={key}
      tone={recipient.status === "accepted" ? "success" : "warning"}>
      {kind === "claim" ? "Claim · " : kind === "resume" ? "Resume · " : ""}
      {recipientName(recipient)} · {recipient.status === "accepted" ? "Accepted by Paseo" : "Delivery unconfirmed"}
    </Copy>)}
  </View>;
}

export function usePreview(input: Preview | null) {
  const { host } = useBoardActions();
  const preview = useRpc(boardPreviewRpc);
  return useBoardQuery(host.id, {
    queryKey: [...boardKey(host.id), "preview", input],
    queryFn: () => input ? preview(input) : Promise.resolve(null),
    enabled: input !== null,
    staleTime: 15_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

export function confirmation(preview: ReturnType<typeof usePreview>) {
  if (!preview.isSuccess || preview.isFetching || !preview.data?.recipients.length) return null;
  return preview.data.recipients.map(({ kind, agentId }) => ({ kind, agentId }));
}

function Recipients({ preview }: { preview: ReturnType<typeof usePreview> }) {
  if (preview.isError) return <Copy tone="warning">{errorText(preview.error)}</Copy>;
  if (preview.isFetching || preview.isPending) return <Copy tone="muted">Checking recipients…</Copy>;
  return <View style={styles.stack}>
    {preview.data?.recipients.map((recipient) => <Copy key={recipient.agentId} tone="muted">
      {recipient.kind === "primary" ? "To" : "Also notifies"} · {recipient.title === recipient.agentId
        ? recipient.agentId : `${recipient.title} · ${recipient.agentId}`}
    </Copy>)}
  </View>;
}

export function QuestionCard({ item, question, target, now, overview, followedUp }: {
  item: BoardItem; question: BoardItem["questions"][number]; target: Target | null; overview?: boolean;
  now: number; followedUp?: boolean;
}) {
  const { host, navigation } = useBoardActions();
  const [reviewError, setReviewError] = useState<string>();
  const [choice, setChoice] = useState<number | null>(null);
  const [custom, setCustom] = useState(false);
  const [draft, setDraft] = useState("");
  const [responding, setResponding] = useState(false);
  const checking = question.agent_check?.state === "checking";
  const outside = question.outside_wait;
  const closed = Boolean(question.answer || question.resolution);
  const review = !closed && linkedDesignReview(question.id, item.owner_wait);
  const input = responding && target && !closed && !checking && !outside
    ? { ...target, revision: item.updated_at, kind: "answer" as const, questionId: question.id }
    : null;
  const preview = usePreview(input);
  const mutation = useDelivery(preview, overview ? questionKey(item, question.id) : undefined);
  const answer = custom || !question.choices.length ? draft.trim()
    : choice === null ? "" : question.choices[choice] ?? "";
  const confirmedRecipients = confirmation(preview);
  const disabled = mutation.isPending || !confirmedRecipients;
  const askMeta = overview ? `${item.project} · ${item.title} · ` : "";
  const state = questionState(question, now, followedUp);
  const files = itemFileTarget(item, target?.scope);

  return <Card muted={Boolean(question.answer)}>
    <QuestionSummary question={question} target={files} />
    <View style={styles.row}>
      <Copy tone="muted">{askMeta}Asked {age(question.asked_at, now)}</Copy>
      {outside && <Chip>Waiting on others</Chip>}
      {!outside && state === "open" && <Chip>Open</Chip>}
      {!outside && state === "seen" && <Chip>Seen</Chip>}
      {!outside && state === "with_owner" && <Chip tone="warning">{checking ? "Being checked" : "With owner"}</Chip>}
      {state === "waiting" && <Chip>Answered · Waiting for agent</Chip>}
      {state === "overdue" && <Chip tone="warning">Answered · Waiting for agent</Chip>}
      {state === "resolved" && <Chip tone="success">{question.withdrawal ? "Withdrawn" : question.resolution?.superseded_by ? "Superseded" : "Resolved"}</Chip>}
      {state === "followed-up" && <Chip>Resolved · Followed up</Chip>}
    </View>
    {!closed && item.owner_wait?.question_id === question.id && item.owner_wait.design_preview_status &&
      <Copy tone="warning">{item.owner_wait.design_preview_status}</Copy>}
    {review && navigation?.openBrowser && <Button label="Review design" press={() => {
      try {
        openDesignReview(navigation, review, host.id);
        setReviewError(undefined);
      } catch (error) {
        setReviewError(errorText(error));
      }
    }} />}
    {reviewError && <Copy tone="warning">{reviewError}</Copy>}
    <QuestionBlocks text={question.blocks} target={files} />
    {outside && <Copy tone="muted">{outside.person} · Check-in {new Date(outside.next_check_in_at).toLocaleString()}</Copy>}
    {question.answer && <>
      <Copy tone="muted">{question.answer.by} · {question.answer.other && "Other: "}
        <BoardLinks text={question.answer.text} target={files} /> · Answered {age(question.answer.at, now)}</Copy>
    </>}
    {!closed && !checking && !outside && <>
        {target && !responding ? <Button label="Answer…" press={() => setResponding(true)} /> : target ? <>
          {question.choices.length > 0 && <View accessibilityRole="radiogroup" style={styles.row}>
            {question.choices.map((label, index) => <Choice key={index} text={label} target={files} radio
              selected={!custom && choice === index} disabled={mutation.isPending}
              press={() => { setChoice(index); setCustom(false); }} />)}
            {question.free_text_allowed && <Button label="Other…" radio selected={custom}
              press={() => setCustom(true)} disabled={mutation.isPending} />}
          </View>}
          {question.free_text_allowed && (custom || !question.choices.length) &&
            <Input label="Your answer" value={draft} change={setDraft} disabled={mutation.isPending} />}
          <Recipients preview={preview} />
          <View style={styles.row}>
            <Button label={mutation.isPending ? "Sending…" : "Send answer"} primary
              disabled={disabled || !answer || answer.length > 4000 || answer.includes("\0")}
              press={() => {
                if (input && confirmedRecipients) mutation.mutate({
                  ...input, text: answer, other: custom && question.choices.length ? true : undefined, confirmedRecipients,
                });
              }} />
          </View>
        </> : <Copy tone="muted">Open the work board from the intended workspace’s Command Center to answer.</Copy>}
      </>}
    {question.resolution && <Copy><BoardLinks text={question.resolution.note} target={files} /></Copy>}
    <QuestionDetails question={question} target={files} />
    {mutation.isError && <Copy tone="warning">{errorText(mutation.error)} Check the refreshed board before acting again.</Copy>}
    <DeliveryStatus item={item} questionId={question.id} />
  </Card>;
}

function FollowedUpQuestion({ item, question, target, now }: {
  item: BoardItem; question: BoardItem["questions"][number]; target: Target | null; now: number;
}) {
  const [expanded, setExpanded] = useState(false);
  return <View style={styles.stack}>
    <Button label={`${question.id} · Resolved · Followed up`} selected={expanded}
      press={() => setExpanded(!expanded)} />
    {expanded ? <QuestionCard item={item} question={question} target={target} now={now} followedUp />
      : <DeliveryStatus item={item} questionId={question.id} showAccepted={false} />}
  </View>;
}

export function QuestionThreads({ item, target, now, threads = questionThreads(item.questions) }: {
  item: BoardItem; target: Target | null; now: number; threads?: ReturnType<typeof questionThreads>;
}) {
  return threads.map((thread) => (
    <View key={thread[0].id} style={styles.stack}>
      {thread.map((question, index) => (
        <View key={question.id} style={{ marginStart: Math.min(index, 3) * 8 }}>
          {index < thread.length - 1
            ? <FollowedUpQuestion item={item} question={question} target={target} now={now} />
            : <QuestionCard item={item} question={question} target={target} now={now} />}
        </View>
      ))}
    </View>
  ));
}

export function ClaimControl({ item, target, canClaim }: {
  item: BoardItem; target: Target | null; canClaim: boolean;
}) {
  const [mode, setMode] = useState<"claim" | "resume" | null>(null);
  const [note, setNote] = useState("");
  const kind = item.claim ? "resume" : "claim";
  const input: Exclude<Preview, { kind: "answer" }> | null = mode === kind && target
    ? { ...target, revision: item.updated_at, kind }
    : null;
  const preview = usePreview(input);
  const mutation = useDelivery(preview);
  const confirmedRecipients = confirmation(preview);
  const disabled = mutation.isPending || !confirmedRecipients || note.includes("\0") || note.trim().length > 4000;

  function confirm() {
    if (!input || !confirmedRecipients || disabled) return;
    mutation.mutate({ ...input, confirmedRecipients, note: note.trim() || undefined }, {
      onSuccess: () => { setMode(null); setNote(""); },
    });
  }

  return <View style={styles.stack}>
    {item.claim && <>
      <Copy tone="warning">{item.claim.by} is on it · {age(item.claim.since)}</Copy>
      {item.claim.note ? <Copy tone="muted"><BoardLinks text={item.claim.note} target={itemFileTarget(item, target?.scope)} /></Copy> : null}
    </>}
    {input ? <View style={styles.stack}>
      <Input label="Add a short note (optional)" value={note} change={setNote} disabled={mutation.isPending} />
      <Recipients preview={preview} />
      <View style={styles.row}>
        <Button label="Cancel" disabled={mutation.isPending} press={() => { setMode(null); setNote(""); }} />
        <Button label={mutation.isPending ? "Sending…" : kind === "claim" ? "Confirm — I’m on it" : "Confirm resume"}
          primary disabled={disabled} press={confirm} />
      </View>
    </View> : target && (item.claim || canClaim) && <View style={styles.row}>
      <Button label={item.claim ? "Done, resume" : "I’ll take this"} press={() => setMode(kind)} />
    </View>}
    {mutation.isError && <Copy tone="warning">{errorText(mutation.error)} Check the refreshed board before acting again.</Copy>}
    <DeliveryStatus item={item} />
  </View>;
}

export function Mockups({ item, target }: { item: BoardItem; target: Target | null }) {
  const colors = useColors();
  if (!item.design) return null;
  const { slug, artboards } = item.design;
  return <View style={[styles.stack, { borderTopWidth: 1, borderColor: colors.border, paddingTop: 10 }]}>
    <Copy heading="item">Mockups</Copy>
    <Copy tone="muted">{slug} · {artboards.length} {artboards.length === 1 ? "artboard" : "artboards"}</Copy>
    <View style={styles.row}>{artboards.map((title, index) => <Text key={index} style={{
      color: colors.foreground, backgroundColor: colors.surface2, borderRadius: 5, padding: 6, flexShrink: 1,
    }}>{title}</Text>)}</View>
    <Copy tone="muted">In Designer chat, ask for the “{slug}” canvas.</Copy>
    <View style={styles.row}><ChatButton target={target} destination={{ kind: "designer" }} label="Open Designer chat" /></View>
  </View>;
}
