import { useEffect, useRef, useState } from "react";
import { View } from "react-native";
import type { BoardItem } from "../shared/board";
import { answerControls, emptyAnswerDraft, selectAnswerChoice, type AnswerDraft } from "./answer-draft";
import { Choice, itemFileTarget } from "./board-links";
import { Button, Copy, Input, styles, SubmitHint, useAppearance } from "./ui";
import { answerFormKey } from "./web-keyboard";

export function AnswerForm({ item, question, target, disabled, busy, submit, draft, changeDraft, compact, queue, focus }: {
  item: BoardItem;
  question: BoardItem["questions"][number];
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
  const { choice, other, freeText, needsNote, canSend, send } =
    answerControls(question, item.owner_wait, current, disabled, submit);
  const { layout } = useAppearance();
  const root = useRef<View>(null);

  function select(index: number | "other") {
    if (!disabled && (index === "other" ? question.free_text_allowed : question.choices[index] !== undefined)) {
      change(selectAnswerChoice(current, index));
    }
  }

  useEffect(() => {
    if (layout.platform !== "web" || typeof document === "undefined") return;
    function keys(event: KeyboardEvent) {
      const rootElement = root.current as unknown as HTMLElement | null;
      const element = event.target as HTMLElement | null;
      const inside = rootElement?.contains(element) && rootElement.contains(document.activeElement);
      const editing = Boolean(element?.closest?.("input, textarea, select, [contenteditable]:not([contenteditable=false]), [role=textbox]"));
      answerFormKey(event, Boolean(inside), editing, !queue && !disabled ? select : undefined, canSend ? send : undefined);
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
