import { useAgent } from "@getpaseo/plugin/client";
import { useMutationState } from "@tanstack/react-query";
import { useState } from "react";
import { ScrollView, View } from "react-native";
import type { BoardItem, BoardScope } from "../shared/board";
import { ChatButton, ClaimControl, DeliveryStatus, Mockups, QuestionCard, QuestionThreads, useBoardActions } from "./actions";
import {
  activeSince, answerFeedback, hasCurrentWork, laterRows, ownerQuestions, ownerQuestionOrder, overdueThreads,
  overviewAnswerMutationKey, projectItems, questionKey, recentlyDone,
  urgentItemOrder, visibleOwnerWait,
} from "./view-data";
import type { Repository, Target } from "./data";
import type { RefreshProject } from "./orchestrators";
import { age, Button, Card, Chip, Copy, styles, useAppearance, useColors } from "./ui";
import { BoardLinks, itemFileTarget } from "./board-links";
import { Later } from "./later";
import { ProjectWalkthrough } from "./walkthrough";

export const statusNames: Record<BoardItem["status"], string> = {
  planned: "Planned", in_progress: "In progress", in_review: "In review",
  waiting_on_owner: "Waiting on owner", blocked: "Blocked", done: "Done",
};

export function scopedTarget(repo: Pick<Repository, "projectId" | "repository_key">, item: BoardItem, scope?: BoardScope): Target | null {
  const resolved = scope ?? (repo.projectId ? { kind: "global" } as const : null);
  return resolved ? { scope: resolved, repositoryKey: repo.repository_key, deliverable: item.deliverable } : null;
}

export function statusLabel(item: BoardItem) {
  return item.status === "waiting_on_owner" && item.owner_wait?.derived?.scheduled ? "Later" : statusNames[item.status];
}

function StatusChips({ item }: { item: BoardItem }) {
  const { derived } = item;
  const wait = visibleOwnerWait(item);
  return <View style={styles.row}>
    <Chip>{statusLabel(item)}</Chip>
    {derived.overdue && <Chip tone="warning">Overdue</Chip>}
    {wait && <Chip>Waiting {age(activeSince(wait.since, wait.derived?.activation_at))}</Chip>}
    {derived.stale && <Chip tone="warning">Stale</Chip>}
  </View>;
}

function OwnerName({ id, role }: { id: string; role: string | null }) {
  const title = useAgent(id, (agent) => agent.title);
  return <Copy tone="muted">{title || role || "Owner"} · {id.slice(0, 8)}</Copy>;
}

function Summary({ item, scope, detailed }: { item: BoardItem; scope?: BoardScope; detailed?: boolean }) {
  const files = itemFileTarget(item, scope);
  const wait = visibleOwnerWait(item);
  const criteria = item.checklist.filter(({ kind }) => kind === "acceptance");
  const done = criteria.filter(({ status }) => status === "done").length;
  return <>
    {detailed && item.goal && <Copy><BoardLinks text={item.goal} target={files} /></Copy>}
    <View style={styles.row}>
      {item.owner ? <OwnerName id={item.owner} role={item.role} /> : <Copy tone="muted">No Lead assigned</Copy>}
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
      {detailed && <Copy heading="item">Next action</Copy>}
      <Copy>{detailed ? "" : "Next · "}<BoardLinks text={item.next} target={files} /></Copy>
    </View>}
    {item.blockers.length > 0 && <View style={styles.stack}>
      {detailed && <Copy heading="item">Blockers</Copy>}
      {item.blockers.map((blocker, index) => <Copy key={index} tone="warning">
        {detailed ? "" : "Blocker · "}<BoardLinks text={blocker.text} target={files} /> · {blocker.severity} · {age(blocker.since)}
      </Copy>)}
    </View>}
    {item.jobs.map((job, index) => <Copy key={index} tone="muted">
      {job.label} · {job.kind} · {job.status}
    </Copy>)}
  </>;
}

function Details({ item, target, highlight }: { item: BoardItem; target: Target | null; highlight?: string }) {
  const files = itemFileTarget(item, target?.scope);
  return <>
    <View style={styles.section}>
      <Copy heading="section">Checklist · {item.checklist.filter(({ status }) => status === "done").length}/{item.checklist.length}</Copy>
      {item.checklist.length === 0 && <Copy tone="muted">No checklist items.</Copy>}
      {item.checklist.map((check) => {
        const mine = Boolean(highlight && check.assignee === highlight);
        return <Card key={check.id} highlighted={mine}>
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
            <Copy tone="muted">Assignee · {check.assignee.slice(0, 8)}</Copy>
            <ChatButton target={target} destination={{ kind: "checklist", checkId: check.id }}
              label="Open assignee chat" />
          </View>}
        </Card>;
      })}
    </View>
    <View style={styles.section}>
      <Copy heading="section">Activity</Copy>
      {item.activity.length === 0 && <Copy tone="muted">No board activity recorded.</Copy>}
      {item.activity.map((event, index) => <View key={index} style={styles.stack}>
        <Copy><BoardLinks text={event.text} target={files} /></Copy>
        <Copy tone="muted">{event.agent ? `${event.agent.slice(0, 8)} · ` : ""}{age(event.at)}</Copy>
      </View>)}
    </View>
  </>;
}

function canClaim(item: BoardItem) {
  return item.status !== "done" && (!visibleOwnerWait(item) || item.derived.waiting_on_you)
    && (item.derived.waiting_on_you || item.derived.stale || item.blockers.length > 0 || item.status === "blocked");
}

function ItemCard({ item, target, now, openProject, showQuestions, muted }: {
  item: BoardItem; target: Target | null; openProject?: () => void; showQuestions?: boolean; muted?: boolean;
  now: number;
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
      <Details item={item} target={target} />
    </>}
  </Card>;
}

export function DeliverableView({ repo, item, scope, now, highlight }: {
  repo: Pick<Repository, "projectId" | "repository_key" | "project">; item: BoardItem; scope?: BoardScope; now: number; highlight?: string;
}) {
  const target = scopedTarget(repo, item, scope);
  const files = itemFileTarget(item, scope);
  const { theme } = useAppearance();
  return <>
    <View style={styles.stack}>
      <Copy tone="muted">{repo.project}</Copy>
      <StatusChips item={item} />
      <Copy heading="page"><BoardLinks text={item.title} target={files} /></Copy>
      <Summary item={item} scope={scope} detailed />
      <View style={styles.row}><ChatButton target={target} destination={{ kind: "owner" }} /></View>
    </View>
    <Mockups item={item} target={target} />
    <ClaimControl item={item} target={target} canClaim={canClaim(item)} />
    <View style={styles.section}>
      <Copy heading="section">Questions · {item.derived.open_question_count} open</Copy>
      {!item.questions.length && <Copy tone="muted">No questions recorded.</Copy>}
      <QuestionThreads item={item} target={target} now={now} />
    </View>
    <Later rows={laterRows(item).map((row) => ({ ...row, target: files }))} theme={theme} />
    <Details item={item} target={target} highlight={highlight} />
  </>;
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
        target={scopedTarget(repo, item, scope)} now={now} showQuestions />)}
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

export function Overview({ hostId, repositories, now, openProject }: {
  hostId: string; repositories: Repository[]; now: number; openProject: (key: string) => void;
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
        item={item} target={scopedTarget(repo, item)} now={now} muted={muted}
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
  </>;
}
