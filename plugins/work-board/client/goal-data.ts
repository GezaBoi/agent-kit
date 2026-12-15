import type { BoardGoal, BoardItem, GoalRepository, GoalStep } from "../shared/board";
import { deliverableProgress } from "./deliverable-data";
import { activeSince, laterRows, ownerQuestions, ownerQuestionSince, visibleOwnerWait } from "./view-data";

const dayMs = 86_400_000;

const stepStates = ["Needs you", "Underway", "Blocked", "Waiting", "Scheduled", "Not started", "Done"] as const;
type StepState = typeof stepStates[number];

export function goalProgress(goal: Pick<BoardGoal, "steps" | "deliverables">, asks: readonly GoalAsk[] = []) {
  const items = new Map(goal.deliverables.map((item) => [item.deliverable, item]));
  const attention = new Set(asks.map(({ item }) => item.deliverable));
  const groups = new Map<StepState, { step: GoalStep; item?: BoardItem }[]>(stepStates.map((state) => [state, []]));
  for (const step of goal.steps) {
    const item = step.deliverable ? items.get(step.deliverable) : undefined;
    const progress = item && deliverableProgress(item);
    const state = step.completed_at ? "Done" : (item && attention.has(item.deliverable)) || progress?.attention === "Needs you" ? "Needs you"
      : progress?.attention === "Blocked" ? "Blocked" : progress?.attention === "Scheduled" ? "Scheduled"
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
  return !goal.implicit && !goal.closure && !goal.parked && goal.steps.length > 0
    && goal.steps.every(({ completed_at }) => completed_at !== null)
    && goal.deliverables.every(({ status }) => status === "done");
}

function emptyImplicitGoal(goal: BoardGoal) {
  return goal.implicit && !goal.deliverables.length && !goal.steps.length
    && !goal.about?.length && !goal.closure && !goal.prior_closures.length;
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
};

export function goalAsks(repo: GoalRepository, goal: BoardGoal, now: number): GoalAsk[] {
  if (goal.status === "done") return [];
  const asks: GoalAsk[] = [];
  const waits = new Map(goal.owner_waits.filter((wait) => !wait.question_id).map((wait) => [wait.deliverable, wait]));
  for (const item of goal.deliverables) {
    if (item.status === "done" || item.repository_key !== repo.repository_key) continue;
    function add(question: GoalAsk["question"], text: string, since: string) {
      asks.push({ repo, goal, item, question, text, since, aged: now - Date.parse(since) >= 2 * dayMs,
        key: `${repo.repository_key}/${goal.id}/${item.deliverable}/${question ? `question/${question.id}` : "wait"}` });
    }

    for (const question of ownerQuestions(item)) {
      add(question, question.text, ownerQuestionSince(question));
    }
    if (item.claim) continue;
    const currentWait = visibleOwnerWait(item);
    const wait = currentWait ?? waits.get(item.deliverable);
    if (wait && item.derived.waiting_on_you) {
      // Linked reviews have the same owner decision as their question. A closed,
      // outside or scheduled question must not turn into a standalone ask.
      if (item.owner_wait?.question_id || item.owner_wait?.derived?.linked_question_id) continue;
      add(null, wait.reason, activeSince(wait.since, currentWait?.derived?.activation_at));
    }
  }
  return asks.sort(oldestFirst);
}

function oldestFirst(a: GoalAsk, b: GoalAsk) {
  return Date.parse(a.since) - Date.parse(b.since) || a.since.localeCompare(b.since) || a.key.localeCompare(b.key);
}

const stages = ["waiting_on_owner", "active", "scheduled", "blocked", "idle", "done"] as const;
const statusNames = {
  waiting_on_owner: "Waiting on owner", active: "Active", scheduled: "Scheduled",
  blocked: "Blocked", idle: "Idle", done: "Done",
} satisfies Record<BoardGoal["status"], string>;

export function goalStatusLabel(goal: BoardGoal): string {
  if (readyToClose(goal)) return "Ready to close";
  const label = statusNames[goal.status];
  if (goal.status === "active" && goal.live_running_status === "in_review") return "In review";
  if (goal.status === "scheduled" && goal.activation_at) {
    const date = new Date(goal.activation_at).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
    return `${label} · ${date}`;
  }
  if (goal.status === "idle" && goal.idle_hours !== null) return `${label} · ${goal.idle_hours}h`;
  return label;
}

export function findGoal(goals: readonly BoardGoal[], goalId: string | undefined) {
  return goals.find(({ id, aliases }) => id === goalId || (goalId && aliases?.includes(goalId)));
}

export function goalLabelsByDeliverable(repos: readonly GoalRepository[]) {
  const labels = new Map<string, { title: string; status: string; goalId: string; repositoryKey: string }>();
  for (const repo of repos) {
    for (const goal of repo.goals) {
      const label = { title: goal.title, status: goalStatusLabel(goal), goalId: goal.id, repositoryKey: repo.repository_key };
      for (const item of goal.deliverables) {
        if (item.repository_key === repo.repository_key) labels.set(`${repo.repository_key}/${item.deliverable}`, label);
      }
    }
  }
  return labels;
}

export function goalStatusSummary(repos: readonly GoalRepository[]) {
  const counts = new Map<BoardGoal["status"], number>();
  for (const { goals } of repos) {
    for (const goal of goals) {
      if (!emptyImplicitGoal(goal)) counts.set(goal.status, (counts.get(goal.status) ?? 0) + 1);
    }
  }
  return stages.flatMap((status) => counts.has(status) ? `${statusNames[status]} ${counts.get(status)}` : []).join(" · ");
}

export function goalOverview(repos: readonly GoalRepository[], now: number) {
  const waiting: GoalAsk[] = [];
  const later = repos.flatMap((repo) => repo.goals.flatMap((goal) => goal.status === "done" ? []
    : goal.deliverables.flatMap((item) => item.repository_key !== repo.repository_key ? []
      : laterRows(item).map((row) => ({ ...row, repo, goal, item })))))
    .sort((a, b) => Date.parse(a.at) - Date.parse(b.at) || a.key.localeCompare(b.key));
  const recent: { repo: GoalRepository; goal: BoardGoal }[] = [];
  const groups = repos.flatMap((repo) => {
    const parked: { goal: BoardGoal; asks: GoalAsk[] }[] = [];
    const rows = repo.goals.flatMap((goal) => {
      if (emptyImplicitGoal(goal)) return [];
      if (goal.status === "done" && !readyToClose(goal)) {
        if (goal.done_at && now - Date.parse(goal.done_at) < 7 * dayMs) recent.push({ repo, goal });
        return [];
      }
      const asks = goalAsks(repo, goal, now);
      waiting.push(...asks);
      if (goal.parked) {
        parked.push({ goal, asks });
        return [];
      }
      return [{ goal, asks }];
    });
    if (!rows.length && !parked.length) return [];
    const updated = repo.goals.reduce((latest, goal) => Math.max(latest, Date.parse(goal.updated_at)), -Infinity);
    const rank = (goal: BoardGoal) => readyToClose(goal) ? 1 : stages.indexOf(goal.status);
    rows.sort((a, b) => rank(a.goal) - rank(b.goal) || newestGoalFirst(a, b));
    parked.sort(newestGoalFirst);
    return [{ repo, rows, parked, updated }];
  });
  groups.sort((a, b) => b.updated - a.updated || a.repo.project.localeCompare(b.repo.project));
  recent.sort((a, b) => Date.parse(b.goal.done_at!) - Date.parse(a.goal.done_at!));
  return { waiting: waiting.sort(oldestFirst), later, groups, recent };
}

function newestGoalFirst(a: { goal: BoardGoal }, b: { goal: BoardGoal }) {
  return Date.parse(b.goal.updated_at) - Date.parse(a.goal.updated_at) || a.goal.id.localeCompare(b.goal.id);
}
