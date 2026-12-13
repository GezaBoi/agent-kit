import type { ReactNode } from "react";
import { View } from "react-native";
import { Button, styles } from "./ui";

export function QueueLayout({ compact, children }: { compact: boolean; children: ReactNode }) {
  return <View style={{ width: "100%", maxWidth: 620, alignSelf: "center", gap: compact ? 12 : 16 }}>
    {children}
  </View>;
}

export function QueueChoices({ choices, disabled, answer }: {
  choices: readonly string[]; disabled: boolean; answer: (choice: string) => void;
}) {
  if (!choices.length) return null;
  return <View style={styles.stack}>
    {choices.map((choice, index) => <Button key={index} label={`${index + 1}. ${choice}`}
      disabled={disabled} press={() => answer(choice)} />)}
  </View>;
}
