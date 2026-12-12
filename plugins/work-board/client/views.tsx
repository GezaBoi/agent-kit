import { useAgent, usePaseo, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useMutationState, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { ScrollView, View } from "react-native";
import type { BoardItem, BoardScope } from "../shared/board";
import { ChatButton, ClaimControl, DeliveryStatus, Mockups, QuestionCard, QuestionThreads } from "./actions";
import {
  answerFeedback, ownerQuestions, overdueThreads, overviewAnswerMutationKey, projectItems, questionKey, recentlyDone,
  visibleOwnerWait,
} from "./view-data";
import { isOrchestratorRole, orchestratorRoleLabels } from "../shared/roles";
import { boardKey, type Repository, type Target } from "./data";
import { age, Button, Card, Chip, Copy, styles, useColors } from "./ui";

export const statusNames: Record<BoardItem["status"], string> = {
  planned: "Planned", in_progress: "In progress", in_review: "In review",
  waiting_on_owner: "Waiting on owner", blocked: "Blocked", done: "Done",
};

export function scopedTarget(repo: Pick<Repository, "projectId" | "repository_key">, item: BoardItem, scope?: BoardScope): Target | null {
  const resolved = scope ?? (repo.projectId ? { kind: "global" } as const : null);
  return resolved ? { scope: resolved, repositoryKey: repo.repository_key, deliverable: item.deliverable } : null;
}

function StatusChips({ item }: { item: BoardItem }) {
  const { derived } = item;
  const wait = visibleOwnerWait(item);
  return <View style={styles.row}>
    <Chip>{statusNames[item.status]}</Chip>
    {derived.overdue && <Chip tone="warning">Overdue</Chip>}
    {wait && <Chip>Waiting {age(wait.since)}</Chip>}
    {derived.stale && <Chip tone="warning">Stale</Chip>}
  </View>;
}

function OwnerName({ id, role }: { id: string; role: string | null }) {
  const title = useAgent(id, (agent) => agent.title);
  return <Copy tone="muted">{title || role || "Owner"} · {id.slice(0, 8)}</Copy>;
}

function Summary({ item, detailed }: { item: BoardItem; detailed?: boolean }) {
  const wait = visibleOwnerWait(item);
  const criteria = item.checklist.filter(({ kind }) => kind === "acceptance");
  const done = criteria.filter(({ status }) => status === "done").length;
  return <>
    {detailed && item.goal && <Copy>{item.goal}</Copy>}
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
    {wait && <Copy tone="muted">Waiting on {wait.for} · {wait.reason}</Copy>}
    {item.next && <View style={styles.stack}>
      {detailed && <Copy heading="item">Next action</Copy>}
      <Copy>{detailed ? "" : "Next · "}{item.next}</Copy>
    </View>}
    {item.blockers.length > 0 && <View style={styles.stack}>
      {detailed && <Copy heading="item">Blockers</Copy>}
      {item.blockers.map((blocker, index) => <Copy key={index} tone="warning">
        {detailed ? "" : "Blocker · "}{blocker.text} · {blocker.severity} · {age(blocker.since)}
      </Copy>)}
    </View>}
    {item.jobs.map((job, index) => <Copy key={index} tone="muted">
      {job.label} · {job.kind} · {job.status}
    </Copy>)}
  </>;
}

function Details({ item, target, highlight }: { item: BoardItem; target: Target | null; highlight?: string }) {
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
          <Copy heading="item">{check.text}</Copy>
          {check.note && <Copy>{check.note}</Copy>}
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
        <Copy>{event.text}</Copy>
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
  return <Card stale={item.derived.stale} muted={muted || item.derived.attention_suppressed}>
    {openProject && <Copy tone="muted">{item.project}</Copy>}
    <StatusChips item={item} />
    <Copy heading="item">{item.title}</Copy>
    <Summary item={item} />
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
      {item.goal && <Copy>{item.goal}</Copy>}
      <Details item={item} target={target} />
    </>}
  </Card>;
}

export function DeliverableView({ repo, item, scope, now, highlight }: {
  repo: Pick<Repository, "projectId" | "repository_key" | "project">; item: BoardItem; scope?: BoardScope; now: number; highlight?: string;
}) {
  const target = scopedTarget(repo, item, scope);
  return <>
    <View style={styles.stack}>
      <Copy tone="muted">{repo.project}</Copy>
      <StatusChips item={item} />
      <Copy heading="page">{item.title}</Copy>
      <Summary item={item} detailed />
      <View style={styles.row}><ChatButton target={target} destination={{ kind: "owner" }} /></View>
    </View>
    <Mockups item={item} target={target} />
    <ClaimControl item={item} target={target} canClaim={canClaim(item)} />
    <View style={styles.section}>
      <Copy heading="section">Questions · {item.derived.open_question_count} open</Copy>
      {!item.questions.length && <Copy tone="muted">No questions recorded.</Copy>}
      <QuestionThreads item={item} target={target} now={now} />
    </View>
    <Details item={item} target={target} highlight={highlight} />
  </>;
}

function GroupTitle({ title, count }: { title: string; count: number }) {
  return <View style={styles.row}><Copy heading="section">{title}</Copy><Chip>{count}</Chip></View>;
}

const newest = (a: BoardItem, b: BoardItem) => Date.parse(b.updated_at) - Date.parse(a.updated_at);

function ProjectOrchestrator({ repo, host }: { repo: Repository; host: PluginScreenProps["host"] }) {
  const paseo = usePaseo();
  const orchestrator = useQuery({
    queryKey: [...boardKey(host.id), "orchestrator", repo.projectId],
    enabled: Boolean(repo.projectId),
    staleTime: 60_000,
    retry: false,
    queryFn: async () => {
      if (!repo.projectId) return null;
      const candidates = new Map<string, string>();
      for (const role of orchestratorRoleLabels) {
        const { entries, pageInfo } = await paseo.agents.list({
          filter: { projectKeys: [repo.projectId], labels: { role }, includeArchived: false },
          page: { limit: 3 },
        });
        if (pageInfo.hasMore) return null;
        for (const { agent } of entries) {
          if (isOrchestratorRole(agent.labels.role) && !agent.archivedAt) candidates.set(agent.id, agent.title?.trim() || agent.id);
        }
      }
      if (candidates.size !== 1) return null;
      const [match] = candidates;
      return match;
    },
  });
  return orchestrator.data ? <Copy tone="muted">
    Orchestrator · {orchestrator.data[1]} · {orchestrator.data[0].slice(0, 8)}
  </Copy> : null;
}

export function ProjectView({ repo, scope, now, compact, host }: {
  repo: Repository; scope?: BoardScope; now: number; compact: boolean; host: PluginScreenProps["host"];
}) {
  const colors = useColors();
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
    <ProjectOrchestrator repo={repo} host={host} />
    {!scope && !repo.projectId && <Copy tone="warning">Open the work board from the intended workspace’s Command Center to act on this repository.</Copy>}
    <Copy tone="muted">{items.length} {items.length === 1 ? "deliverable" : "deliverables"}
      {items.length ? ` · Updated ${age(items[0].updated_at)}` : ""}</Copy>
  </View>;
  const groups = lanes.map((status) => {
    const rows = items.filter((item) => item.status === status);
    if (compact && !rows.length) return null;
    return <View key={status} style={[styles.section, !compact && {
      width: 290, backgroundColor: colors.surface0, borderColor: colors.border,
      borderLeftWidth: 1, paddingLeft: 12, paddingRight: 4,
    }]}>
      <GroupTitle title={statusNames[status]} count={rows.length} />
      {rows.map((item) => <ItemCard key={item.deliverable} item={item}
        target={scopedTarget(repo, item, scope)} now={now} showQuestions />)}
      {!rows.length && <Copy tone="muted">No deliverables</Copy>}
    </View>;
  });
  return <>
    {title}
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
  const rows = repositories.flatMap((repo) => repo.items.map((item) => ({ repo, item })));
  const active = rows.filter(({ item }) => item.status !== "done");
  const recent = recentlyDone(rows);
  const toAnswer = rows.flatMap(({ repo, item }) => ownerQuestions(item).map((question) => ({ repo, item, question })))
    .sort((a, b) => Date.parse(a.question.with_owner_at ?? a.question.asked_at)
      - Date.parse(b.question.with_owner_at ?? b.question.asked_at));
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
  const remaining = active.filter(({ item }) => !visibleOwnerWait(item) && !item.derived.waiting_on_you);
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
    const urgency = (item: BoardItem) => visibleOwnerWait(item)?.since ?? item.blockers[0]?.since ?? item.updated_at;
    return Number(a.item.derived.attention_suppressed) - Number(b.item.derived.attention_suppressed)
      || Date.parse(urgency(a.item)) - Date.parse(urgency(b.item));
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
        <Copy heading="item">{item.title}</Copy>
        <QuestionThreads item={item} target={scopedTarget(repo, item)} now={now} threads={threads} />
      </Card>)}
    </View>}
    {group("Waiting on you", waiting.sort(urgentFirst), true)}
    {group("Blocked", blocked.sort(urgentFirst), true)}
    {group("Stale", stale.sort(urgentFirst))}
    {group("Waiting on other owners", othersWaiting.sort(urgentFirst), false, true)}
    {group("Everything else", other)}
    {group("Recently done", recent)}
  </>;
}
