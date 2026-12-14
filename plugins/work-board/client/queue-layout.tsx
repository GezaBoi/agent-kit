import type { ReactNode } from "react";
import { View } from "react-native";
import type { FileTarget } from "../shared/file-preview";
import { Choice } from "./board-links";
import { styles } from "./ui";

export function QueueLayout({ compact, children }: { compact: boolean; children: ReactNode }) {
  return <View style={{ width: "100%", maxWidth: 620, alignSelf: "center", gap: compact ? 12 : 16 }}>
    {children}
  </View>;
}

export function QueueChoices({ choices, target, disabled, answer }: {
  target?: FileTarget;
  choices: readonly string[]; disabled: boolean; answer: (choice: string) => void;
}) {
  if (!choices.length) return null;
  return <View style={styles.stack}>
    {choices.map((choice, index) => <Choice key={index} text={choice} index={index} target={target}
      disabled={disabled} press={() => answer(choice)} />)}
  </View>;
}
