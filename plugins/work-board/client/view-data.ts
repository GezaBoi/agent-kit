import type { BoardItem } from "../shared/board";

type Question = BoardItem["questions"][number];
const waitingWarningMs = 2 * 60 * 60_000;

export function projectItems(items: BoardItem[]) {
  return items.filter(({ status, derived }) => status !== "done" || derived.active);
}

export function recentlyDone<T extends { item: BoardItem }>(rows: T[]) {
  return rows.filter(({ item }) => item.derived.recently_done)
    .sort((a, b) => Date.parse(b.item.done_at ?? b.item.updated_at) - Date.parse(a.item.done_at ?? a.item.updated_at))
    .slice(0, 10);
}

export function questionState(question: Question, now: number, followedUp = false) {
  if (question.state === "resolved" && followedUp) return "followed-up";
  if (question.state === "answered" && question.answer) {
    return now - Date.parse(question.answer.at) >= waitingWarningMs ? "overdue" : "waiting";
  }
  return question.state;
}

export function ownerQuestions(item: BoardItem) {
  return item.questions.filter(({ state }) => state === "with_owner");
}

export function visibleOwnerWait(item: BoardItem) {
  return item.derived.owner_wait_suppressed ? null : item.owner_wait;
}

export const overviewAnswerMutationKey = (hostId: string) => ["work-board", hostId, "overview-answer"] as const;

export function questionKey(item: BoardItem, questionId: string) {
  return `${item.repository_key}/${item.deliverable}/${questionId}`;
}

export function answerFeedback(item: BoardItem, recent: ReadonlySet<unknown>) {
  const visible = new Map<string, boolean>();
  for (const receipt of item.delivery_receipts) {
    const questionId = receipt.question_id;
    if (receipt.kind !== "answer" || !questionId) continue;
    const showAccepted = recent.has(questionKey(item, questionId));
    if (showAccepted || receipt.recipients.some(({ status }) => status !== "accepted")) {
      visible.set(questionId, showAccepted);
    }
  }
  return Array.from(visible, ([questionId, showAccepted]) => ({ questionId, showAccepted }));
}

export function questionThreads(questions: Question[]) {
  const ids = new Set(questions.map(({ id }) => id));
  const children = new Map(questions.flatMap((question) =>
    question.follow_up_to ? [[question.follow_up_to, question] as const] : []));
  const roots = questions.filter(({ follow_up_to }) => !follow_up_to || !ids.has(follow_up_to));
  const threads = roots.map((root) => {
    const thread = [root];
    for (let child = children.get(root.id); child; child = children.get(child.id)) {
      thread.push(child);
    }
    return thread;
  });
  return threads.sort((a, b) => Number(Boolean(a.at(-1)?.answer)) - Number(Boolean(b.at(-1)?.answer)));
}

export function overdueThreads(item: BoardItem, now: number) {
  return questionThreads(item.questions).filter((thread) =>
    thread.some((question) => questionState(question, now) === "overdue"));
}
