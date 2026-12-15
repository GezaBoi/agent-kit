import type { RpcInput } from "@getpaseo/plugin";
import { useActionHandler, useActionScope, useAgent, useHosts, usePaseo, useRpc, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { View } from "react-native";
import { boardMergeApprovalsRpc, boardMergeApproveRpc, boardNotBefore, boardQueueActionRpc, mergeApprovalKey } from "../shared/board";
import { ChatButton, confirmation, useDelivery, usePreview } from "./actions";
import { BoardLinks, itemFileTarget } from "./board-links";
import { Surface } from "./board";
import { linkedDesignReview, openDesignReview } from "./design-review";
import { boardKey, errorText, refreshBoardLists, updateBoardItem, useBoardList, useGoalList } from "./data";
import { goalLabelsByDeliverable, goalStatusSummary } from "./goal-data";
import { Later } from "./later";
import { LiveQuestionCard } from "./live-question-card";
import { observeLiveQuestions } from "./live-question-directory";
import { checkLiveDispatch, openLiveChat, submitLiveQuestion, type LiveAnswer, type LiveCard } from "./live-questions";
import { useBoardQuery } from "./query";
import { choiceActions, mergeQueue, projectQueue, queueActionScope, queueItemSummary, queueToday, queueTurn, type QueueAnswer, type QueueCard } from "./queue-data";
import { QueueChoices, QueueLayout } from "./queue-layout";
import { boardRefreshMs, goalScreenId, screenId } from "./scope";
import { age, Button, Card, Copy, Input, styles } from "./ui";
import { scopedTarget } from "./views";
import { ApproveMergeCard } from "./merge-approval-card";
import type { MergeApprovalCard } from "./queue-data";

const globalScope = { kind: "global" } as const;
const liveVerificationDelayMs = 4_000;
type LiveDirectory = { cards: LiveCard[]; complete: boolean; error?: Error };

export function QueueScreen(props: PluginScreenProps) {
  return <Surface {...props}><QueueContent key={props.host.id} {...props} /></Surface>;
}

function QueueContent({ host, layout, theme, openScreen, navigation }: PluginScreenProps) {
  const board = useBoardList(host.id, globalScope);
  const goals = useGoalList({ scope: globalScope }, host.id);
  const cache = useQueryClient();
  const { agents } = usePaseo();
  const hostOnline = useHosts().find((candidate) => candidate.serverId === host.id)?.status === "online";
  const goalLabels = useMemo(() => goalLabelsByDeliverable(goals.data?.repositories ?? []), [goals.data]);
  const goalSummary = goalStatusSummary(goals.data?.repositories ?? []);
  const projection = useMemo(() => projectQueue(board.data?.repositories ?? [], goalLabels), [board.data, goalLabels]);
  const [skipped, setSkipped] = useState<ReadonlySet<string>>(() => new Set());
  const [lastAnswerKey, setLastAnswerKey] = useState<string>();
  const [showHistory, setShowHistory] = useState(false);
  const [historyLimit, setHistoryLimit] = useState(10);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string>();
  const [approved, setApproved] = useState<MergeApprovalCard["approval"]>();
  const busy = useRef(false);
  const [live, setLive] = useState<LiveDirectory>();
  const [liveRefresh, setLiveRefresh] = useState(0);
  const latestLive = useRef<LiveDirectory | undefined>(undefined);
  const checkTimers = useRef(new Map<string, ReturnType<typeof setTimeout>>());
  const mounted = useRef(false);
  const submitted = useRef(new Set<string>());
  const [liveStatuses, setLiveStatuses] = useState<ReadonlyMap<string, "waiting" | "unconfirmed">>(new Map());
  const [changed, setChanged] = useState<ReadonlyMap<string, string>>(new Map());
  const listApprovals = useRpc(boardMergeApprovalsRpc);
  const approveMerge = useRpc(boardMergeApproveRpc);
  const approvalsKey = [...boardKey(host.id), "merge-approvals"];
  const approvals = useBoardQuery(host.id, {
    queryKey: approvalsKey, queryFn: () => listApprovals({}), refetchInterval: boardRefreshMs,
  });

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      for (const timer of checkTimers.current.values()) clearTimeout(timer);
      checkTimers.current.clear();
    };
  }, []);

  useEffect(() => {
    setLive(undefined);
    if (!hostOnline) return;
    const stop = observeLiveQuestions(agents, host.id, (cards, complete, error) => {
      const directory = { cards, complete, error };
      latestLive.current = directory;
      setLive(directory);
    });
    return () => {
      latestLive.current = undefined;
      stop();
    };
  }, [agents, host.id, hostOnline, liveRefresh]);

  const liveCards = live?.cards.filter(({ key, form }) => !form || changed.get(key) !== form.signature) ?? [];
  const boardCards = live?.complete || live?.error ? projection.cards : projection.cards.filter(({ kind }) => kind === "question");
  const { card, skippedCount } = queueTurn(mergeQueue(boardCards, liveCards,
    approvals.isSuccess ? approvals.data.approvals : []), skipped);
  const currentGoal = card && card.kind !== "live" && goalLabels.get(`${card.repo.repository_key}/${card.item.deliverable}`);
  const lastAnswer = projection.answers.find(({ key }) => key === lastAnswerKey);
  const today = board.data?.ownerTimezone
    ? queueToday(board.data.repositories, Date.now(), board.data.ownerTimezone) : null;

  async function act(run: () => Promise<unknown>) {
    if (busy.current) return;
    busy.current = true;
    setPending(true);
    setError(undefined);
    try {
      await run();
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      busy.current = false;
      setPending(false);
    }
  }

  function skip(key: string) {
    if (busy.current) return;
    setError(undefined);
    setSkipped((current) => new Set([...current, key]));
  }

  function approve(card: MergeApprovalCard) {
    void act(async () => {
      try {
        await approveMerge({ ...card.approval, confirmed: true });
        setApproved(card.approval);
        cache.setQueryData<typeof approvals.data>(approvalsKey, (data) => data && {
          ...data, approvals: data.approvals.filter((row) => mergeApprovalKey(row) !== mergeApprovalKey(card.approval)),
        });
      } finally {
        void approvals.refetch();
      }
    });
  }

  function answerLive(target: LiveCard, answers: readonly LiveAnswer[]) {
    const signature = target.form?.signature;
    if (!signature || submitted.current.has(target.key)) return;
    void act(async () => {
      const result = await submitLiveQuestion(agents, target, answers, () =>
        latestLive.current?.cards.some(({ key, form }) => key === target.key && form?.signature === signature) === true);
      if (!mounted.current) return;
      if (result === "changed") {
        setChanged((current) => new Map(current).set(target.key, signature));
      } else if (result === "waiting" || result === "unconfirmed") {
        submitted.current.add(target.key);
        const observedGone = () => {
          const directory = latestLive.current;
          return directory?.complete === true && !directory.cards.some(({ key }) => key === target.key);
        };
        if (!observedGone()) setLiveStatuses((current) => new Map(current).set(target.key, result));
        if (result === "waiting" && !observedGone()) {
          const timer = setTimeout(async () => {
            const outcome = observedGone() ? "gone" : await checkLiveDispatch(agents, target);
            if (checkTimers.current.get(target.key) !== timer) return;
            checkTimers.current.delete(target.key);
            if (observedGone() || outcome === "gone") {
              setChanged((current) => new Map(current).set(target.key, signature));
              setLiveStatuses((current) => {
                const next = new Map(current);
                next.delete(target.key);
                return next;
              });
            } else {
              setLiveStatuses((current) => new Map(current).set(target.key, "unconfirmed"));
            }
          }, liveVerificationDelayMs);
          checkTimers.current.set(target.key, timer);
        }
      }
    });
  }

  return <QueueLayout compact={layout.compact}>
    <View style={styles.split}>
      <Copy heading="page">Queue</Copy>
      <View style={styles.row}>
        <Button label="Projects" press={() => openScreen({ screenId })} />
        <Button label="Goals" press={() => openScreen({ screenId: goalScreenId })} />
        <Button label={board.isFetching || approvals.isFetching ? "Refreshing…" : "Refresh"}
          disabled={board.isFetching || approvals.isFetching || pending} press={() => {
            setError(undefined);
            void board.refetch();
            void goals.refetch();
            void cache.invalidateQueries({ queryKey: [...boardKey(host.id), "preview"] });
            latestLive.current = undefined;
            setLive(undefined);
            setChanged(new Map());
            setLiveRefresh((current) => current + 1);
            void approvals.refetch();
          }} />
      </View>
    </View>
    {board.isError && <Copy tone="warning">{errorText(board.error)}</Copy>}
    {live?.error && <Copy tone="warning">{errorText(live.error)}</Copy>}
    {(approvals.isError || approvals.data?.unavailable) && <Copy tone="warning">Some merge approvals could not be verified.</Copy>}
    {approved && <View accessibilityLiveRegion="polite">
      <Copy tone="success">Approved {approved.repository} #{approved.number} at {approved.head}</Copy>
    </View>}
    {error && <View accessibilityLiveRegion="polite"><Copy tone="warning">{error}</Copy></View>}
    {pending && <View accessibilityLiveRegion="polite"><Copy tone="muted">Saving…</Copy></View>}
    {currentGoal && <Copy tone="muted"><BoardLinks text={currentGoal.title}
      target={{ scope: globalScope, goalId: currentGoal.goalId, repositoryKey: currentGoal.repositoryKey }} /> · {currentGoal.status}</Copy>}
    {lastAnswer && <View accessibilityLiveRegion="polite"><AnswerStatus row={lastAnswer} /></View>}
    {card?.kind === "merge-approval" ? <ApproveMergeCard key={`${card.key}/${card.approval.revision}/${card.approval.approver}`}
      card={card} busy={pending} approve={() => approve(card)} skip={() => skip(card.key)} />
      : card?.kind === "live" ? <LiveQuestionCard key={card.key} card={card} busy={pending}
      status={liveStatuses.get(card.key) ?? (submitted.current.has(card.key) ? "unconfirmed" : undefined)}
      answer={(answers) => answerLive(card, answers)}
      skip={() => skip(card.key)} openChat={navigation ? () => openLiveChat(navigation, card) : undefined} />
      : card ? <CurrentCard key={card.key} card={card} hostId={host.id} desktop={layout.platform === "web"}
        navigation={navigation} busy={pending} act={act} skip={() => skip(card.key)}
        answering={() => setLastAnswerKey(card.key)} />
      : board.data && live?.complete && !board.isError && !live.error ? <Card><Copy heading="section">
        {skippedCount ? "You’ve reached the end of Queue" : "Nothing needs you"}
      </Copy></Card> : (board.isFetching || (!live?.complete && !live?.error)) && <Copy tone="muted">Loading Queue…</Copy>}
    {skippedCount > 0 && <View style={styles.row}>
      <Button label={`Revisit skipped (${skippedCount})`} disabled={pending}
        press={() => { setError(undefined); setSkipped(new Set()); }} />
    </View>}
    <Later rows={projection.later} theme={theme} />
    {projection.answers.length > 0 && <View style={styles.stack}>
      <View style={styles.row}>
        <Button label={showHistory ? "Hide answer history" : "Answer history"} selected={showHistory}
          press={() => setShowHistory(!showHistory)} />
      </View>
      {showHistory && projection.answers.slice(0, historyLimit).map((row) => <Card key={row.key} muted>
        <Copy tone="muted"><BoardLinks text={queueItemSummary(row.repo, row.item, goalLabels)} target={itemFileTarget(row.item)} /></Copy>
        <Copy><BoardLinks text={row.question.text} target={itemFileTarget(row.item)} /></Copy>
        <Copy tone="muted"><BoardLinks text={row.question.answer.text} target={itemFileTarget(row.item)} /></Copy>
        <AnswerStatus row={row} />
      </Card>)}
      {showHistory && projection.answers.length > historyLimit && <View style={styles.row}>
        <Button label="Show more" press={() => setHistoryLimit(historyLimit + 10)} />
      </View>}
    </View>}
    {today ? <Copy tone="muted">{today.answered} answered today · {today.shipped} shipped today</Copy>
      : board.data && <Copy tone="warning">Check the board owner time zone to see today’s totals.</Copy>}
    {goalSummary && <Copy tone="muted">Goals · {goalSummary}</Copy>}
  </QueueLayout>;
}

function AnswerStatus({ row }: { row: QueueAnswer }) {
  return <View style={styles.row}>
    <Copy tone={row.tone}>{row.delivery}</Copy>
    {row.shipped && <Copy tone="success">Shipped</Copy>}
  </View>;
}

function AskingAgent({ agentId, fallbackRole, title }: { agentId: string; fallbackRole?: string | null; title?: string }) {
  const name = useAgent(agentId, (agent) => agent.title);
  const role = useAgent(agentId, (agent) => agent.labels.role);
  return <Copy tone="muted" lines={1}>{title || name || agentId}{(role || fallbackRole) && ` · ${role || fallbackRole}`}</Copy>;
}

function CurrentCard({ card, hostId, desktop, navigation, busy, act, skip, answering }: {
  card: QueueCard;
  hostId: string;
  desktop: boolean;
  navigation: PluginScreenProps["navigation"];
  busy: boolean;
  act: (run: () => Promise<unknown>) => Promise<void>;
  skip: () => void;
  answering: () => void;
}) {
  const { item } = card;
  const question = card.kind === "question" ? card.question : null;
  const designReview = linkedDesignReview(question?.id ?? null, item.owner_wait);
  const target = scopedTarget(card.repo, item);
  const files = itemFileTarget(item);
  const actionTarget = target && { ...target, revision: item.updated_at };
  const [draft, setDraft] = useState("");
  const [scheduling, setScheduling] = useState(false);
  const [date, setDate] = useState("");
  const [inputFocused, setInputFocused] = useState(false);
  const preview = usePreview(actionTarget && question
    ? { ...actionTarget, kind: "answer", questionId: question.id } : null);
  const delivery = useDelivery(preview);
  const recipients = confirmation(preview);
  const primary = preview.data?.recipients.find(({ kind }) => kind === "primary");
  const callQueueAction = useRpc(boardQueueActionRpc);
  const cache = useQueryClient();
  const action = useMutation({
    mutationFn: async (input: RpcInput<typeof boardQueueActionRpc>) => {
      await cache.cancelQueries({ queryKey: [...boardKey(hostId), "list"] });
      return callQueueAction(input);
    },
    retry: false,
    networkMode: "always",
    onSuccess: ({ item: updated }) => { updateBoardItem(cache, hostId, updated); },
    onSettled: () => { refreshBoardLists(cache, hostId); },
  });
  const accept = !!(actionTarget && question && recipients) && !busy && !scheduling;
  const scope = useActionScope(queueActionScope, { active: desktop && accept && !inputFocused });
  const agentId = question?.asked_by ?? item.owner;
  const doneBlocked = card.kind === "wait" && item.questions.some(({ answer, state, derived }) =>
    !answer && (state === "with_owner" || derived?.scheduled));
  const since = card.kind === "question" ? `Asked ${age(card.question.asked_at)}` : `Waiting ${age(card.wait.since)}`;
  const context = item.next || (item.goal !== item.title && item.goal) || since;
  const notBefore = date.trim();
  const validDate = boardNotBefore.safeParse(notBefore).success;

  function answer(text: string) {
    if (!accept || !actionTarget || !recipients || !question || !text.trim()) return;
    void act(() => {
      answering();
      return delivery.mutateAsync({ ...actionTarget, kind: "answer", questionId: question.id,
        text, confirmedRecipients: recipients });
    });
  }

  function saveLater() {
    if (!actionTarget || !validDate || busy) return;
    const input = card.kind === "question"
      ? { ...actionTarget, kind: "defer-question" as const, questionId: card.question.id, notBefore }
      : { ...actionTarget, kind: "defer-wait" as const, waitSince: card.wait.since, notBefore };
    void act(() => action.mutateAsync(input));
  }

  function markDone() {
    if (!actionTarget || card.kind !== "wait" || busy) return;
    void act(() => action.mutateAsync({ ...actionTarget, kind: "done", waitSince: card.wait.since }));
  }

  function reviewDesign() {
    if (!designReview || busy || !navigation?.openBrowser) return;
    void act(async () => openDesignReview(navigation, designReview, hostId));
  }

  return <Card>
    <Copy tone="muted">{card.repo.project}</Copy>
    <Copy heading="section"><BoardLinks text={item.title} target={files} /></Copy>
    {agentId ? <AskingAgent agentId={agentId} title={primary?.title}
      fallbackRole={agentId === item.owner ? item.role : null} /> : item.role && <Copy tone="muted">{item.role}</Copy>}
    <Copy heading="item"><BoardLinks text={card.kind === "question" ? card.question.text : card.wait.reason} target={files} /></Copy>
    <Copy tone="muted" lines={1}><BoardLinks text={context} target={files} /></Copy>
    {item.owner_wait?.design_preview_status && question?.id === item.owner_wait.question_id &&
      <Copy tone="warning">{item.owner_wait.design_preview_status}</Copy>}
    {designReview && !navigation?.openBrowser &&
      <Copy tone="warning">Workspace browser is unavailable on this platform.</Copy>}
    {!target && <Copy tone="warning">Open this project in its Paseo workspace to act on this card.</Copy>}
    {doneBlocked && <Copy tone="muted">This deliverable has unanswered owner or scheduled questions. Skip this wait to keep working through Queue.</Copy>}
    {question && !scheduling && <>
      {question.choices.slice(0, choiceActions.length).map((choice, index) => <ChoiceBinding key={index}
        id={choiceActions[index]} scope={scope} enabled={desktop && accept && !inputFocused} answer={() => answer(choice)} />)}
      {target && preview.isError ? <Copy tone="warning">{errorText(preview.error)}</Copy>
        : target && !recipients && <Copy tone="muted">Checking recipient…</Copy>}
      <QueueChoices choices={question.choices} target={files} disabled={!accept} answer={answer} />
      {question.free_text_allowed && <View style={styles.stack}>
        <Input label="Your answer" value={draft} change={setDraft} focus={setInputFocused} disabled={!accept} />
        <View style={styles.row}>
          <Button label="Send answer" primary disabled={!accept || !draft.trim()} press={() => answer(draft)} />
        </View>
      </View>}
    </>}
    {scheduling ? <View style={styles.stack}>
      <Copy tone="muted">Use the project’s owner time zone. A date alone starts at midnight.</Copy>
      <Input label="Not before" placeholder="YYYY-MM-DD or YYYY-MM-DDTHH:MM"
        value={date} change={setDate} disabled={busy} singleLine />
      <View style={styles.row}>
        <Button label="Schedule" primary disabled={busy || !validDate || !target} press={saveLater} />
        <Button label="Cancel" disabled={busy} press={() => { setScheduling(false); setInputFocused(false); }} />
      </View>
    </View> : <View style={styles.row}>
      {card.kind === "wait" && <Button label="Done" primary disabled={busy || !target || doneBlocked} press={markDone} />}
      <Button label="Later" disabled={busy || !target} press={() => setScheduling(true)} />
      {designReview && <Button label="Review design" disabled={busy || !navigation?.openBrowser} press={reviewDesign} />}
      <ChatButton target={agentId ? target : null} disabled={busy}
        destination={question ? { kind: "asker", questionId: question.id } : { kind: "owner" }} />
      <Button label="Skip" disabled={busy} press={skip} />
    </View>}
  </Card>;
}

function ChoiceBinding({ id, scope, enabled, answer }: {
  id: string; scope: ReturnType<typeof useActionScope>; enabled: boolean; answer: () => void;
}) {
  useActionHandler(id, answer, { scope, enabled });
  return null;
}
