import type { BoardItem } from "../shared/board";
import { choiceNeedsNote } from "../shared/question-copy";

type Question = BoardItem["questions"][number];
export type AnswerDraft = { selected: number | "other" | null; text: string; note: string };
export const emptyAnswerDraft: AnswerDraft = { selected: null, text: "", note: "" };

export function answerVersion(question: Question, wait: BoardItem["owner_wait"]) {
  return JSON.stringify([question.id, question.asked_at, question.asked_by, question.text, question.blocks,
    question.headline, question.choices, question.choice_details, question.free_text_allowed,
    question.approval_subject, question.approval_attempt, question.recipient_identity,
    question.choices.map((_, index) => choiceNeedsNote(question, index, wait))]);
}

export function answerDraftKey(host: string, item: BoardItem, question: Question) {
  return JSON.stringify([host, item.repository_key, item.deliverable, answerVersion(question, item.owner_wait)]);
}

export function choiceConsequence(question: Question, index: number, optionNotes?: NonNullable<Question["context"]>["optionNotes"]) {
  const recorded = question.choice_details?.[index]?.consequence;
  const walkthrough = optionNotes?.find(({ optionId }) => optionId === question.choices[index])?.note;
  return walkthrough && recorded && walkthrough !== recorded ? `${recorded}\n${walkthrough}` : recorded || walkthrough;
}

export function answerControls(
  question: Question,
  wait: BoardItem["owner_wait"],
  current: AnswerDraft,
  disabled: boolean,
  submit: (text: string, other?: true, note?: string) => void,
) {
  const { selected, text, note } = current;
  const choice = typeof selected === "number" ? question.choices[selected] : undefined;
  const other = selected === "other" && question.free_text_allowed;
  const freeText = !question.choices.length && question.free_text_allowed;
  const answer = choice ?? ((other || freeText) ? text.trim() : "");
  const explanation = choice !== undefined ? note.trim() : "";
  const needsNote = typeof selected === "number" && choiceNeedsNote(question, selected, wait);
  const canSend = !disabled && Boolean(answer) && answer.length <= 4000 && explanation.length <= 4000
    && !answer.includes("\0") && !explanation.includes("\0") && (!needsNote || Boolean(explanation));
  function send() {
    if (canSend) submit(answer, other ? true : undefined, explanation || undefined);
  }

  return { choice, other, freeText, needsNote, canSend, send };
}

export function selectAnswerChoice(draft: AnswerDraft, selected: AnswerDraft["selected"]): AnswerDraft {
  return { ...draft, selected };
}
