import type { BoardGoal, BoardItem, GoalRepository, GoalStep } from "../shared/board";
import { laterRows, ownerQuestions, ownerQuestionSince } from "./view-data";

const dayMs = 86_400_000;

export function goalProgress(steps: readonly GoalStep[]) {
  const index = steps.findIndex((step) => step.completed_at === null);
  const current = steps[index]?.phase?.trim();
  const labels = new Map<string, boolean>();
  for (const step of steps) {
    const label = step.phase?.trim();
    if (label) labels.set(label, (labels.get(label) ?? true) && step.completed_at !== null);
  }
  const phases = [...labels].map(([label, complete]) => ({
    label, state: label === current ? "current" : complete ? "done" : "pending",
  }));
  const chip = index < 0 ? null : current
    ? `${current} · ${phases.findIndex(({ label }) => label === current) + 1}/${phases.length}`
    : `${index + 1} of ${steps.length} steps`;
  return { chip, phases };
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
    if (item.claim || item.status === "done" || item.repository_key !== repo.repository_key) continue;
    function add(question: GoalAsk["question"], text: string, since: string) {
      asks.push({ repo, goal, item, question, text, since, aged: now - Date.parse(since) >= 2 * dayMs,
        key: `${repo.repository_key}/${goal.id}/${item.deliverable}/${question ? `question/${question.id}` : "wait"}` });
    }

    for (const question of ownerQuestions(item)) {
      add(question, question.text, ownerQuestionSince(question));
    }
    const wait = waits.get(item.deliverable);
    if (wait && wait.for.toLowerCase() === repo.project_owner.toLowerCase()) {
      add(null, wait.reason, wait.since);
    }
  }
  return asks.sort(oldestFirst);
}

function oldestFirst(a: GoalAsk, b: GoalAsk) {
  return Date.parse(a.since) - Date.parse(b.since) || a.since.localeCompare(b.since) || a.key.localeCompare(b.key);
}

const stages = ["waiting", "active", "review", "stale", "paused", "done"] as const;
export type GoalStage = typeof stages[number];

export function goalStage(goal: BoardGoal, asks: readonly GoalAsk[], now: number): GoalStage {
  if (goal.status === "done") return "done";
  if (goal.status === "active" && asks.length) return runningStage(goal);
  if (asks.length || goal.status === "waiting_on_owner") return "waiting";
  if (goal.scheduled_only) return "paused";
  if (now - Date.parse(goal.updated_at) >= 2 * dayMs) return "stale";
  if (goal.status === "paused") return "paused";
  return runningStage(goal);
}

function runningStage(goal: BoardGoal): "review" | "active" {
  if (goal.running_status) return goal.running_status === "in_review" ? "review" : "active";
  return goal.deliverables.some(({ status }) => status === "in_review")
    && !goal.deliverables.some(({ status }) => status === "in_progress") ? "review" : "active";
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
      if (goal.status === "done") {
        if (goal.done_at && now - Date.parse(goal.done_at) < 7 * dayMs) recent.push({ repo, goal });
        return [];
      }
      const asks = goalAsks(repo, goal, now);
      waiting.push(...asks);
      if (goal.parked) {
        parked.push({ goal, asks });
        return [];
      }
      return [{ goal, asks, stage: goalStage(goal, asks, now) }];
    });
    if (!rows.length && !parked.length) return [];
    const updated = repo.goals.reduce((latest, goal) => Math.max(latest, Date.parse(goal.updated_at)), -Infinity);
    rows.sort((a, b) => stages.indexOf(a.stage) - stages.indexOf(b.stage) || newestGoalFirst(a, b));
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
