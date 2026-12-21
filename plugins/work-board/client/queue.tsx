import type { RpcInput } from "@getpaseo/plugin";
import { useActionHandler, useActionScope, useAgent, usePaseo, useRpc, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { ScrollView, View } from "react-native";
import { boardMergeApprovalsRpc, boardMergeApproveRpc, boardNotBefore, boardQueueActionRpc, mergeApprovalKey, repositoryKey } from "../shared/board";
import { repeatsBoardText } from "../shared/board-links";
import { ChatButton, confirmation, useDelivery, usePreview } from "./actions";
import { readableAgentName } from "./agent-name";
import { BoardLinks, itemFileTarget } from "./board-links";
import { Surface } from "./board";
import { Disclosure } from "./board-summary";
import { ChoiceNote } from "./choice-note";
import { linkedDesignReview, openDesignReview } from "./design-review";
import { boardKey, boardReadError, errorText, refreshBoardLists, updateBoardItem, useBoardList } from "./data";
import { deliverableAbout } from "./deliverable-data";
import { goalLabelsByDeliverable } from "./goal-data";
import { LaterRow } from "./later";
import { OwnerWaitActions } from "./owner-wait-action";
import { LiveQuestionCard } from "./live-question-card";
import { checkLiveDispatch, openLiveChat, submitLiveQuestion, type LiveAnswer, type LiveCard } from "./live-questions";
import { useBoardQuery } from "./query";
import { choiceNeedsNote, ownerRequestCopy } from "../shared/question-copy";
import { OutsideAnswers, QuestionBlocks, QuestionSummary, QuestionDetails, RequestPoints } from "./question-details";
import { QuestionDiscussion } from "./question-discussion";
import {
  checkOutcome, choiceActions, mergeQueue, projectQueue, queueActionScope, queueConnectionState,
  queueProjectFor, queueRequestCopy, queueToday, requestedApprovalCard,
  type MergeApprovalCard, type QueueAnswer, type QueueCard, type QueueOutside, type QueueProject,
} from "./queue-data";
import {
  ProjectLabel, QueueBody, QueueCardHeader, QueueChoices, QueueCountControl, QueueDisclosure, QueueIndex, QueueLayout,
  type QueuePager,
} from "./queue-layout";
import { globalQueueScope, useQueueSource } from "./queue-source";
import { boardRefreshMs, goalScreenId, screenId } from "./scope";
import { BoardReadWarnings } from "./board-read-warnings";
import { age, Button, Card, Chip, Copy, Input, styles, SubmitHint } from "./ui";
import { scopedTarget } from "./views";
import { ApproveMergeCard } from "./merge-approval-card";
import { activeSince, outsideCheckInDue } from "./view-data";


const liveVerificationDelayMs = 4_000;
type QueueTab = "waiting" | "answers" | "later";

export function QueueScreen(props: PluginScreenProps) {
  const { repositoryKey, deliverable, prNumber } = props.params;
  return <Surface {...props}><QueueContent
    key={`${props.host.id}/${repositoryKey ?? ""}/${deliverable ?? ""}/${prNumber ?? ""}`} {...props} /></Surface>;
}

function QueueContent({ host, layout, theme, openScreen, navigation, params }: PluginScreenProps) {
  const { board, boardCards, directory, goals, live, online, projection, attention, reviews } = useQueueSource(host.id);
  const cache = useQueryClient();
  const updateOutside = useRpc(boardQueueActionRpc);
  const { agents } = usePaseo();
  const goalLabels = useMemo(() => goalLabelsByDeliverable(goals.data?.repositories ?? []), [goals.data]);
  const [width, setWidth] = useState(0);
  const compact = layout.compact || (width > 0 && width < 720);
  const [tab, setTab] = useState<QueueTab>("waiting");
  const [projectFilter, setProject] = useState<QueueProject | null>();
  const initialProjectKey = repositoryKey.safeParse(params.projectFilter).data;
  const initialProject = initialProjectKey && (board.data?.repositories.find((repo) => repo.repository_key === initialProjectKey)
    ?? goals.data?.repositories.find((repo) => repo.repository_key === initialProjectKey));
  const project = projectFilter === undefined
    ? initialProject ? { key: initialProject.repository_key, label: initialProject.project } : null : projectFilter;
  const [selected, setSelected] = useState<string>();
  const [showChecking, setShowChecking] = useState(false);
  const [showOutside, setShowOutside] = useState(false);
  const [showReviews, setShowReviews] = useState(false);
  const [skipped, setSkipped] = useState<ReadonlySet<string>>(() => new Set());
  const [lastAnswerKey, setLastAnswerKey] = useState<string>();
  const [historyLimit, setHistoryLimit] = useState(10);
  const historyBoard = useBoardList(host.id, globalQueueScope, undefined, { enabled: online && tab === "answers" });
  const history = useMemo(() => historyBoard.data ? projectQueue(historyBoard.data.repositories).history : [], [historyBoard.data]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string>();
  const [approved, setApproved] = useState<MergeApprovalCard>();
  const busy = useRef(false);
  const checkTimers = useRef(new Map<string, ReturnType<typeof setTimeout>>());
  const mounted = useRef(false);
  const listApprovals = useRpc(boardMergeApprovalsRpc);
  const approveMerge = useRpc(boardMergeApproveRpc);
  const approvalsKey = [...boardKey(host.id), "merge-approvals"];
  const approvals = useBoardQuery(host.id, {
    queryKey: approvalsKey, queryFn: () => listApprovals({}), enabled: online, refetchInterval: boardRefreshMs,
  });

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      for (const timer of checkTimers.current.values()) clearTimeout(timer);
      checkTimers.current.clear();
      directory.interruptSubmissions();
    };
  }, [directory]);

  useEffect(() => {
    if (online) return;
    for (const timer of checkTimers.current.values()) clearTimeout(timer);
    checkTimers.current.clear();
    directory.interruptSubmissions();
  }, [directory, online]);

  const allCards = mergeQueue(boardCards, live.cards, online ? approvals.data?.approvals : undefined);
  const projectMatches = (key: string) => !project || key === project.key;
  const filteredReviews = reviews.filter(({ repo }) => projectMatches(repo.repository_key));
  const filtered = allCards.filter((row) => projectMatches(queueProjectFor(row, attention.projectForCard).key));
  const available = filtered.filter(({ key }) => !skipped.has(key));
  const requested = selected === undefined && params.repositoryKey && params.deliverable && params.prNumber
    ? { repositoryKey: params.repositoryKey, deliverable: params.deliverable, number: Number(params.prNumber) }
    : null;
  const card = requested
    ? requestedApprovalCard(available, requested,
      Boolean(online && approvals.isSuccess && !approvals.isFetching && !approvals.data.unavailable))
    : available.find(({ key }) => key === selected) ?? available[0];
  const skippedCount = filtered.length - available.length;
  const index = card ? available.indexOf(card) : 0;
  const scheduledRows = useMemo(() => tab === "later" && board.data && goalLabels.size
    ? projectQueue(board.data.repositories, goalLabels).later : projection.later,
  [tab, board.data, goalLabels, projection.later]);
  const laterRows = scheduledRows.filter(({ project: rowProject }) => projectMatches(rowProject.key));
  const outsideRows = projection.outside.filter(({ project: rowProject }) => projectMatches(rowProject.key));
  const outsideDue = outsideRows.filter(({ wait }) => outsideCheckInDue(wait, board.dataUpdatedAt));
  const outsideUpcoming = outsideRows.filter(({ wait }) => !outsideCheckInDue(wait, board.dataUpdatedAt));
  const boardError = boardReadError(board);
  const historyError = boardReadError(historyBoard);
  const connection = queueConnectionState(online, {
    isSuccess: board.data !== undefined && !boardError,
    isPending: board.isPending,
    isFetching: board.isFetching,
  }, live);
  const pager: QueuePager = {
    index, size: available.length, disabled: pending,
    previous: index > 0 ? () => select(available[index - 1].key) : undefined,
    next: index + 1 < available.length ? () => select(available[index + 1].key) : undefined,
  };
  const historyRows = history.filter(({ repo }) => projectMatches(repo.repository_key));
  const answerProjects = [...new Map(history.map(({ repo }) => [
    repo.repository_key, { key: repo.repository_key, label: repo.project },
  ])).values()].sort((a, b) => a.label.localeCompare(b.label));
  const displayedProjects: (QueueProject & { count?: number })[] = tab === "answers" ? answerProjects
    : attention.projects.filter((row) => row[tab] || (tab === "waiting" && row.outside))
      .sort((a, b) => b[tab] - a[tab] || a.label.localeCompare(b.label)).map((row) => ({ ...row, count: row[tab] || undefined }));
  if (project && !displayedProjects.some((row) => row.key === project.key)) {
    displayedProjects.push({ ...project, count: undefined });
  }
  const currentGoal = card?.kind === "question" || card?.kind === "wait"
    ? goalLabels.get(`${card.repo.repository_key}/${card.item.deliverable}`) : undefined;
  const lastAnswer = projection.answers.find(({ key }) => key === lastAnswerKey);
  const today = board.data?.ownerTimezone
    ? queueToday(board.data.repositories, Date.now(), board.data.ownerTimezone) : null;

  async function act(label: string, run: () => Promise<unknown>) {
    if (!online || busy.current) return;
    busy.current = true;
    setPending(true);
    setError(undefined);
    try {
      await run();
    } catch (failure) {
      setError(`${label} failed. ${errorText(failure)}`);
    } finally {
      busy.current = false;
      setPending(false);
    }
  }

  function checkIn(row: QueueOutside, later: boolean) {
    const target = scopedTarget(row.repo, row.item);
    if (!target) return;
    void act(later ? "Scheduling the check-in" : "Recording the follow-up", async () => {
      try {
        await cache.cancelQueries({ queryKey: [...boardKey(host.id), "list"] });
        const { item } = await updateOutside({ ...target, revision: row.item.updated_at, kind: "outside-check-in",
          questionId: row.wait.question_id, checkInAt: row.wait.next_check_in_at, later });
        updateBoardItem(cache, host.id, item);
      } finally {
        refreshBoardLists(cache, host.id);
      }
    });
  }

  function select(key?: string) {
    if (busy.current) return;
    setError(undefined);
    setApproved(undefined);
    setSelected(key ?? "");
  }

  function skip(key: string) {
    if (busy.current) return;
    select(available[index + 1]?.key ?? available[0]?.key);
    setSkipped((current) => new Set([...current, key]));
  }

  function switchTab(next: QueueTab) {
    if (busy.current || tab === next) return;
    select();
    setProject(null);
    setTab(next);
  }

  function filter(next: QueueProject | null) {
    if (busy.current) return;
    select();
    setProject(next);
  }

  function approve(card: MergeApprovalCard) {
    void act("Approving the merge", async () => {
      setApproved(undefined);
      try {
        await approveMerge({ ...card.approval, confirmed: true });
        setApproved(card);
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
    if (!signature || directory.submissionStatus(target) || directory.submissionBlock(target)) return;
    void act("Sending the answer", async () => {
      const stillVisible = () => directory.snapshot().cards.some(({ key, form }) =>
        key === target.key && form?.signature === signature);
      let attempt: ReturnType<typeof directory.beginSubmission>;
      const result = await submitLiveQuestion(agents, target, answers, stillVisible, () => {
        attempt = directory.beginSubmission(target);
        return Boolean(attempt);
      });
      if (result === "changed" && mounted.current && stillVisible()) directory.hide(target.key, signature);
      if (!attempt || (result !== "waiting" && result !== "unconfirmed")) return;
      const waiting = directory.finishSubmission(attempt, result);
      if (!waiting || !mounted.current) return;
      const submitted = attempt;
      const timerKey = submitted.key;
      const timer = setTimeout(async () => {
        if (checkTimers.current.get(timerKey) !== timer) return;
        if (!directory.isWaiting(submitted)) {
          checkTimers.current.delete(timerKey);
          return;
        }
        const outcome = await checkLiveDispatch(agents, target);
        if (checkTimers.current.get(timerKey) !== timer) return;
        checkTimers.current.delete(timerKey);
        if (!directory.isWaiting(submitted)) return;
        if (outcome === "gone") directory.hide(target.key, signature);
        directory.markUnconfirmed(submitted);
      }, liveVerificationDelayMs);
      checkTimers.current.set(timerKey, timer);
    });
  }

  const activeProject = card && queueProjectFor(card, attention.projectForCard);
  const chips = <>
    <QueueCountControl label="All projects" count={tab === "answers" ? undefined : attention[tab]} selected={!project}
      disabled={pending} press={() => filter(null)} />
    {displayedProjects.map((row) => <QueueCountControl key={row.key} label={row.label} count={row.count}
      projectKey={row.key} selected={project?.key === row.key} disabled={pending} press={() => filter(row)} />)}
  </>;
  return <View style={{ width: "100%" }} onLayout={({ nativeEvent }) => setWidth(nativeEvent.layout.width)}>
    <QueueLayout compact={compact}>
      <View style={styles.split}>
        <Copy heading="page">Queue</Copy>
        <View style={styles.row}>
          <Button label="Projects" quiet press={() => openScreen({ screenId })} />
          <Button label={board.isFetching || approvals.isFetching ? "Refreshing…" : "Refresh"}
            quiet disabled={!online || board.isFetching || approvals.isFetching || pending} press={() => {
              setError(undefined);
              void board.refetch();
              if (tab === "answers") void historyBoard.refetch();
              void goals.refetch();
              void cache.invalidateQueries({ queryKey: [...boardKey(host.id), "preview"] });
              directory.refresh();
              void approvals.refetch();
            }} />
        </View>
      </View>
      {!online && <View accessibilityLiveRegion="polite">
        <Copy tone="warning">This host is offline. Reconnect to act on Queue items.</Copy>
      </View>}
      <View style={styles.row}>
        <QueueCountControl label="Waiting on you" count={attention.waiting} selected={tab === "waiting"}
          disabled={pending} press={() => switchTab("waiting")} />
        <QueueCountControl label="Answers" selected={tab === "answers"}
          disabled={pending} press={() => switchTab("answers")} />
        <QueueCountControl label="Later" count={attention.later} selected={tab === "later"}
          disabled={pending} press={() => switchTab("later")} />
      </View>
      {displayedProjects.length > 0 && (compact
        ? <ScrollView horizontal keyboardShouldPersistTaps="handled" contentContainerStyle={{ gap: 6, paddingVertical: 2 }}>{chips}</ScrollView>
        : <View style={styles.row}>{chips}</View>)}
      {online && boardError && <Copy tone="warning">{errorText(boardError)}</Copy>}
      <BoardReadWarnings projects={(tab === "answers" ? historyBoard.data ?? board.data : board.data)?.unavailableProjects} />
      {tab === "waiting" && online && boardReadError(goals) &&
        <Copy tone="warning">Completed work could not be loaded.</Copy>}
      {tab === "waiting" && <BoardReadWarnings projects={goals.data?.unavailableProjects?.filter(({ repositoryKey }) =>
        !board.data?.unavailableProjects?.some((project) => project.repositoryKey === repositoryKey))} />}
      {online && live.error && <Copy tone="warning">{errorText(live.error)}</Copy>}
      {online && (boardReadError(approvals) || approvals.data?.unavailable) && <Copy tone="warning">Some merge approvals could not be verified.</Copy>}
      {approved && <View accessibilityLiveRegion="polite">
        <Copy tone="success">Merge approved for <BoardLinks text={approved.item.title} target={itemFileTarget(approved.item)} /></Copy>
        <Disclosure label="Review receipt">
          <Copy>{approved.approval.repository} #{approved.approval.number}</Copy>
          <Copy>Commit {approved.approval.head}</Copy>
        </Disclosure>
      </View>}
      {error && <View accessibilityLiveRegion="polite"><Copy tone="warning">{error}</Copy></View>}
      {pending && <View accessibilityLiveRegion="polite"><Copy tone="muted">Saving…</Copy></View>}
      {tab === "waiting" && lastAnswer && <View accessibilityLiveRegion="polite"><AnswerStatus row={lastAnswer} /></View>}
      {tab === "answers" ? <>
        {online && historyError && <Copy tone="warning">{errorText(historyError)}</Copy>}
        {online && historyBoard.isPending && <Copy tone="muted">Loading answers…</Copy>}
        {!online && !historyBoard.data && <Copy tone="muted">Reconnect to load answers.</Copy>}
        {historyBoard.data && !historyError && !historyRows.length && <Copy tone="muted">No answers or closed questions</Copy>}
        {historyRows.slice(0, historyLimit).map((row) => {
          const files = itemFileTarget(row.item);
          return <Card key={row.key} muted>
            <QuestionSummary question={row.question} itemTitle={row.item.title} target={files} />
            <Copy tone="muted">for <BoardLinks text={row.item.title} target={files} /> · {row.repo.project}</Copy>
            {row.question.answer && <Copy>
              {row.question.answer.other && "Other: "}
              <BoardLinks text={row.question.answer.text} target={files} />
            </Copy>}
            {row.question.answer?.note && <Copy><BoardLinks text={row.question.answer.note} target={files} /></Copy>}
            {row.question.resolution && <Copy tone="muted">
              <BoardLinks text={row.question.resolution.note} target={files} />
            </Copy>}
            <QuestionDetails question={row.question} target={files} />
            {"delivery" in row && <AnswerStatus row={row} />}
          </Card>;
        })}
        {historyRows.length > historyLimit && <Button label="Show more" quiet press={() => setHistoryLimit(historyLimit + 10)} />}
      </> : tab === "later" ? (laterRows.length
        ? laterRows.map((row) => <LaterRow key={row.key} row={row} theme={theme} />)
        : <QueueEmpty connection={connection} label="Nothing scheduled for later" />)
        : card && activeProject ? <QueueBody compact={compact} index={<QueueIndex compact={compact} cards={available}
          projectForCard={attention.projectForCard} selected={card.key} disabled={pending} select={select} />}>
          {card.kind === "merge-approval" ? <ApproveMergeCard key={`${card.key}/${card.approval.revision}/${card.approval.approver}`}
            card={card} project={activeProject} pager={pager} busy={pending} approve={() => approve(card)} skip={() => skip(card.key)} />
            : card.kind === "live" ? <LiveQuestionCard key={card.key} card={card} project={activeProject} pager={pager} busy={pending} compact={compact}
              status={directory.submissionStatus(card)}
              submissionBlock={card.form ? directory.submissionBlock(card) : undefined}
              answer={(answers) => answerLive(card, answers)}
              skip={() => skip(card.key)} openChat={navigation ? () => openLiveChat(navigation, card) : undefined} />
              : <CurrentCard key={card.key} card={card} project={activeProject} pager={pager} goal={currentGoal}
                host={host} desktop={layout.platform === "web"} compact={compact} navigation={navigation}
                busy={pending} readOnly={!online} act={act} skip={() => skip(card.key)} answering={() => setLastAnswerKey(card.key)} />}
        </QueueBody> : requested ? <Card>
          <Copy heading="section">{!online ? "Reconnect to check this approval"
            : board.isFetching || approvals.isFetching ? "Checking this approval…"
            : "This approval is unavailable"}</Copy>
          <Button label="Show all requests" quiet press={() => select()} />
        </Card> : outsideDue.length || filteredReviews.length ? null : <QueueEmpty connection={connection}
          label={skippedCount ? "You’ve reached the end of Queue" : projection.checking.some(({ repo }) => projectMatches(repo.repository_key))
            ? "No decisions ready while agents check these questions" : "Nothing needs you"} />}
      {tab === "waiting" && outsideDue.length > 0 && <View style={styles.stack}>
        <Copy heading="section">Outside check-ins</Copy>
        {outsideDue.map((row) => <OutsideRow key={row.key} row={row} compact={compact} due
          disabled={pending || !online} act={row.repo.projectId ? (later) => checkIn(row, later) : undefined} />)}
      </View>}
      {tab === "waiting" && filteredReviews.length > 0 && <QueueDisclosure
        label={`Review completed work (${filteredReviews.length})`} expanded={showReviews}
        press={() => setShowReviews(!showReviews)}>
        {filteredReviews.map(({ repo, goal }) => <Card key={`${repo.repository_key}/${goal.id}`}>
          <Copy heading="item">{goal.title}</Copy>
          <Copy tone="muted">{repo.project}</Copy>
          <Button label="Review outcome" disabled={pending} press={() =>
            openScreen({ screenId: goalScreenId, params: { repositoryKey: repo.repository_key, goalId: goal.id } })} />
        </Card>)}
      </QueueDisclosure>}
      {tab === "waiting" && skippedCount > 0 && <View style={styles.row}>
        <Button label={`Revisit skipped (${skippedCount})`} quiet disabled={pending}
          press={() => { select(); setSkipped(new Set()); }} />
      </View>}
      {tab === "waiting" && outsideUpcoming.length > 0 && <QueueDisclosure label={`Waiting on others (${outsideUpcoming.length})`}
        expanded={showOutside} press={() => setShowOutside(!showOutside)}>
        {outsideUpcoming.map((row) => <OutsideRow key={row.key} row={row} compact={compact} />)}
      </QueueDisclosure>}
      {tab === "waiting" && projection.checking.some(({ repo }) => projectMatches(repo.repository_key)) && <QueueDisclosure
        label="Being checked" expanded={showChecking} press={() => setShowChecking(!showChecking)}>
        {projection.checking.filter(({ repo }) => projectMatches(repo.repository_key)).map(({ key, repo, item, question }) => <Card key={key} muted>
          <QuestionSummary question={question} itemTitle={item.title} target={itemFileTarget(item)} />
          <Copy tone="muted">for <BoardLinks text={item.title} target={itemFileTarget(item)} /> · {repo.project}</Copy>
        </Card>)}
      </QueueDisclosure>}
      {today ? <Copy tone="muted">{today.answered} answered today · {today.shipped} shipped today</Copy>
        : board.data && <Copy tone="warning">Check the board owner time zone to see today’s totals.</Copy>}
      <View style={styles.row}>
        <Button label="Goals" quiet press={() => openScreen({ screenId: goalScreenId })} />
      </View>
    </QueueLayout>
  </View>;
}

function QueueEmpty({ connection, label }: { connection: ReturnType<typeof queueConnectionState>; label: string }) {
  if (connection === "ready") return <Card><Copy heading="section">{label}</Copy></Card>;
  return connection === "loading" ? <Copy tone="muted">Loading Queue…</Copy> : null;
}

function OutsideRow({ row, compact, due, act, disabled }: {
  row: QueueOutside; compact: boolean; due?: boolean; act?: (later: boolean) => void; disabled?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const { item, question, project, wait } = row;
  const target = itemFileTarget(item);
  const content = ownerRequestCopy(wait.reason, "Outside reply needed");
  const next = new Date(wait.next_check_in_at).toLocaleString(undefined, {
    weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  });
  return <Card muted>
    <View style={compact ? styles.stack : { flexDirection: "row", alignItems: "center", gap: 16 }}>
      <View style={compact ? styles.stack : { flex: 2, minWidth: 0, gap: 4 }}>
        <ProjectLabel project={project} />
        {question ? <QuestionSummary question={question} target={target} />
          : <Copy heading="item"><BoardLinks text={content.headline} target={target} /></Copy>}
      </View>
      <View style={compact ? styles.stack : { flex: 1, minWidth: 0, gap: 4 }}>
        <Copy>{due ? `Follow up with ${wait.person}` : wait.person}</Copy>
        <Copy tone={due ? "warning" : "muted"}>{due ? `Overdue since ${next}` : `Due ${next}`}</Copy>
      </View>
    </View>
    {act && <View style={styles.row}>
      <Button label="Followed up" disabled={disabled} press={() => act(false)} />
      <Button label="Later" accessibilityLabel="Later, postpone check-in for one day" quiet
        disabled={disabled} press={() => act(true)} />
    </View>}
    {question ? <>
      <QuestionBlocks text={question.blocks} target={target} />
      <QuestionDetails question={question} target={target} />
    </> : <QueueDisclosure label="Wait details" expanded={expanded} press={() => setExpanded(!expanded)}>
      <Copy tone="muted"><BoardLinks text={item.title} target={target} /></Copy>
      {content.details && <Copy><BoardLinks text={content.details} target={target} /></Copy>}
      <OutsideAnswers answers={item.outside_answers} target={target} />
    </QueueDisclosure>}
  </Card>;
}

function AnswerStatus({ row }: { row: QueueAnswer }) {
  return <View style={styles.row}>
    <Copy tone={row.tone}>{row.delivery}</Copy>
    {row.shipped && <Copy tone="success">Shipped</Copy>}
  </View>;
}

function AskingAgent({ agentId, fallbackRole, title, since }: {
  agentId: string; fallbackRole?: string | null; title?: string; since: string;
}) {
  const name = useAgent(agentId, (agent) => agent.title);
  const role = useAgent(agentId, (agent) => agent.labels.role);
  return <Copy tone="muted">{readableAgentName(title || name, agentId, role || fallbackRole || "Board agent")} · {age(since)}</Copy>;
}

function CurrentCard({ card, project, pager, goal, host, desktop, compact, navigation, busy, readOnly, act, skip, answering }: {
  card: QueueCard;
  project: QueueProject;
  pager: QueuePager;
  goal?: { title: string; goalId: string; repositoryKey: string; unlocks?: string };
  host: PluginScreenProps["host"];
  desktop: boolean;
  compact: boolean;
  navigation: PluginScreenProps["navigation"];
  busy: boolean;
  readOnly: boolean;
  act: (label: string, run: () => Promise<unknown>) => Promise<void>;
  skip: () => void;
  answering: () => void;
}) {
  const { item } = card;
  const hostId = host.id;
  const question = card.kind === "question" ? card.question : null;
  const plainWait = card.kind === "wait" && !card.wait.pr_number ? card.wait : null;
  const designReview = linkedDesignReview(question?.id ?? null, item.owner_wait);
  const target = scopedTarget(card.repo, item);
  const files = itemFileTarget(item);
  const actionTarget = target && { ...target, revision: item.updated_at };
  const [draft, setDraft] = useState("");
  const [writingOther, setWritingOther] = useState(false);
  const [noting, setNoting] = useState<number | null>(null);
  const [scheduling, setScheduling] = useState(false);
  const [date, setDate] = useState("");
  const [inputFocused, setInputFocused] = useState(false);
  const [showBackground, setShowBackground] = useState(false);
  const preview = usePreview(!readOnly && actionTarget && question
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
  const locked = busy || readOnly;
  const accept = !!(actionTarget && question && recipients) && !locked && !scheduling;
  const canSend = accept && !!draft.trim();
  const scope = useActionScope(queueActionScope, { active: desktop && accept && !inputFocused });
  const agentId = question?.asked_by ?? item.owner;
  const doneBlocked = card.kind === "wait" && item.questions.some(({ answer, state, derived }) =>
    !answer && (state === "with_owner" || derived?.scheduled));
  const waitingOutside = Boolean(item.waiting_on_others?.length);
  const since = card.kind === "question" ? card.since : activeSince(card.wait.since, card.wait.derived?.activation_at);
  const linked = question?.id === item.owner_wait?.question_id ? item.owner_wait : null;
  const otherWait = Boolean(question && item.owner_wait?.question_id && !linked);
  const check = question?.agent_check;
  const { headline, parts, details } = queueRequestCopy(card);
  const about = deliverableAbout(item);
  const why = question?.blocks ? ownerRequestCopy(question.blocks, "") : null;
  const context = [...new Set([details, linked?.reason, why?.details, otherWait ? undefined : item.next, check?.note])]
    .filter((text): text is string => Boolean(text && text !== headline && !parts.includes(text)));
  const notBefore = date.trim();
  const validDate = boardNotBefore.safeParse(notBefore).success;

  function answer(text: string, other?: true, note?: string) {
    if (!accept || !actionTarget || !recipients || !question || !text.trim()) return;
    void act("Sending the answer", () => {
      answering();
      return delivery.mutateAsync({ ...actionTarget, kind: "answer", questionId: question.id,
        text, other, note, confirmedRecipients: recipients });
    });
  }

  function sendDraft() {
    answer(draft, question?.choices.length ? true : undefined);
  }

  function choose(index: number) {
    if (!question || !accept) return;
    if (!choiceNeedsNote(question, index, item.owner_wait)) return answer(question.choices[index]);
    setWritingOther(false);
    setInputFocused(false);
    setNoting(index);
  }

  function saveLater() {
    if (!actionTarget || !validDate || locked) return;
    const input = card.kind === "question"
      ? { ...actionTarget, kind: "defer-question" as const, questionId: card.question.id, notBefore }
      : { ...actionTarget, kind: "defer-wait" as const, waitSince: card.wait.since, notBefore };
    void act("Scheduling the request", () => action.mutateAsync(input));
  }

  function markDone() {
    if (!actionTarget || card.kind !== "wait" || locked) return;
    void act("Marking the deliverable done", () => action.mutateAsync({ ...actionTarget, kind: "done", waitSince: card.wait.since }));
  }

  function reviewDesign() {
    if (!designReview || locked || !navigation?.openBrowser) return;
    void act("Opening the design review", async () => openDesignReview(navigation, designReview, hostId));
  }

  return <Card>
    <Copy heading="section"><BoardLinks text={headline} target={files} /></Copy>
    {!repeatsBoardText(headline, item.title) &&
      <Copy tone="muted">for <BoardLinks text={item.title} target={files} /></Copy>}
    <QueueCardHeader project={project} pager={pager}>
      {agentId ? <AskingAgent agentId={agentId} title={primary?.title} since={since}
        fallbackRole={agentId === item.owner ? item.role : null} />
        : <Copy tone="muted">{item.role ? `${item.role} · ` : ""}{age(since)}</Copy>}
    </QueueCardHeader>
    <RequestPoints parts={parts} target={files} />
    {about.length > 0 && <View style={styles.stack}>
      <Copy heading="item">About</Copy>
      {about.map((point, index) => <Copy key={index}><BoardLinks text={point} target={files} /></Copy>)}
    </View>}
    {why?.headline && <Copy tone="muted">Why · <BoardLinks text={why.headline} target={files} /></Copy>}
    {goal?.unlocks && <Copy tone="muted">{goal.unlocks}</Copy>}
    {(question?.discussion_started_at || check) && <View style={styles.row}>
      {question?.discussion_started_at && <Chip tone="warning">Discussing with orchestrator</Chip>}
      {check && <Chip tone={check.state === "confirmed" ? "success" : "warning"}>{checkOutcome[check.state]}</Chip>}
    </View>}
    {item.owner_wait?.design_preview_status && question?.id === item.owner_wait.question_id &&
      <Copy tone="warning">{item.owner_wait.design_preview_status}</Copy>}
    {designReview && !navigation?.openBrowser &&
      <Copy tone="warning">Workspace browser is unavailable on this platform.</Copy>}
    {!target && <Copy tone="warning">Open this project in its Paseo workspace to act on this card.</Copy>}
    {(doneBlocked || waitingOutside) && card.kind === "wait" &&
      <Copy tone="muted">This deliverable still has open waits. Skip this wait to keep working through Queue.</Copy>}
    {question && !scheduling && <>
      {question.choices.slice(0, choiceActions.length).map((_, index) => <ChoiceBinding key={index}
        id={choiceActions[index]} scope={scope} enabled={desktop && accept && !inputFocused} answer={() => choose(index)} />)}
      {!readOnly && (target && preview.isError ? <Copy tone="warning">{errorText(preview.error)}</Copy>
        : target && !recipients && <Copy tone="muted">Checking recipient…</Copy>)}
      <QueueChoices choices={question.choices} details={question.choice_details} target={files} disabled={!accept}
        selected={noting === null ? undefined : question.choices[noting]} answer={choose} />
      {noting !== null && <ChoiceNote key={noting} choice={question.choices[noting]} disabled={!accept}
        submit={(note) => answer(question.choices[noting], undefined, note)} focus={setInputFocused}
        cancel={() => { setNoting(null); setInputFocused(false); }} />}
      {question.free_text_allowed && question.choices.length > 0 && <Button label="Other…" quiet
        selected={writingOther} disabled={!accept} press={() => {
          setNoting(null);
          setInputFocused(false);
          setWritingOther(!writingOther);
        }} />}
      {question.free_text_allowed && (writingOther || !question.choices.length) && <View style={styles.stack}>
        <Input label={writingOther ? "Other answer" : "Your answer"} value={draft}
          change={setDraft} focus={setInputFocused} disabled={!accept} submit={canSend ? sendDraft : undefined} />
        <View style={styles.row}>
          <Button label="Send answer" primary disabled={!canSend} press={sendDraft} />
          <SubmitHint compact={compact} />
        </View>
      </View>}
    </>}
    {plainWait && target && <OwnerWaitActions key={plainWait.since} item={item} target={target}
      waitSince={plainWait.since} disabled={locked} run={(run) => act("Updating the owner wait", run)} />}
    {scheduling ? <View style={styles.stack}>
      <Copy tone="muted">Use the project’s owner time zone. A date alone starts at midnight.</Copy>
      <Input label="Not before" placeholder="YYYY-MM-DD or YYYY-MM-DDTHH:MM"
        value={date} change={setDate} disabled={locked} singleLine />
      <View style={styles.row}>
        <Button label="Schedule" primary disabled={locked || !validDate || !target} press={saveLater} />
        <Button label="Cancel" disabled={busy} press={() => { setScheduling(false); setInputFocused(false); }} />
      </View>
    </View> : <View style={styles.row}>
      {card.kind === "wait" && !plainWait && <Button label="Done" primary disabled={locked || !target || doneBlocked || waitingOutside} press={markDone} />}
      {!plainWait && <Button label="Later" quiet disabled={locked || !target} press={() => setScheduling(true)} />}
      {designReview && <Button label="Review design" disabled={locked || !navigation?.openBrowser} press={reviewDesign} />}
      {target && question && <QuestionDiscussion target={target} item={item} question={question}
        host={host} navigation={navigation} disabled={locked} />}
      <ChatButton target={agentId ? target : null} quiet disabled={locked}
        destination={question ? { kind: "asker", questionId: question.id } : { kind: "owner" }} />
      <Button label="Skip" quiet disabled={busy} press={skip} />
    </View>}
    {(context.length > 0 || goal || question || !!item.outside_answers?.length) &&
      <QueueDisclosure label="Background" expanded={showBackground} press={() => setShowBackground(!showBackground)}>
        {context.map((text) => <Copy key={text}><BoardLinks text={text} target={files} /></Copy>)}
        {goal && <Copy tone="muted">Goal · <BoardLinks text={goal.title}
          target={{ scope: globalQueueScope, goalId: goal.goalId, repositoryKey: goal.repositoryKey }} /></Copy>}
        {question ? <QuestionDetails question={question} target={files} />
          : <OutsideAnswers answers={item.outside_answers} target={files} />}
      </QueueDisclosure>}
  </Card>;
}

function ChoiceBinding({ id, scope, enabled, answer }: {
  id: string; scope: ReturnType<typeof useActionScope>; enabled: boolean; answer: () => void;
}) {
  useActionHandler(id, answer, { scope, enabled });
  return null;
}
