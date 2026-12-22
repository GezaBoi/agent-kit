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

export function isQueueOnlyQuestion(deliverable: string, questionId: string) {
  return deliverable === "design-enrollment" && questionId === "q-design";
}

export function questionPlacementId({ repositoryKey, deliverable, questionId }: z.infer<typeof questionTimelineRef>) {
  return [repositoryKey, deliverable, questionId].join("/");
}

function timelineQuestion(repositoryKey: string, deliverable: string, questionId: string) {
  const data = { repositoryKey, deliverable, questionId };
  return {
    id: questionPlacementId(data), data,
  };
}

export function timelineQuestions(items: readonly BoardItem[], repository: string, agentId: string) {
  return items.filter((item) => item.repository_key === repository && item.owner === agentId && item.status !== "done")
    .flatMap((item) => ownerQuestions(item)
      .filter(({ id }) => !isQueueOnlyQuestion(item.deliverable, id))
      .map(({ id }) => timelineQuestion(repository, item.deliverable, id)));
}

export function walkthroughQuestion(items: readonly BoardItem[], repository: string, deliverable: string, questionId: string, turnId: string) {
  if (isQueueOnlyQuestion(deliverable, questionId)) return [];
  const item = items.find((row) => row.repository_key === repository && row.deliverable === deliverable && row.status !== "done");
  return item && ownerQuestions(item).some(({ id }) => id === questionId)
    ? [{ ...timelineQuestion(repository, deliverable, questionId), id: `walkthrough/${turnId}` }] : [];
}
