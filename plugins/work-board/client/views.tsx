import { useMutationState } from "@tanstack/react-query";
import { useRpc } from "@getpaseo/plugin/client";
import { useState } from "react";
import { AgentName, useAgentName } from "./agent-name";
import { About, Disclosure, ProgressLine } from "./board-summary";
import { deliverableAbout, deliverableHistory, deliverableNextCopy, deliverableProgress, lifecycle } from "./deliverable-data";
import { ScrollView, Text, View } from "react-native";
import { boardShowRpc, type BoardGoal, type BoardItem, type BoardScope } from "../shared/board";
import type { WorkBoardVersions } from "../shared/versions";
import { ChatButton, ClaimControl, DeliveryStatus, Mockups, QuestionCard, QuestionThreads, useBoardActions } from "./actions";
import {
  activeSince, answerFeedback, hasCurrentWork, laterRows, ownerQuestions, ownerQuestionOrder, overdueThreads,
  overviewAnswerMutationKey, projectItems, questionKey, questionThreads, recentlyDone,
  urgentItemOrder, visibleOwnerWait,
} from "./view-data";
import { boardKey, type Repository, type Target } from "./data";
import { useBoardQuery } from "./query";
import { boardRefreshMs } from "./scope";
import type { RefreshProject } from "./orchestrators";
import { age, Button, Card, Chip, Copy, styles, useAppearance, useColors } from "./ui";
import { BoardLinks, itemFileTarget } from "./board-links";
import { boardLinkLabels } from "../shared/board-links";
import { Later } from "./later";
import { ProjectWalkthrough } from "./walkthrough";
import { KitVersions, PaseoVersionNotice } from "./versions";
import { MirrorStatus } from "./mirror-status";

export const statusNames: Record<BoardItem["status"], string> = {
  planned: "Planned", in_progress: "In progress", in_review: "In review",
  waiting_on_owner: "Waiting on owner", blocked: "Blocked", done: "Done",
};

export function scopedTarget(repo: Pick<Repository, "projectId" | "repository_key">, item: BoardItem, scope?: BoardScope): Target | null {
  const resolved = scope ?? (repo.projectId ? { kind: "global" } as const : null);
  return resolved ? { scope: resolved, repositoryKey: repo.repository_key, deliverable: item.deliverable } : null;
}

export function statusLabel(item: BoardItem) {
  if (item.superseded) return "Superseded";
  if (item.derived.answered_wait && !item.blockers.length) return "Answered, agent to act";
  const wait = item.derived.wait_reasons?.[0];
  if (wait?.kind === "legacy") return statusNames.blocked;
  if (wait) return `Waiting on ${wait.subject}`;
  if (item.derived.needs_owner) return "Needs an owner";
  return item.status === "waiting_on_owner" && item.owner_wait?.derived?.scheduled ? "Later" : statusNames[item.status];
}

function StatusChips({ item }: { item: BoardItem }) {
  if (item.superseded) return <View style={styles.row}><Chip>Superseded</Chip></View>;
  const { derived } = item;
  const wait = visibleOwnerWait(item);
  return <View style={styles.row}>
    <Chip>{statusLabel(item)}</Chip>
    {derived.overdue && <Chip tone="warning">Overdue</Chip>}
    {wait && <Chip>Waiting {age(activeSince(wait.since, wait.derived?.activation_at))}</Chip>}
    {derived.stale && <Chip tone="warning">Stale</Chip>}
  </View>;
}

function Summary({ item, scope }: { item: BoardItem; scope?: BoardScope }) {
  const files = itemFileTarget(item, scope);
  const wait = visibleOwnerWait(item);
  const criteria = item.checklist.filter(({ kind }) => kind === "acceptance");
  const done = criteria.filter(({ status }) => status === "done").length;
  return <>
    <View style={styles.row}>
      {item.owner ? <AgentName id={item.owner} role={item.role} fallback="Deliverable owner" /> : <Copy tone="muted">No Lead assigned</Copy>}
      {criteria.length > 0 && <Copy tone="muted">{done}/{criteria.length} criteria</Copy>}
      <Copy tone="muted">Updated {age(item.updated_at)}</Copy>
    </View>
    {item.pr && <View style={styles.row}>
      <Chip>PR #{item.pr.number}</Chip>
      {item.pr.ci && <Chip>CI {item.pr.ci}</Chip>}
      {item.pr.review && <Chip>{item.pr.review}</Chip>}
    </View>}
    {wait && <Copy tone="muted">Waiting on {wait.for} · <BoardLinks text={wait.reason} target={files} /></Copy>}
    {item.next && <View style={styles.stack}>
      <Copy>Next · <BoardLinks text={item.next} target={files} /></Copy>
    </View>}
    {item.blockers.length > 0 && <View style={styles.stack}>
      {item.blockers.map((blocker, index) => <Copy key={index} tone="warning">
        Blocker · <BoardLinks text={blocker.text} target={files} /> · {blocker.severity} · {age(blocker.since)}
      </Copy>)}
    </View>}
    {item.jobs.map((job, index) => <Copy key={index} tone="muted">
      {job.label} · {job.kind} · {job.status}
    </Copy>)}
  </>;
}

function Assignee({ id }: { id: string }) {
  const name = useAgentName(id, null, "Assignee");
  return <Copy tone="muted">{name}</Copy>;
}

function Checklist({ item, target, highlight }: { item: BoardItem; target: Target | null; highlight?: string }) {
  const files = itemFileTarget(item, target?.scope);
  const colors = useColors();
  if (!item.checklist.length) return null;
  const done = item.checklist.filter(({ status }) => status === "done").length;
  return <View style={styles.section}>
    <Copy heading="section">Checklist · {done} of {item.checklist.length} done</Copy>
    <ProgressLine done={done} total={item.checklist.length} label="Checklist items done" />
    <View role="list" style={{ borderWidth: 1, borderColor: colors.border, borderRadius: 8 }}>
      {item.checklist.map((check, index) => {
        const mine = Boolean(highlight && check.assignee === highlight);
        return <View key={check.id} role="listitem" style={{ ...styles.stack, padding: 8,
          borderTopWidth: index ? 1 : 0, borderColor: colors.border,
          backgroundColor: mine ? colors.surface2 : colors.surface1 }}>
          <View style={styles.row}>
            <Chip tone={check.status === "done" ? "success" : check.status === "flagged" ? "warning" : "muted"}>
              {check.status === "done" ? "Done" : check.status === "flagged" ? "Flagged" : "Open"}
            </Chip>
            <Copy tone="muted">{check.kind === "acceptance" ? "Acceptance criterion" : check.kind}</Copy>
            {mine && <Chip>Your item</Chip>}
          </View>
          <Copy heading="item"><BoardLinks text={check.text} target={files} /></Copy>
          {check.note && <Copy><BoardLinks text={check.note} target={files} /></Copy>}
          {check.assignee && <View style={styles.row}>
            <Assignee id={check.assignee} />
            <ChatButton target={target} destination={{ kind: "checklist", checkId: check.id }}
              label="Open assignee chat" />
          </View>}
        </View>;
      })}
    </View>
  </View>;
}

function ActivityRow({ event, item, scope, now, heading, projectOwner }: {
  event: BoardItem["activity"][number]; item: BoardItem; scope?: BoardScope; now: number;
  heading?: string; projectOwner?: string;
}) {
  const author = useAgentName(event.agent, event.agent === item.owner ? item.role : null, "Board agent", projectOwner);
  const files = itemFileTarget(item, scope);
  return <View style={styles.stack}>
    {heading ? <Copy heading="item">{heading}</Copy> : <Copy><BoardLinks text={event.text} target={files} /></Copy>}
    <Copy tone="muted">{event.agent ? `${author} · ` : ""}{age(event.at, now)}</Copy>
    {heading && <Disclosure label="Activity evidence"><Copy><BoardLinks text={event.text} target={files} /></Copy></Disclosure>}
  </View>;
}

function Activity({ item, scope, now, projectOwner }: { item: BoardItem; scope?: BoardScope; now: number; projectOwner?: string }) {
  const { featured, heading, entries } = deliverableHistory(deliverableProgress(item));
  if (!featured) return null;
  const days = new Map<string, typeof entries>();
  for (const event of entries) {
    const day = new Date(event.at).toLocaleDateString();
    days.set(day, [...(days.get(day) ?? []), event]);
  }
  return <View style={styles.section}>
    <Copy heading="section">Activity</Copy>
    <ActivityRow event={featured} item={item} scope={scope} now={now} heading={heading} projectOwner={projectOwner} />
    {entries.length > 0 && <Disclosure label={`Earlier activity · ${entries.length}`}>
      {[...days].map(([day, events]) => <View key={day} style={styles.section}>
        <Copy heading="item">{day}</Copy>
        {events.map((event) => <ActivityRow key={JSON.stringify([event.at, event.agent, event.text])}
          event={event} item={item} scope={scope} now={now} projectOwner={projectOwner} />)}
      </View>)}
    </Disclosure>}
  </View>;
}

function canClaim(item: BoardItem) {
  return item.status !== "done" && (!visibleOwnerWait(item) || item.derived.waiting_on_you)
    && (item.derived.waiting_on_you || item.derived.stale || item.blockers.length > 0 || item.status === "blocked");
}

function ItemCard({ item, target, now, openProject, showQuestions, muted, projectOwner }: {
  item: BoardItem; target: Target | null; openProject?: () => void; showQuestions?: boolean; muted?: boolean;
  now: number; projectOwner?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const files = itemFileTarget(item, target?.scope);
  return <Card stale={item.derived.stale} muted={muted || item.derived.attention_suppressed}>
    {openProject && <Copy tone="muted">{item.project}</Copy>}
    <StatusChips item={item} />
    <Copy heading="item"><BoardLinks text={item.title} target={files} /></Copy>
    <Summary item={item} scope={target?.scope} />
    {showQuestions ? <QuestionThreads item={item} target={target} now={now} />
      : item.derived.open_question_count > 0 && <Copy tone="muted">
      {item.derived.open_question_count} open {item.derived.open_question_count === 1 ? "question" : "questions"}
    </Copy>}
    <ClaimControl item={item} target={target} canClaim={canClaim(item)} />
    {showQuestions && <Mockups item={item} target={target} />}
    <View style={styles.row}>
      {openProject && <Button label="Open project board" press={openProject} />}
      {showQuestions && <Button label={expanded ? "Hide details" : "Deliverable details"}
        selected={expanded} press={() => setExpanded(!expanded)} />}
      <ChatButton target={target} destination={{ kind: "owner" }} />
    </View>
    {expanded && <>
      {item.goal && <Copy><BoardLinks text={item.goal} target={files} /></Copy>}
      <Checklist item={item} target={target} />
      <Activity item={item} scope={target?.scope} now={now} projectOwner={projectOwner} />
    </>}
  </Card>;
}

export function DeliverableView({ repo, item, scope, now, highlight, goal, openGoal, successor }: {
  repo: Pick<Repository, "projectId" | "repository_key" | "project" | "project_owner">; item: BoardItem; scope?: BoardScope; now: number;
  highlight?: string; goal?: BoardGoal; openGoal?: (stepId?: string) => void;
  successor?: { title: string; open: () => void };
}) {
  const target = scopedTarget(repo, item, scope);
  const files = itemFileTarget(item, scope);
  const { theme, layout } = useAppearance();
  const colors = theme.colors;
  const [width, setWidth] = useState(0);
  const [showReplacementQuestion, setShowReplacementQuestion] = useState(false);
  const progress = deliverableProgress(item);
  const waits = item.derived.wait_reasons ?? [];
  const owner = useAgentName(item.owner, item.role, item.owner ? "Deliverable owner" : "Unassigned", repo.project_owner);
  const about = deliverableAbout(item);
  const next = item.next !== progress.reason?.text ? deliverableNextCopy(item) : undefined;
  const compact = layout.compact || width < 500;
  const lifecycleTone = progress.attention === "Blocked" ? "danger"
    : item.superseded || progress.attention === "Answered, agent to act" ? "muted"
    : progress.attention ? "warning" : progress.stage === "Approved" || progress.stage === "Done" ? "success" : "muted";
  const stageLabel = progress.attention && progress.stage ? `${progress.stage} · ${progress.label}` : progress.label;
  const threads = questionThreads(item.questions);
  const answeredAt = progress.attention === "Answered, agent to act"
    ? item.questions.find(({ id }) => id === item.derived.answered_wait)?.answer?.at : undefined;
  const questionId = item.superseded?.target_kind === "question" ? item.superseded.target : undefined;
  const replacementQuestion = item.questions.find(({ id }) => id === questionId);
  const open = threads.filter((thread) => {
    const latest = thread.at(-1)!;
    return !latest.resolution;
  });
  const history = threads.filter((thread) => !open.includes(thread));
  const remainingBlockers = item.blockers.filter((block) => block !== progress.reason);
  const linked = goal?.deliverables.some(({ repository_key, deliverable: slug }) =>
    repository_key === item.repository_key && slug === item.deliverable)
    ? goal.steps.filter(({ deliverable }) => deliverable === item.deliverable) : [];
  return <>
    <View style={styles.stack} onLayout={({ nativeEvent }) => setWidth(nativeEvent.layout.width)}>
      <Copy tone="muted">{repo.project}</Copy>
      <Copy heading="page"><BoardLinks text={item.title} target={files} /></Copy>
      {progress.reason && <Card highlighted={!item.superseded} muted={Boolean(item.superseded)}>
        <Copy heading="item">{"person" in progress.reason ? `Waiting on ${progress.reason.person}`
          : item.superseded ? "Why it was superseded"
          : progress.attention === "Answered, agent to act" ? "Answered request" : "Blocker"}</Copy>
        <Copy><BoardLinks text={progress.reason.text} target={files} /></Copy>
        {item.superseded && <Copy tone="muted">
          Replaced by {successor ? <Text accessibilityRole="link" onPress={successor.open}
            style={{ color: colors.foreground, textDecorationLine: "underline" }}>{boardLinkLabels(successor.title)}</Text>
            : replacementQuestion ? <Text accessibilityRole="link" accessibilityState={{ expanded: showReplacementQuestion }}
              onPress={() => setShowReplacementQuestion(!showReplacementQuestion)}
              style={{ color: colors.foreground, textDecorationLine: "underline" }}>
              {boardLinkLabels(replacementQuestion.headline || replacementQuestion.text)}
            </Text> : item.superseded.target}
        </Copy>}
        {showReplacementQuestion && replacementQuestion &&
          <QuestionCard item={item} question={replacementQuestion} target={target} now={now} />}
        {answeredAt ? <Copy tone="muted">Answered {age(answeredAt, now)}</Copy>
          : <Copy tone="muted">Since {new Date(progress.reason.since).toLocaleString(undefined, {
          month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
        })}</Copy>}
      </Card>}
      <Copy tone={item.derived.needs_owner ? "warning" : "muted"}>{item.derived.needs_owner ? "Needs an owner" : owner}</Copy>
      {waits.map(({ kind, subject, since, next_check_in_at: deadline }) => <Copy
        key={`${kind}/${subject}/${since}`} tone="muted">
        {waits.length > 1 ? `Next check for ${subject} ` : "Next check "}{new Date(deadline).toLocaleString(undefined, {
          month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
        })}
      </Copy>)}
      {compact || !progress.stage ? <View style={styles.row}><Chip tone={lifecycleTone}>{stageLabel}</Chip></View>
        : <View accessibilityLabel="Deliverable lifecycle" style={styles.row}>
          {lifecycle.map((stage) => stage === progress.stage
            ? <Chip tone={lifecycleTone} key={stage}>{stageLabel === "In progress" ? stage : stageLabel}</Chip>
            : <View key={stage} style={{ borderColor: colors.border, borderWidth: 1, borderRadius: 5, paddingHorizontal: 7, paddingVertical: 2 }}>
              <Copy tone="muted">{stage}</Copy>
            </View>)}
        </View>}
      <About points={about} title={item.title} target={files} />
      {openGoal && goal && (linked.length ? linked.map((step) => <Button key={step.id} quiet
        label={`Goal step · ${boardLinkLabels(step.text)}`} press={() => openGoal(step.id)} />)
        : !goal.implicit && <Button quiet label={`Goal · ${boardLinkLabels(goal.title)}`} press={() => openGoal()} />)}
      {item.owner && <View style={styles.row}><ChatButton target={target} destination={{ kind: "owner" }}
        label={`Open ${owner} chat`} /></View>}
    </View>
    {next && <View style={styles.stack}>
      {next.headline && <>
        <Copy heading="item">Next</Copy>
        <Copy><BoardLinks text={next.headline} target={files} /></Copy>
      </>}
      {next.details && <Disclosure label={next.headline ? "Next action details" : "Recorded next action"}>
        <Copy><BoardLinks text={next.details} target={files} /></Copy>
      </Disclosure>}
    </View>}
    {target && item.status !== "done" && item.next?.trim() &&
      <NextReview target={target} item={item} now={now} />}
    <Checklist item={item} target={target} highlight={highlight} />
    <Mockups item={item} target={target} />
    <ClaimControl item={item} target={target} canClaim={canClaim(item)} />
    <View style={styles.section}>
      <Copy heading="section">Board questions · {item.derived.open_question_count} open</Copy>
      {progress.attention === "Waiting on others" && !item.derived.open_question_count &&
        <Copy tone="muted">The outside reply is tracked separately.</Copy>}
      <QuestionThreads item={item} target={target} now={now} threads={open} />
      {history.length > 0 && <Disclosure label={`Question history · ${history.length}`}>
        <QuestionThreads item={item} target={target} now={now} threads={history} />
      </Disclosure>}
    </View>
    <Later rows={laterRows(item).map((row) => ({ ...row, target: files }))} theme={theme} />
    {(item.pr || item.jobs.length > 0 || remainingBlockers.length > 0) &&
      <Disclosure label="Technical details">
        {item.pr && <Copy>PR #{item.pr.number}{item.pr.ci ? ` · CI ${item.pr.ci}` : ""}
          {item.pr.review ? ` · Review ${item.pr.review}` : ""}</Copy>}
        {item.jobs.map((job, index) => <Copy key={index}>{job.label} · {job.kind} · {job.status}</Copy>)}
        {remainingBlockers.map((block, index) => <Copy key={index}>
          <BoardLinks text={block.text} target={files} /> · {block.severity} · {age(block.since, now)}
        </Copy>)}
      </Disclosure>}
    <Activity item={item} scope={scope} now={now} projectOwner={repo.project_owner} />
  </>;
}

function NextReview({ target, item, now }: { target: Target; item: BoardItem; now: number }) {
  const { host } = useBoardActions();
  const show = useRpc(boardShowRpc);
  const result = useBoardQuery(host.id, {
    queryKey: [...boardKey(host.id), "next-finding", target, item.updated_at],
    queryFn: () => show({ ...target, nextFinding: true }),
    refetchInterval: boardRefreshMs,
  });
  const finding = result.data?.item.updated_at === item.updated_at ? result.data.next_finding : undefined;
  if (!finding) return null;
  const question = item.questions.find(({ id }) => id === finding.question_id);
  const label = finding.code === "next_question_answered" ? "Next refers to an answered question"
    : finding.code === "next_already_released" ? `Next refers to a shipped release${finding.tag ? ` · ${finding.tag}` : ""}`
    : finding.code === "next_already_merged" ? `Next refers to work already merged${finding.integration_ref ? ` · ${finding.integration_ref}` : ""}`
    : `Next needs updating · last changed ${age(finding.next_updated_at, now)}`;
  const files = itemFileTarget(item, target.scope);
  return <View style={styles.stack}>
    <Copy tone="warning">{label}</Copy>
    {question?.answer && <Disclosure label={`Review answer to ${question.id}`}>
      <Copy><BoardLinks text={question.text} target={files} /></Copy>
      <Copy><BoardLinks text={question.answer.text} target={files} /></Copy>
    </Disclosure>}
  </View>;
}

function GroupTitle({ title, count }: { title: string; count: number }) {
  return <View style={styles.row}><Copy heading="section">{title}</Copy><Chip>{count}</Chip></View>;
}

const newest = (a: BoardItem, b: BoardItem) => Date.parse(b.updated_at) - Date.parse(a.updated_at);

export function ProjectView({ repo, scope, now, compact, refreshProject }: {
  repo: Repository; scope?: BoardScope; now: number; compact: boolean; refreshProject: RefreshProject;
}) {
  const colors = useColors();
  const { theme } = useAppearance();
  const { host, navigation } = useBoardActions();
  const lanes: BoardItem["status"][] = compact
    ? ["waiting_on_owner", "blocked", "in_review", "in_progress", "planned", "done"]
    : ["planned", "in_progress", "in_review", "waiting_on_owner", "blocked", "done"];
  const items = projectItems(repo.items).sort(newest);
  const title = <View style={styles.stack}>
    <View style={styles.split}>
      <Copy heading="page">{repo.project}</Copy>
      {/* Agent and PR context lives in the project dashboard (example-org/project-d). */}
      <Copy tone="muted">Agent and PR detail · Dev Insights → Projects</Copy>
    </View>
    <ProjectWalkthrough key={`${host.id}/${repo.repository_key}/${repo.projectId}`} host={host}
      navigation={navigation} repo={repo} refreshProject={refreshProject} compact={compact} />
    <Copy tone="muted">{items.length} {items.length === 1 ? "deliverable" : "deliverables"}
      {items.length ? ` · Updated ${age(items[0].updated_at)}` : ""}</Copy>
    <MirrorStatus hostId={host.id} repositoryKey={repo.repository_key} />
  </View>;
  const current = items.filter(hasCurrentWork);
  const groups = [...lanes, "other" as const].map((status) => {
    const rows = current.filter((item) => (item.owner_wait?.derived?.scheduled ? "other" : item.status) === status);
    if (status === "other" && !rows.length) return null;
    if (compact && !rows.length) return null;
    return <View key={status} style={[styles.section, !compact && {
      width: 290, backgroundColor: colors.surface0, borderColor: colors.border,
      borderLeftWidth: 1, paddingLeft: 12, paddingRight: 4,
    }]}>
      <GroupTitle title={status === "other" ? "Other work" : statusNames[status]} count={rows.length} />
      {rows.map((item) => <ItemCard key={item.deliverable} item={item}
        target={scopedTarget(repo, item, scope)} now={now} projectOwner={repo.project_owner} showQuestions />)}
      {!rows.length && <Copy tone="muted">No deliverables</Copy>}
    </View>;
  });
  const later = items.flatMap((item) => laterRows(item).map((row) => ({ ...row, title: item.title, target: itemFileTarget(item, scope) })))
    .sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  return <>
    {title}
    <Later rows={later} theme={theme} />
    {!items.length ? <Copy tone="muted">No deliverables recorded for this repository.</Copy>
      : compact ? groups
      : <ScrollView horizontal contentContainerStyle={{ gap: 12, paddingBottom: 8 }} keyboardShouldPersistTaps="handled">
        {groups}
      </ScrollView>}
  </>;
}

export function Overview({ hostId, repositories, now, openProject, versions }: {
  hostId: string; repositories: Repository[]; now: number; openProject: (key: string) => void; versions?: WorkBoardVersions;
}) {
  const { theme } = useAppearance();
  const rows = repositories.flatMap((repo) => repo.items.map((item) => ({ repo, item })));
  const active = rows.filter(({ item }) => item.status !== "done");
  const recent = recentlyDone(rows);
  const toAnswer = active.flatMap(({ repo, item }) => ownerQuestions(item).map((question) => ({ repo, item, question })))
    .sort((a, b) => ownerQuestionOrder(a.question, b.question));
  const later = active.flatMap(({ repo, item }) => laterRows(item).map((row) => ({
    ...row, title: `${repo.project} · ${item.title}`, target: itemFileTarget(item), open: () => openProject(repo.repository_key),
  }))).sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  const recentAnswers = new Set(useMutationState({
    filters: { mutationKey: overviewAnswerMutationKey(hostId), status: "success" },
    select: ({ options }) => options.mutationKey?.at(-1),
  }));
  const feedback = rows.flatMap(({ repo, item }) => answerFeedback(item, recentAnswers)
    .map((receipt) => ({ repo, item, ...receipt })));
  const overdue = rows.flatMap(({ repo, item }) => {
    const threads = overdueThreads(item, now);
    return threads.length ? [{ repo, item, threads }] : [];
  });
  const waiting = active.filter(({ item }) => item.derived.waiting_on_you);
  const othersWaiting = active.filter(({ item }) => visibleOwnerWait(item) && !item.derived.waiting_on_you);
  const remaining = active.filter(({ item }) => hasCurrentWork(item) && !visibleOwnerWait(item) && !item.derived.waiting_on_you);
  const blocked = remaining.filter(({ item }) => item.status === "blocked" || item.blockers.length > 0);
  const unblocked = remaining.filter(({ item }) => item.status !== "blocked" && item.blockers.length === 0);
  const stale = unblocked.filter(({ item }) => item.derived.stale);
  const other = unblocked.filter(({ item }) => !item.derived.stale).sort((a, b) => newest(a.item, b.item));

  function group(title: string, entries: typeof rows, countsAttention = false, muted = false) {
    if (!entries.length) return null;
    return <View key={title} style={styles.section}>
      <GroupTitle title={title} count={countsAttention
        ? entries.filter(({ item }) => !item.derived.attention_suppressed).length : entries.length} />
      {entries.map(({ repo, item }) => <ItemCard key={`${repo.repository_key}/${item.deliverable}`}
        item={item} target={scopedTarget(repo, item)} now={now} muted={muted} projectOwner={repo.project_owner}
        openProject={() => openProject(repo.repository_key)} />)}
    </View>;
  }

  function urgentFirst(a: typeof rows[number], b: typeof rows[number]) {
    return urgentItemOrder(a.item, b.item);
  }

  const latest = rows.reduce<BoardItem | null>((value, { item }) => !value || newest(item, value) < 0 ? item : value, null);
  return <>
    <View style={styles.stack}>
      <Copy heading="page">Work board</Copy>
      <Copy tone="muted">{repositories.length} {repositories.length === 1 ? "project" : "projects"} · {active.length} open
        {latest ? ` · Updated ${age(latest.updated_at)}` : ""}</Copy>
      <PaseoVersionNotice report={versions} />
    </View>
    <View style={styles.section}>
      <GroupTitle title="Questions for you" count={toAnswer.length} />
      {!toAnswer.length && <Copy tone="muted">No questions with the owner.</Copy>}
      {toAnswer.map(({ repo, item, question }) => <QuestionCard
        key={questionKey(item, question.id)}
        item={item} target={scopedTarget(repo, item)} question={question} now={now} overview />)}
    </View>
    {feedback.length > 0 && <View style={styles.section}>
      <Copy heading="section">Answer delivery</Copy>
      {feedback.map(({ repo, item, questionId, showAccepted }) => <Card key={questionKey(item, questionId)}>
        <Copy heading="item">{repo.project} · {item.title} · {questionId}</Copy>
        <DeliveryStatus item={item} questionId={questionId} showAccepted={showAccepted} />
      </Card>)}
    </View>}
    {overdue.length > 0 && <View style={styles.section}>
      <GroupTitle title="Waiting for agent" count={overdue.reduce((count, row) => count + row.threads.length, 0)} />
      {overdue.map(({ repo, item, threads }) => <Card key={`${repo.repository_key}/${item.deliverable}`}>
        <Copy tone="muted">{repo.project}</Copy>
        <Copy heading="item"><BoardLinks text={item.title} target={itemFileTarget(item)} /></Copy>
        <QuestionThreads item={item} target={scopedTarget(repo, item)} now={now} threads={threads} />
      </Card>)}
    </View>}
    {group("Waiting on you", waiting.sort(urgentFirst), true)}
    {group("Blocked", blocked.sort(urgentFirst), true)}
    {group("Stale", stale.sort(urgentFirst))}
    {group("Waiting on other owners", othersWaiting.sort(urgentFirst), false, true)}
    {group("Everything else", other)}
    <Later rows={later} theme={theme} />
    {group("Recently done", recent)}
    <KitVersions report={versions} />
  </>;
}
