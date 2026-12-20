import { useEffect, useRef, useState } from "react";
import { View } from "react-native";
import type { BoardItem } from "../shared/board";
import { choiceNeedsNote } from "../shared/question-copy";
import { Choice, itemFileTarget } from "./board-links";
import { Button, Copy, Input, styles, SubmitHint, useAppearance } from "./ui";
import { submitOnModifiedEnter } from "./web-keyboard";

type Question = BoardItem["questions"][number];
export type AnswerDraft = { selected: number | "other" | null; text: string; note: string };
export const emptyAnswerDraft: AnswerDraft = { selected: null, text: "", note: "" };

export function answerVersion(question: Question, wait: BoardItem["owner_wait"]) {
  return JSON.stringify([question.id, question.asked_at, question.asked_by, question.text, question.blocks,
    question.headline, question.choices, question.choice_details, question.free_text_allowed,
    question.approval_subject, question.approval_attempt, question.recipient_identity,
    question.choices.map((_, index) => choiceNeedsNote(question, index, wait))]);
}

export function AnswerForm({ item, question, target, disabled, busy, submit, draft, changeDraft, compact, queue, focus }: {
  item: BoardItem;
  question: Question;
  target: ReturnType<typeof itemFileTarget>;
  disabled: boolean;
  busy: boolean;
  submit: (text: string, other?: true, note?: string) => void;
  draft?: AnswerDraft;
  changeDraft?: (draft: AnswerDraft) => void;
  compact?: boolean;
  queue?: boolean;
  focus?: (focused: boolean) => void;
}) {
  const [local, setLocal] = useState(emptyAnswerDraft);
  const current = draft ?? local;
  const change = changeDraft ?? setLocal;
  const { selected, text, note } = current;
  const choice = typeof selected === "number" ? question.choices[selected] : undefined;
  const other = selected === "other" && question.free_text_allowed;
  const freeText = !question.choices.length && question.free_text_allowed;
  const answer = choice ?? ((other || freeText) ? text.trim() : "");
  const explanation = choice !== undefined ? note.trim() : "";
  const needsNote = typeof selected === "number" && choiceNeedsNote(question, selected, item.owner_wait);
  const canSend = !disabled && Boolean(answer) && answer.length <= 4000 && explanation.length <= 4000
    && !answer.includes("\0") && !explanation.includes("\0") && (!needsNote || Boolean(explanation));
  const { layout } = useAppearance();
  const root = useRef<View>(null);

  function select(index: number | "other") {
    if (!disabled) change({ ...current, selected: index });
  }

  function send() {
    if (canSend) submit(answer, other ? true : undefined, explanation || undefined);
  }

  useEffect(() => {
    if (layout.platform !== "web" || typeof document === "undefined") return;
    function keys(event: KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
      const element = event.target as HTMLElement | null;
      const inside = (root.current as unknown as HTMLElement | null)?.contains(element);
      const editing = element?.closest("input, textarea, select, [contenteditable]:not([contenteditable=false]), [role=textbox]");
      if (!inside && (!queue || editing)) return;
      if (event.key === "Enter" && canSend) {
        submitOnModifiedEnter({ nativeEvent: event, preventDefault: () => event.preventDefault() }, send);
      } else if (!queue && !disabled && !editing && !event.repeat && !event.ctrlKey && !event.metaKey
        && !event.altKey && !event.shiftKey && /^[1-9]$/.test(event.key)) {
        const index = Number(event.key) - 1;
        if (index >= question.choices.length) return;
        event.preventDefault();
        select(index);
      }
    }
    document.addEventListener("keydown", keys);
    return () => document.removeEventListener("keydown", keys);
  });

  return <View ref={root} style={styles.stack}>
    {question.choices.length > 0 && <View accessibilityRole="radiogroup" accessibilityLabel="Your answer" style={styles.stack}>
      {question.choices.map((label, index) => <Choice key={index} text={label} target={target}
        index={queue ? index : undefined} selected={selected === index} disabled={disabled} radio androidTouchTarget
        recommended={question.choice_details?.[index]?.recommended} consequence={question.choice_details?.[index]?.consequence}
        press={() => select(index)} />)}
      {question.free_text_allowed && <Button label="Other" selected={other} disabled={disabled}
        radio androidTouchTarget press={() => select("other")} />}
    </View>}
    {(other || freeText) && <Input label="Your answer" value={text} focus={focus} disabled={disabled} androidTouchTarget
      change={(value) => change({ ...current, text: value })} submit={canSend ? send : undefined} />}
    {choice !== undefined && <>
      <Copy>{needsNote ? "Add a note (required)" : "Add a note (optional)"}</Copy>
      <Input label="Answer note" placeholder="Rationale or next steps" value={note} focus={focus} disabled={disabled}
        change={(value) => change({ ...current, note: value })} submit={canSend ? send : undefined} />
    </>}
    <View style={styles.row}>
      <Button label={busy ? "Sending…" : "Send answer"} primary androidTouchTarget disabled={!canSend} press={send} />
      <SubmitHint compact={compact} />
    </View>
  </View>;
}
