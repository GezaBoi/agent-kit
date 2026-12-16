import { useState } from "react";
import { View } from "react-native";
import { Button, Copy, Input, styles, SubmitHint } from "./ui";

export function ChoiceNote({ choice, disabled, submit, cancel, focus }: {
  choice: string; disabled: boolean; submit: (note: string) => void; cancel: () => void;
  focus?: (focused: boolean) => void;
}) {
  const [note, setNote] = useState("");
  const label = choice.toLowerCase() === "revise" ? "What should change?" : "Why this choice?";
  const ready = Boolean(note.trim()) && !note.includes("\0") && !disabled;
  const send = () => { if (ready) submit(note.trim()); };
  return <View style={styles.stack}>
    <Copy>{label}</Copy>
    <Input label={label} placeholder="Write a short explanation" value={note} change={setNote}
      disabled={disabled} submit={send} focus={focus} />
    <View style={styles.row}>
      <Button primary label={`Send ${choice}`} disabled={!ready} press={send} />
      <Button label="Cancel" disabled={disabled} press={cancel} />
    </View>
    <SubmitHint />
  </View>;
}
