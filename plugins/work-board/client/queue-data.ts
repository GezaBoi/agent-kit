import type { RpcOutput } from "@getpaseo/plugin";
import { mergeApprovalKey, type boardMergeApprovalsRpc, type BoardItem } from "../shared/board";
import type { FileTarget } from "../shared/file-preview";
import type { Repository } from "./data";
import type { goalLabelsByDeliverable } from "./goal-data";
import type { LiveCard } from "./live-questions";
import { laterRows, ownerQuestionOrder, ownerQuestions, questionKey, urgentItemOrder, visibleOwnerWait } from "./view-data";

type Question = BoardItem["questions"][number];
type OwnerWait = NonNullable<BoardItem["owner_wait"]>;
type ItemRow = { repo: Repository; item: BoardItem; key: string };
export type QueueCard = ItemRow & (
  { kind: "question"; question: Question } | { kind: "wait"; wait: OwnerWait }
);
type Approval = RpcOutput<typeof boardMergeApprovalsRpc>["approvals"][number];
export type MergeApprovalCard = ItemRow & { kind: "merge-approval"; approval: Approval; wait: OwnerWait };
type AnswerRow = ItemRow & { question: Question & { answer: NonNullable<Question["answer"]> } };
export type QueueAnswer = AnswerRow & { delivery: string; tone: "success" | "warning"; shipped: boolean };

function recordedAnswer(row: AnswerRow): QueueAnswer {
  const { item, question } = row;
  const receipt = item.delivery_receipts.find((entry) => entry.kind === "answer" && entry.question_id === question.id);
  const primary = receipt?.recipients.find(({ kind }) => kind === "primary");
  return {
    ...row,
    delivery: primary?.status === "accepted" ? `Answered, sent to ${primary.title || primary.agentId}`
      : primary ? "Answered · Delivery unconfirmed"
      : "Answered · No delivery receipt",
    tone: primary?.status === "accepted" ? "success" : "warning",
    shipped: item.status === "done" && !!item.done_at && Date.parse(item.done_at) >= Date.parse(question.answer.at),
  };
}

export function queueItemSummary(repo: Repository, item: BoardItem, labels?: ReturnType<typeof goalLabelsByDeliverable>) {
  return [repo.project, item.title, labels?.get(`${repo.repository_key}/${item.deliverable}`)?.status]
    .filter(Boolean).join(" · ");
}

export function projectQueue(repositories: readonly Repository[], goalLabels?: ReturnType<typeof goalLabelsByDeliverable>) {
  const questions: (QueueCard & { kind: "question" })[] = [];
  const waits: (QueueCard & { kind: "wait" })[] = [];
  const later: (ReturnType<typeof laterRows>[number] & { title: string; target: FileTarget })[] = [];
  const answers: QueueAnswer[] = [];
  for (const repo of repositories) {
    for (const item of repo.items) {
      for (const question of item.questions) {
        if (question.answer) {
          answers.push(recordedAnswer({ repo, item, question: { ...question, answer: question.answer },
            key: questionKey(item, question.id) }));
        }
      }
      if (item.status === "done") continue;
      for (const question of ownerQuestions(item)) {
        questions.push({ kind: "question", repo, item, question, key: questionKey(item, question.id) });
      }
      const wait = visibleOwnerWait(item);
      if (item.derived.waiting_on_you && wait && !wait.question_id) {
        waits.push({ kind: "wait", repo, item, wait, key: questionKey(item, "wait/standalone") });
      }
      for (const row of laterRows(item)) {
        later.push({ ...row, title: queueItemSummary(repo, item, goalLabels),
          target: { scope: { kind: "global" }, repositoryKey: item.repository_key, deliverable: item.deliverable } });
      }
    }
  }
  questions.sort((a, b) => ownerQuestionOrder(a.question, b.question));
  waits.sort((a, b) => urgentItemOrder(a.item, b.item));
  later.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  answers.sort((a, b) => Date.parse(b.question.answer.at) - Date.parse(a.question.answer.at));
  return { cards: [...questions, ...waits], later, answers };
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
