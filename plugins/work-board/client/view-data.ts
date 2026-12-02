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
  if (!question.answer) return "open";
  if (question.resolution) return followedUp ? "followed-up" : "resolved";
  return now - Date.parse(question.answer.at) >= waitingWarningMs ? "overdue" : "waiting";
}

export function openQuestions(item: BoardItem) {
  return item.questions.filter(({ answer }) => !answer);
}

export function overdueQuestions(item: BoardItem, now: number) {
  return item.questions.filter((question) => questionState(question, now) === "overdue");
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
