import type { BoardGoal, BoardItem, GoalRepository, GoalStep } from "../shared/board";
import { emptyImplicitGoal } from "../shared/board";
import { deliverableProgress } from "./deliverable-data";
import { laterRows, outsideCheckInDue, ownerAttentionCount, ownerRequests, scheduledFromLabel } from "./view-data";
import { goalWork } from "./goal-dependencies";

const dayMs = 86_400_000;

export function successorDeliverable(item: BoardItem | undefined, goals: readonly BoardGoal[] = []) {
  const replacement = item?.superseded;
  if (!item || replacement?.target_kind !== "deliverable") return;
  for (const goal of goals) {
    const successor = goal.deliverables.find((row) =>
      row.repository_key === item.repository_key && row.deliverable === replacement.target);
    if (successor) return { goalId: goal.id, item: successor };
  }
}

export function sinceLabel(since: string, now: number) {
  const date = new Date(since);
  const label = date.toDateString() === new Date(now).toDateString() ? "today"
    : date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  return `since ${label}`;
}

const stepStates = ["Needs you", "Needs an owner", "Answered, agent to act", "Underway", "Blocked", "Waiting", "Scheduled", "Not started", "Done"] as const;
type StepState = typeof stepStates[number];

export function goalProgress(goal: Pick<BoardGoal, "steps" | "deliverables">, asks: readonly GoalAsk[] = []) {
  const items = new Map(goal.deliverables.map((item) => [item.deliverable, item]));
  const attention = new Set(asks.map(({ item }) => item.deliverable));
  const groups = new Map<StepState, { step: GoalStep; item?: BoardItem }[]>(stepStates.map((state) => [state, []]));
  for (const step of goal.steps) {
    const item = step.deliverable ? items.get(step.deliverable) : undefined;
    const progress = item && deliverableProgress(item);
    const state = step.completed_at ? "Done" : item && attention.has(item.deliverable) ? "Needs you"
      : progress?.attention === "Answered, agent to act" ? "Answered, agent to act"
      : progress?.attention === "Blocked" ? "Blocked" : progress?.attention === "Scheduled" ? "Scheduled"
      : progress?.attention === "Needs an owner" ? "Needs an owner"
      : progress?.attention ? "Waiting" : progress?.stage && progress.stage !== "Done" ? "Underway" : "Not started";
    groups.get(state)!.push({ step, item });
  }
  return {
    total: goal.steps.length,
    done: groups.get("Done")!.length,
    underway: groups.get("Underway")!.length,
    groups: [...groups].flatMap(([state, steps]) => steps.length ? [{ state, steps }] : []),
  };
}

export function readyToClose(goal: BoardGoal) {
  return !goal.implicit && !goal.closure && !goal.parked && Boolean(goal.ready_to_close_at);
}

export function goalReviews(repos: readonly GoalRepository[]) {
  return repos.flatMap((repo) => repo.goals.filter(readyToClose).map((goal) => ({ repo, goal })));
}

export function goalOutsideDue(goal: BoardGoal, repositoryKey: string, now: number) {
  if (goal.status === "done") return 0;
  return goal.deliverables.reduce((count, item) => item.status !== "done" && item.repository_key === repositoryKey
    ? count + (item.waiting_on_others ?? []).filter((wait) => outsideCheckInDue(wait, now)).length : count, 0);
}

export function answerUnlocks(work: ReturnType<typeof goalWork>, deliverable: string) {
  const [first, ...others] = work.dependents.get(`item/${deliverable}`) ?? [];
  return first && `This item holds up ${first}${others.length ? ` and ${others.length} more` : ""}`;
}

export type GoalAsk = {
  key: string;
  repo: GoalRepository;
  goal: BoardGoal;
  item: BoardItem;
  question: BoardItem["questions"][number] | null;
  text: string;
  since: string;
  aged: boolean;
  unlocks?: string;
};

export function goalAsks(repo: GoalRepository, goal: BoardGoal, now: number): GoalAsk[] {
  if (goal.status === "done") return [];
  const asks: GoalAsk[] = [];
  for (const item of goal.deliverables) {
    if (item.status === "done" || item.repository_key !== repo.repository_key) continue;
    for (const { question, text, since } of ownerRequests(item)) {
      asks.push({ repo, goal, item, question, text, since, aged: now - Date.parse(since) >= 2 * dayMs,
        key: `${repo.repository_key}/${goal.id}/${item.deliverable}/${question ? `question/${question.id}` : "wait"}` });
    }
  }
  return asks.sort(oldestFirst);
}

function oldestFirst(a: GoalAsk, b: GoalAsk) {
  return Date.parse(a.since) - Date.parse(b.since) || a.since.localeCompare(b.since) || a.key.localeCompare(b.key);
}

const stages = ["waiting_on_owner", "active", "scheduled", "blocked", "idle", "done"] as const;
const statusNames = {
  waiting_on_owner: "Needs you", active: "Working", scheduled: "Scheduled",
  blocked: "Waiting on others", idle: "Status needs updating", done: "Nothing left",
} satisfies Record<BoardGoal["status"], string>;

function goalActivationLabel(goal: BoardGoal) {
  if (!goal.activation_at) return;
  for (const item of goal.deliverables) {
    if (item.status === "done") continue;
    for (const row of [...item.questions, item.owner_wait]) {
      const schedule = row?.derived;
      if (schedule?.scheduled && schedule.activation_at === goal.activation_at && schedule.activation_input) {
        return scheduledFromLabel(schedule.activation_input, "numeric");
      }
    }
  }
  const date = new Date(goal.activation_at).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  return `from ${date}`;
}

export function goalStatusLabel(goal: BoardGoal, showActivation = true, work = goalWork(goal, [goal])): string {
  if (goal.closure) return "Closed";
  if (goal.parked) return "Parked";
  if (readyToClose(goal)) return "Work complete · Review outcome";
  if (goal.status === "done") return statusNames.done;
  if (goal.deliverables.some((item) => ownerRequests(item).length > 0)) return "Needs you";
  if (work.workers.length === 1) {
    const worker = work.workers[0];
    const at = showActivation && worker.last_activity_at && new Date(worker.last_activity_at).toLocaleString(
      undefined, { dateStyle: "medium", timeStyle: "short" });
    return ["Working", worker.agent.name ?? worker.agent.id, at && `last active ${at}`].filter(Boolean).join(" · ");
  }
  if (work.workers.length > 1) return `Working · ${work.workers.length} agents`;
  if (work.job) return `Working · ${work.job.label}`;
  if (goal.status === "active") return "Working";
  const reasons = (goal.waiting_reasons ?? []).map(({ subject, count }) => `${count} waiting on ${subject}`);
  if (goal.needs_owner_count) {
    const count = goal.needs_owner_count;
    reasons.push(`${count} ${count === 1 ? "needs" : "need"} an owner`);
  }
  if (goal.status === "scheduled") {
    return ["Scheduled", showActivation && goalActivationLabel(goal), ...reasons].filter(Boolean).join(" · ");
  }
  const waits = work.nodes.flatMap(work.waits);
  if (goal.waiting_reasons?.length || waits.some(({ mode }) => mode === "wait")) {
    return ["Waiting on others", ...reasons].join(" · ");
  }
  const prerequisite = waits.find(({ mode }) => mode === "start");
  if (prerequisite) return `Starts after ${prerequisite.subject}`;
  if (goal.needs_owner_count) return ["Status needs updating", ...reasons].join(" · ");
  if (goal.answered_wait_count && goal.status === "idle") {
    return `${goal.answered_wait_count} answered, agent to act`;
  }
  return statusNames[goal.status];
}

export function goalMilestoneSummary(work: ReturnType<typeof goalWork>) {
  if (!work.nextTitle) return;
  const [blocker, ...more] = work.blockers;
  const extra = more.length ? ` and ${more.length} more` : "";
  return blocker ? `What holds up ${work.nextTitle} · ${blocker}${extra}` : `Next milestone · ${work.nextTitle}`;
}

export function findGoal(goals: readonly BoardGoal[], goalId: string | undefined) {
  return goals.find(({ id, aliases }) => id === goalId || (goalId && aliases?.includes(goalId)));
}

export function goalLabelsByDeliverable(repos: readonly GoalRepository[]) {
  const labels = new Map<string, { title: string; status: string; goalId: string; repositoryKey: string; unlocks?: string }>();
  for (const repo of repos) {
    for (const goal of repo.goals) {
      const work = goalWork(goal, repo.goals);
      const label = { title: goal.title, status: goalStatusLabel(goal, false, work),
        goalId: goal.id, repositoryKey: repo.repository_key };
      for (const item of goal.deliverables) {
        if (item.repository_key === repo.repository_key) {
          labels.set(`${repo.repository_key}/${item.deliverable}`, { ...label, unlocks: answerUnlocks(work, item.deliverable) });
        }
      }
    }
  }
  return labels;
}

export function goalStatusSummary(repos: readonly GoalRepository[]) {
  const counts = new Map<BoardGoal["status"], number>();
  for (const { goals } of repos) {
    for (const goal of goals) {
      if (!emptyImplicitGoal(goal) && !(goal.implicit && goal.status === "done")) {
        counts.set(goal.status, (counts.get(goal.status) ?? 0) + 1);
      }
    }
  }
  return stages.flatMap((status) => counts.has(status) ? `${statusNames[status]} ${counts.get(status)}` : []).join(" · ");
}

export function goalOverview(repos: readonly GoalRepository[], now: number) {
  const waiting: GoalAsk[] = [];
  const review = goalReviews(repos);
  let outside = 0;
  const later = repos.flatMap((repo) => repo.goals.flatMap((goal) => goal.status === "done" ? []
    : goal.deliverables.flatMap((item) => item.repository_key !== repo.repository_key ? []
      : laterRows(item).map((row) => ({ ...row, repo, goal, item })))))
    .sort((a, b) => Date.parse(a.at) - Date.parse(b.at) || a.key.localeCompare(b.key));
  const recent: { repo: GoalRepository; goal: BoardGoal }[] = [];
  const groups = repos.flatMap((repo) => {
    const parked: { goal: BoardGoal; asks: GoalAsk[] }[] = [];
    const rows = repo.goals.flatMap((goal) => {
      if (emptyImplicitGoal(goal) || (goal.implicit && goal.status === "done") || readyToClose(goal)) return [];
      if (goal.status === "done" && !readyToClose(goal)) {
        if (goal.done_at && now - Date.parse(goal.done_at) < 7 * dayMs) recent.push({ repo, goal });
        return [];
      }
      const asks = goalAsks(repo, goal, now);
      if (asks.length) {
        const work = goalWork(goal, repo.goals, now);
        for (const ask of asks) ask.unlocks = answerUnlocks(work, ask.item.deliverable);
      }
      waiting.push(...asks);
      outside += goalOutsideDue(goal, repo.repository_key, now);
      if (goal.parked && !readyToClose(goal)) {
        parked.push({ goal, asks });
        return [];
      }
      return [{ goal, asks }];
    });
    if (!rows.length && !parked.length) return [];
    const updated = [...rows, ...parked].reduce((latest, { goal }) => Math.max(latest, Date.parse(goal.updated_at)), -Infinity);
    const rank = (goal: BoardGoal) => readyToClose(goal) ? 1 : stages.indexOf(goal.status);
    rows.sort((a, b) => rank(a.goal) - rank(b.goal) || newestGoalFirst(a, b));
    parked.sort(newestGoalFirst);
    return [{ repo, rows, parked, updated }];
  });
  groups.sort((a, b) => b.updated - a.updated || a.repo.project.localeCompare(b.repo.project));
  recent.sort((a, b) => Date.parse(b.goal.done_at!) - Date.parse(a.goal.done_at!));
  return { waiting: waiting.sort(oldestFirst), review, outside,
    attention: ownerAttentionCount(waiting.length, outside, review.length), later, groups, recent };
}

function newestGoalFirst(a: { goal: BoardGoal }, b: { goal: BoardGoal }) {
  return Date.parse(b.goal.updated_at) - Date.parse(a.goal.updated_at) || a.goal.id.localeCompare(b.goal.id);
}
