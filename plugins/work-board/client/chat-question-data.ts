import type { BoardItem } from "../shared/board";
import { ownerQuestions, questionKey } from "./view-data";

export function chatQuestions(items: readonly BoardItem[], agentId: string, shown: ReadonlySet<string>) {
  return items.filter((item) => item.owner === agentId).flatMap((item) => {
    const pending = item.status === "done" ? [] : ownerQuestions(item);
    const answered = item.questions.filter((question) => question.answer && shown.has(questionKey(item, question.id)));
    return [...pending, ...answered].map((question) => ({ item, question, key: questionKey(item, question.id) }));
  });
}
