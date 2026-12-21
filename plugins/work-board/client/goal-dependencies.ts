import type { BoardGoal, BoardItem, GoalStep } from "../shared/board";
import { boardLinkLabels } from "../shared/board-links";
import { ownerRequests } from "./view-data";

export type WorkNode = {
  key: string;
  title: string;
  goalId: string;
  done: boolean;
  item?: BoardItem;
  step?: GoalStep;
};

type Wait = {
  subject: string;
  mode: "wait" | "start";
  target?: WorkNode;
};

function dateLabel(value: string) {
  return new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function liveJob(item: BoardItem) {
  return item.jobs.find(({ status }) => status === "queued" || status === "in_progress");
}

export function activeGoalWorkers(goal: BoardGoal) {
  const agents = new Map<string, NonNullable<BoardItem["derived"]["worker"]>>();
  for (const item of goal.deliverables) {
    const worker = item.status !== "done" && item.derived.worker;
    if (!worker || (worker.status !== "running" && worker.status !== "initializing")) continue;
    const key = JSON.stringify([worker.agent.host, worker.agent.id]);
    const current = agents.get(key);
    if (!current || (worker.last_activity_at ?? "") > (current.last_activity_at ?? "")) agents.set(key, worker);
  }
  return [...agents.values()];
}

export function goalWork(goal: BoardGoal, goals: readonly BoardGoal[], now = Date.now()) {
  const items = new Map<string, WorkNode>();
  const steps = new Map<string, WorkNode>();
  const jobs = new Map<string, BoardItem["jobs"][number]>();
  for (const group of goals) {
    for (const item of group.deliverables) {
      items.set(item.deliverable, { key: `item/${item.deliverable}`, title: boardLinkLabels(item.title),
        goalId: group.id, done: item.status === "done", item });
      for (const job of item.jobs) if (job.notification_id) jobs.set(job.notification_id, job);
    }
  }
  for (const group of goals) {
    for (const step of group.steps) {
      const key = `step/${group.id}/${step.id}`;
      const linked = step.deliverable && items.get(step.deliverable);
      const node = linked || { key, title: boardLinkLabels(step.text),
        goalId: group.id, done: Boolean(step.completed_at), step };
      for (const goalId of [group.id, ...(group.aliases ?? [])]) steps.set(`step/${goalId}/${step.id}`, node);
    }
  }

  function waits(node: WorkNode) {
    const reasons: Wait[] = [];
    if (node.done) return reasons;
    const row = node.item ?? node.step;
    if (!row) return reasons;
    for (const blocker of row.blockers ?? []) {
      if (blocker.resolved_at || (blocker.until_at && Date.parse(blocker.until_at) <= now)) continue;
      const target = blocker.depends_on ? items.get(blocker.depends_on) : undefined;
      const job = blocker.job_id ? jobs.get(blocker.job_id) : undefined;
      if (target?.done || job?.status === "passed") continue;
      const subject = target?.title ?? job?.label ?? (blocker.until_at ? dateLabel(blocker.until_at)
        : blocker.pr_number ? `PR #${blocker.pr_number}`
        : blocker.ci_run_id ? `CI run #${blocker.ci_run_id}` : boardLinkLabels(blocker.text));
      reasons.push({ subject, mode: "wait", target });
    }
    if (node.item) {
      for (const request of ownerRequests(node.item)) {
        reasons.push({ subject: boardLinkLabels(request.question?.headline ?? request.text), mode: "wait" });
      }
      for (const wait of node.item.waiting_on_others ?? []) {
        reasons.push({ subject: `${wait.person} · check-in ${dateLabel(wait.next_check_in_at)}`, mode: "wait" });
      }
    } else if (node.step?.outside_wait) {
      const wait = node.step.outside_wait;
      reasons.push({ subject: `${wait.person} · check-in ${dateLabel(wait.next_check_in_at)}`, mode: "wait" });
    }
    for (const ref of row.starts_after ?? []) {
      if (ref.kind === "date") {
        if (Date.parse(ref.at) > now) reasons.push({ subject: dateLabel(ref.at), mode: "start" });
        continue;
      }
      const target = ref.kind === "item" ? items.get(ref.deliverable) : steps.get(`step/${ref.goal_id}/${ref.step_id}`);
      if (!target?.done) reasons.push({ subject: target?.title ?? "Unavailable prerequisite", mode: "start", target });
    }
    return reasons;
  }

  const goalSteps = goal.steps.map(({ id }) => steps.get(`step/${goal.id}/${id}`));
  const goalItems = goal.deliverables.map(({ deliverable }) => items.get(deliverable));
  const nodes = [...new Set([...goalSteps, ...goalItems].filter((node) => node !== undefined))];
  const nextStep = goal.steps.findIndex(({ completed_at }) => completed_at === null);
  const openItems = goalItems.filter((node) => node && !node.done);
  const nextNode = nextStep >= 0 ? goalSteps[nextStep] : openItems.length === 1 ? openItems[0] : undefined;
  const nextTitle = nextStep >= 0 ? boardLinkLabels(goal.steps[nextStep].text)
    : nextNode?.title ?? (openItems.length ? "Finish remaining work" : undefined);

  function blockers(roots: readonly WorkNode[]) {
    const pending = [...roots];
    const visited = new Set<string>();
    const subjects = new Set<string>();
    while (pending.length) {
      const node = pending.shift()!;
      if (visited.has(node.key)) continue;
      visited.add(node.key);
      for (const reason of waits(node)) {
        if (!reason.target || !waits(reason.target).length) subjects.add(reason.subject);
        if (reason.target) pending.push(reason.target);
      }
    }
    return [...subjects];
  }

  function state(node: WorkNode) {
    if (node.done) return { text: "Done", tone: "success" as const };
    const item = node.item;
    if (item && ownerRequests(item).length) return { text: "Needs you", tone: "warning" as const };
    const worker = item?.derived.worker;
    if (worker?.status === "running" || worker?.status === "initializing") {
      return { text: `Working · ${worker.agent.name ?? worker.agent.id}`, tone: "accent" as const };
    }
    const job = item && liveJob(item);
    if (job) return { text: `Working · ${job.label}`, tone: "accent" as const };
    const reasons = waits(node);
    const wait = reasons.find(({ mode }) => mode === "wait");
    if (wait) return { text: `Waiting on others · ${wait.subject}`, tone: "warning" as const };
    if (reasons.length) return { text: `Starts after ${reasons[0].subject}`, tone: "muted" as const };
    if (item?.derived.answered_wait) return { text: "Answer received", tone: "accent" as const };
    return { text: item ? "Status needs updating" : "Not started", tone: "muted" as const };
  }

  const dependents = new Map<string, Set<string>>();
  for (const node of new Set([...items.values(), ...steps.values()])) {
    for (const { target } of waits(node)) {
      if (!target) continue;
      const titles = dependents.get(target.key) ?? new Set<string>();
      titles.add(node.title);
      dependents.set(target.key, titles);
    }
  }

  return { nodes, waits, state, nextNode, nextTitle, blockers: blockers(nextNode ? [nextNode] : nodes),
    dependents,
    workers: activeGoalWorkers(goal), job: goal.deliverables.filter(({ status }) => status !== "done")
      .map(liveJob).find((job) => job !== undefined) };
}
