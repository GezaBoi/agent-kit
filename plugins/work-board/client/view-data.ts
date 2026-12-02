import type { BoardItem } from "../shared/board";

export function projectItems(items: BoardItem[]) {
  return items.filter(({ status, derived }) => status !== "done" || derived.active);
}

export function recentlyDone<T extends { item: BoardItem }>(rows: T[]) {
  return rows.filter(({ item }) => item.derived.recently_done)
    .sort((a, b) => Date.parse(b.item.done_at ?? b.item.updated_at) - Date.parse(a.item.done_at ?? a.item.updated_at))
    .slice(0, 10);
}

export function visibleQuestion(item: BoardItem, question: BoardItem["questions"][number]) {
  return !question.answer || Date.now() - Date.parse(question.answer.at) < 7 * 86_400_000
    || item.delivery_receipts.some((receipt) => receipt.question_id === question.id
      && receipt.recipients.some(({ status }) => status !== "accepted"));
}
