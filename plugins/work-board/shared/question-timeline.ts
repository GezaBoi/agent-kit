import { z } from "zod";
import { repositoryKey, slug, type BoardItem } from "./board";

export const questionTimelineKind = "board-question";
export const questionTimelineVersion = 1;
export const questionTimelineRef = z.object({ repositoryKey, deliverable: slug, questionId: slug });

export function ownerQuestions(item: BoardItem) {
  return item.questions.filter(({ state, derived, agent_check, outside_wait, answer, resolution }) =>
    state === "with_owner" && !answer && !resolution && !outside_wait && !derived?.scheduled && agent_check?.state !== "checking");
}

export function timelineQuestions(items: readonly BoardItem[], repository: string, agentId: string) {
  return items.filter((item) => item.repository_key === repository && item.owner === agentId && item.status !== "done")
    .flatMap((item) => ownerQuestions(item).map((question) => ({
      id: [repository, item.deliverable, question.id].join("/"),
      data: { repositoryKey: repository, deliverable: item.deliverable, questionId: question.id },
    })));
}
