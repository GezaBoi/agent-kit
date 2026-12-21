import type { RpcOutput } from "@getpaseo/plugin";
import { mergeApprovalKey, type boardMergeApprovalsRpc, type BoardItem, type GoalRepository } from "../shared/board";
import { boardLinkLabels, repeatsBoardText } from "../shared/board-links";
import { ownerRequestCopy, questionCopy } from "../shared/question-copy";
import type { FileTarget } from "../shared/file-preview";
import type { BoardList, Repository, QueueWorkspace } from "./data";
import { goalReviews, type goalLabelsByDeliverable } from "./goal-data";
import type { LiveDirectory } from "./live-question-directory";
import type { LiveCard } from "./live-questions";
import { laterRows, outsideCheckInDue, ownerAttentionCount, ownerRequests, ownerQuestionSince, questionKey, urgentItemOrder } from "./view-data";

export { questionCopy } from "../shared/question-copy";

type Question = BoardItem["questions"][number];
type OwnerWait = NonNullable<BoardItem["owner_wait"]>;
type ItemRow = { repo: Repository; item: BoardItem; key: string };
export type QueueCard = ItemRow & (
  { kind: "question"; question: Question; since: string } | { kind: "wait"; wait: OwnerWait }
);
type QueueQuestion = Extract<QueueCard, { kind: "question" }>;
export type QueueOutside = ItemRow & {
  project: QueueProject;
  wait: NonNullable<BoardItem["waiting_on_others"]>[number];
  question?: Question;
};
type Approval = RpcOutput<typeof boardMergeApprovalsRpc>["approvals"][number];
export type MergeApprovalCard = ItemRow & { kind: "merge-approval"; approval: Approval; wait: OwnerWait };
type AnswerRow = ItemRow & { question: Question & { answer: NonNullable<Question["answer"]> } };
export type QueueAnswer = AnswerRow & { delivery: string; tone: "success" | "warning"; shipped: boolean };
type QueueResolution = ItemRow & { question: Question & { resolution: NonNullable<Question["resolution"]> } };
export type QueueHistory = QueueAnswer | QueueResolution;
export type ActiveQueueCard = QueueCard | MergeApprovalCard | LiveCard;
export type QueueProject = { key: string; label: string };
const unknownProject: QueueProject = { key: "unknown", label: "Unknown project" };

export function requestedApprovalCard(cards: readonly ActiveQueueCard[], request: {
  repositoryKey: string; deliverable: string; number: number;
}, checked: boolean) {
  const matching = cards.filter((card) => card.kind !== "live" && card.kind !== "question"
    && card.item.repository_key === request.repositoryKey && card.item.deliverable === request.deliverable
    && card.wait.pr_number === request.number);
  return matching.find(({ kind }) => kind === "merge-approval") ?? (checked ? matching[0] : undefined);
}

function recordedAnswer(row: AnswerRow): QueueAnswer {
  const { item, question } = row;
  const receipt = item.delivery_receipts.find((entry) => entry.kind === "answer" && entry.question_id === question.id);
  const primary = receipt?.recipients.find(({ kind }) => kind === "primary");
  return {
    ...row,
    delivery: primary?.status === "accepted" ? "Answer sent"
      : primary ? "Answered · Delivery unconfirmed"
      : "Answered · No delivery receipt",
    tone: primary?.status === "accepted" ? "success" : "warning",
    shipped: item.status === "done" && !!item.done_at && Date.parse(item.done_at) >= Date.parse(question.answer.at),
  };
}

export function projectQueue(repositories: readonly Repository[], goalLabels?: ReturnType<typeof goalLabelsByDeliverable>) {
  const questions: QueueQuestion[] = [];
  const checking: QueueQuestion[] = [];
  const waits: (QueueCard & { kind: "wait" })[] = [];
  const later: (ReturnType<typeof laterRows>[number] & { title: string; target: FileTarget; project: QueueProject })[] = [];
  const answers: QueueAnswer[] = [];
  const resolved: QueueResolution[] = [];
  const outside: QueueOutside[] = [];
  for (const repo of repositories) {
    for (const item of repo.items) {
      for (const question of item.questions) {
        if (question.answer) {
          answers.push(recordedAnswer({ repo, item, question: { ...question, answer: question.answer },
            key: questionKey(item, question.id) }));
        } else if (question.resolution) {
          resolved.push({ repo, item, question: { ...question, resolution: question.resolution },
            key: questionKey(item, question.id) });
        } else if (!question.outside_wait && question.agent_check?.state === "checking" && item.status !== "done") {
          checking.push({ kind: "question", repo, item, question, since: ownerQuestionSince(question), key: questionKey(item, question.id) });
        }
      }
      if (item.status === "done") continue;
      for (const wait of item.waiting_on_others ?? []) {
        const question = item.questions.find(({ id }) => id === wait.question_id);
        outside.push({ repo, item, project: boardProject(repo), wait, question,
          key: questionKey(item, wait.question_id ?? "outside/standalone") });
      }
      for (const request of ownerRequests(item)) {
        if (request.question) {
          questions.push({ kind: "question", repo, item, question: request.question, since: request.since,
            key: questionKey(item, request.question.id) });
        } else {
          waits.push({ kind: "wait", repo, item, wait: request.wait, key: questionKey(item, "wait/standalone") });
        }
      }
      for (const row of laterRows(item)) {
        const status = goalLabels?.get(`${repo.repository_key}/${item.deliverable}`)?.status;
        const title = [repo.project, !repeatsBoardText(row.headline, item.title) && item.title, status]
          .filter(Boolean).join(" · ");
        const details = repeatsBoardText(item.title, row.details) || repeatsBoardText(row.headline, row.details) ? "" : row.details;
        later.push({ ...row, title, details, project: boardProject(repo),
          target: { scope: { kind: "global" }, repositoryKey: item.repository_key, deliverable: item.deliverable } });
      }
    }
  }
  questions.sort((a, b) => Date.parse(a.since) - Date.parse(b.since));
  waits.sort((a, b) => urgentItemOrder(a.item, b.item));
  later.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  answers.sort((a, b) => Date.parse(b.question.answer.at) - Date.parse(a.question.answer.at));
  const history: QueueHistory[] = [...answers, ...resolved];
  const stamp = ({ question }: QueueHistory) => Date.parse(question.answer?.at ?? question.resolution?.at ?? "");
  history.sort((a, b) => stamp(b) - stamp(a));
  checking.sort((a, b) => Date.parse(a.since) - Date.parse(b.since));
  outside.sort((a, b) => Date.parse(a.wait.next_check_in_at) - Date.parse(b.wait.next_check_in_at)
    || a.key.localeCompare(b.key));
  return { cards: [...prioritizeOwnerWait(questions), ...waits], later, checking, answers, history, outside };
}

// Keep each deliverable's chronological slots, with its linked request first.
function prioritizeOwnerWait(questions: QueueQuestion[]) {
  const groups = new Map<BoardItem, QueueQuestion[]>();
  for (const card of questions) {
    const group = groups.get(card.item) ?? [];
    groups.set(card.item, group);
    group.push(card);
  }
  for (const [item, group] of groups) {
    const linked = group.findIndex(({ question }) => question.id === item.owner_wait?.question_id);
    if (linked > 0) group.unshift(...group.splice(linked, 1));
  }
  const positionByItem = new Map<BoardItem, number>();
  return questions.map(({ item }) => {
    const index = positionByItem.get(item) ?? 0;
    positionByItem.set(item, index + 1);
    return groups.get(item)![index];
  });
}

function boardProject(repo: Repository): QueueProject {
  return { key: repo.repository_key, label: repo.project };
}

export function queueProjectFor(card: ActiveQueueCard, projects: ReadonlyMap<string, QueueProject>) {
  const key = card.kind === "merge-approval" ? questionKey(card.item, "wait/standalone") : card.key;
  return projects.get(key) ?? (card.kind === "live" ? unknownProject : boardProject(card.repo));
}

export function queueAttention(
  repositories: readonly Repository[],
  workspaces: readonly QueueWorkspace[],
  cards: readonly ActiveQueueCard[],
  later: ReturnType<typeof projectQueue>["later"],
  outside: readonly QueueOutside[] = [],
  now = Date.now(),
  reviews: ReturnType<typeof goalReviews> = [],
) {
  const byWorkspace = new Map<string, number>();
  const byKey = new Map(repositories.map((repo) => [repo.repository_key, repo]));
  const byProjectId = new Map<string, Repository | null>();
  const workspaceById = new Map(workspaces.map((row) => [row.workspaceId, row]));
  const checkoutKey = (repositoryKey: string, cwd: string) => JSON.stringify([repositoryKey, cwd]);
  const byCheckout = new Map<string, string | null>();
  for (const repo of repositories) {
    if (repo.projectId) byProjectId.set(repo.projectId, byProjectId.has(repo.projectId) ? null : repo);
  }
  for (const { repositoryKey, cwd, workspaceId } of workspaces) {
    const key = checkoutKey(repositoryKey, cwd);
    byCheckout.set(key, byCheckout.has(key) ? null : workspaceId);
  }
  function workspaceId(card: ActiveQueueCard) {
    return card.kind === "live" ? card.workspaceId
      : byCheckout.get(checkoutKey(card.repo.repository_key, card.item.worktree));
  }
  const projects = new Map<string, QueueProject & { waiting: number; later: number; outside: number }>();
  const projectForCard = new Map<string, QueueProject>();
  function count(project: QueueProject, tab: "waiting" | "later" | "outside") {
    const row = projects.get(project.key) ?? { ...project, waiting: 0, later: 0, outside: 0 };
    row[tab]++;
    projects.set(project.key, row);
  }
  for (const card of cards) {
    const workspace = workspaceId(card);
    let project: QueueProject;
    if (card.kind === "live") {
      const match = workspace && workspaceById.get(workspace);
      const repo = (match ? byKey.get(match.repositoryKey) : undefined)
        ?? (card.projectKey ? byProjectId.get(card.projectKey) : undefined);
      project = repo ? boardProject(repo) : card.projectKey
        ? { key: `paseo:${card.projectKey}`, label: card.project || unknownProject.label }
        : unknownProject;
    } else project = boardProject(card.repo);
    projectForCard.set(card.key, project);
    count(project, "waiting");
    if (workspace) byWorkspace.set(workspace, (byWorkspace.get(workspace) ?? 0) + 1);
  }
  for (const { project } of later) count(project, "later");
  let dueOutside = 0;
  for (const { project, repo, item, wait } of outside) {
    count(project, "outside");
    if (!outsideCheckInDue(wait, now)) continue;
    count(project, "waiting");
    dueOutside++;
    const workspace = byCheckout.get(checkoutKey(repo.repository_key, item.worktree));
    if (workspace) byWorkspace.set(workspace, (byWorkspace.get(workspace) ?? 0) + 1);
  }
  const reviewedProjects = new Map(reviews.map(({ repo }) => [repo.repository_key, repo]));
  for (const repo of reviewedProjects.values()) {
    count({ key: repo.repository_key, label: repo.project }, "waiting");
    const workspace = byCheckout.get(checkoutKey(repo.repository_key, repo.cwd));
    if (workspace) byWorkspace.set(workspace, (byWorkspace.get(workspace) ?? 0) + 1);
  }
  return { waiting: ownerAttentionCount(cards.length, dueOutside, reviews.length),
    later: later.length, projects: [...projects.values()],
    projectForCard, byWorkspace };
}

const emptyBoard: BoardList = { repositories: [] };
const emptyGoals: readonly GoalRepository[] = [];
export const offlineLive: LiveDirectory = { cards: [], complete: false };

export function queueConnectionState(
  online: boolean, board: { isSuccess: boolean; isPending: boolean; isFetching: boolean }, live: LiveDirectory,
) {
  if (!online) return "offline";
  if (board.isSuccess && live.complete && !live.error) return "ready";
  if (board.isPending || board.isFetching || (!live.complete && !live.error)) return "loading";
  return "incomplete";
}

type QueueModel = {
  projection: ReturnType<typeof projectQueue>;
  boardCards: readonly QueueCard[];
  attention: ReturnType<typeof queueAttention>;
  nextOutsideAt: number;
  goalRepos: readonly GoalRepository[];
  reviews: ReturnType<typeof goalReviews>;
};

const boardProjections = new WeakMap<BoardList, ReturnType<typeof projectQueue>>();
const sourceModels = new WeakMap<BoardList, WeakMap<LiveDirectory, QueueModel>>();

// All rows on a host receive the same immutable query response and live snapshot.
export function queueSourceModel(board: BoardList = emptyBoard, live: LiveDirectory, online = true, now = Date.now(),
  goalRepos: readonly GoalRepository[] = emptyGoals,
): QueueModel {
  if (!online) live = offlineLive;
  let byLive = sourceModels.get(board);
  if (!byLive) {
    byLive = new WeakMap();
    sourceModels.set(board, byLive);
  }
  const cached = byLive.get(live);
  if (cached && cached.goalRepos === goalRepos && now < cached.nextOutsideAt) return cached;
  let projection = boardProjections.get(board);
  if (!projection) {
    projection = projectQueue(board.repositories);
    boardProjections.set(board, projection);
  }
  const boardCards = projection.cards;
  const reviews = goalReviews(goalRepos);
  const attention = queueAttention(board.repositories, board.workspaces ?? [], mergeQueue(boardCards, live.cards),
    projection.later, projection.outside, now, reviews);
  const nextOutsideAt = projection.outside.map(({ wait }) => Date.parse(wait.next_check_in_at))
    .find((at) => at > now) ?? Infinity;
  const model = { projection, boardCards, attention, nextOutsideAt, goalRepos, reviews };
  byLive.set(live, model);
  return model;
}

export const checkOutcome: Record<NonNullable<Question["agent_check"]>["state"], string> = {
  checking: "Being checked",
  confirmed: "Still needed",
  unconfirmed: "Agent did not confirm",
  no_agent: "No agent",
};

export function queueCardTitle(card: ActiveQueueCard) {
  if (card.kind === "live") return card.form
    ? ownerRequestCopy(card.form.fields[0]?.question ?? card.title, "Review the live question").headline
    : ownerRequestCopy(card.title, "Review the live request").headline;
  if (card.kind === "merge-approval") return ownerRequestCopy(card.wait.reason, "Approve merge").headline;
  return queueRequestCopy(card).headline;
}

export function queueRequestCopy(card: QueueCard) {
  const fallback = `Review the request for ${boardLinkLabels(card.item.title)}`;
  return card.kind === "question" ? questionCopy(card.question, fallback)
    : { ...ownerRequestCopy(card.wait.reason, fallback), parts: [] };
}

export function mergeQueue(cards: readonly QueueCard[], live: readonly LiveCard[], approvals: readonly Approval[] = []) {
  const approvalByWait = new Map(approvals.map((approval) => [
    `${approval.repositoryKey}/${approval.deliverable}`, approval,
  ]));
  const waits: (QueueCard | MergeApprovalCard)[] = cards.flatMap((card): (QueueCard | MergeApprovalCard)[] => {
    if (card.kind !== "wait") return [];
    const approval = approvalByWait.get(`${card.item.repository_key}/${card.item.deliverable}`);
    if (!approval || approval.number !== card.wait.pr_number || approval.revision !== card.item.updated_at) return [card];
    return [{ ...card, kind: "merge-approval", approval, key: `approve/${mergeApprovalKey(approval)}` }];
  });
  return [
    ...cards.filter(({ kind }) => kind === "question"),
    ...live.filter(({ requestKind }) => requestKind === "question"),
    ...live.filter(({ requestKind }) => requestKind !== "question"),
    ...waits,
  ];
}

export function queueTurn<T extends { key: string }>(cards: readonly T[], skipped: ReadonlySet<string>) {
  const card = cards.find(({ key }) => !skipped.has(key));
  const skippedCount = cards.filter(({ key }) => skipped.has(key)).length;
  return { card, skippedCount };
}

type DayRepository = {
  items: readonly (Pick<BoardItem, "status" | "done_at"> & { questions: readonly Pick<Question, "answer">[] })[];
};

export function queueToday(repositories: readonly DayRepository[], now: number, timeZone: string) {
  const localDate = new Intl.DateTimeFormat("en", { timeZone, year: "numeric", month: "numeric", day: "numeric" });
  const today = localDate.format(now);
  function isToday(at: string | null | undefined) {
    return !!at && localDate.format(new Date(at)) === today;
  }
  let answered = 0;
  let shipped = 0;
  for (const { items } of repositories) {
    for (const item of items) {
      answered += item.questions.filter(({ answer }) => isToday(answer?.at)).length;
      if (item.status === "done" && isToday(item.done_at)) shipped++;
    }
  }
  return { answered, shipped };
}

export const choiceActions = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
  .map((number) => `queue.${number}`);
export const queueActionScope = "board-queue";
