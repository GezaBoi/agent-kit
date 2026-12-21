import { z } from "zod";
import { repositoryKey, slug, type BoardItem } from "./board";

export const questionTimelineKind = "board-question";
export const questionTimelineVersion = 1;
export const questionTimelineRef = z.object({ repositoryKey, deliverable: slug, questionId: slug });

export function decisionOpen({ answer, resolution, derived, outside_wait, agent_check }: BoardItem["questions"][number]) {
  return !answer && !resolution && !derived?.scheduled && !outside_wait && agent_check?.state !== "checking";
}

export function ownerQuestions(item: BoardItem) {
  return item.questions.filter((question) => question.state === "with_owner" && decisionOpen(question));
}

export function timelineQuestions(items: readonly BoardItem[], repository: string, agentId: string) {
  return items.filter((item) => item.repository_key === repository && item.owner === agentId && item.status !== "done")
    .flatMap((item) => ownerQuestions(item).map((question) => ({
      id: [repository, item.deliverable, question.id].join("/"),
      data: { repositoryKey: repository, deliverable: item.deliverable, questionId: question.id },
    })));
}
