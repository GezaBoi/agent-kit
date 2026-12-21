import type { PluginScreenProps } from "@getpaseo/plugin/client";
import { useState } from "react";
import { Pressable, Text, View } from "react-native";
import { boardLinkLabels } from "../shared/board-links";
import type { FileTarget } from "../shared/file-preview";
import { BoardLinks, BoardText } from "./board-links";
import { Disclosure } from "./board-summary";
import { QuestionPreviewLinks, RequestPoints } from "./question-details";
import type { laterRows } from "./view-data";

type Row = ReturnType<typeof laterRows>[number] & { title?: string; target?: FileTarget; open?: () => void };

export function Later({ rows, theme }: { rows: readonly Row[]; theme: PluginScreenProps["theme"] }) {
  const [expanded, setExpanded] = useState(false);
  if (!rows.length) return null;
  const { colors } = theme;
  return <View style={{ gap: 5 }}>
    <Pressable accessibilityRole="button" accessibilityState={{ expanded }}
      onPress={() => setExpanded(!expanded)} style={{ minHeight: 44, justifyContent: "center" }}>
      <Text style={{ color: colors.foreground, fontWeight: "700" }}>Later ({rows.length}) {expanded ? "⌄" : "›"}</Text>
    </Pressable>
    {expanded && rows.map((row) => <LaterRow key={row.key} row={row} theme={theme} />)}
  </View>;
}

export function LaterRow({ row: { title, headline, details, parts, label, open, target, preview, reviewUrl }, theme }: {
  row: Row; theme: PluginScreenProps["theme"];
}) {
  const { colors } = theme;
  return <View style={{ gap: 4, padding: 8, backgroundColor: colors.surface1, borderRadius: 7 }}>
    {title && (open
      ? <Pressable accessibilityRole="link" onPress={open} style={{ minHeight: 36, justifyContent: "center" }}>
        <Text style={{ color: colors.foreground, fontWeight: "600" }}>{boardLinkLabels(title)} ›</Text>
      </Pressable>
      : <Text style={{ color: colors.foreground, fontWeight: "600" }}><BoardLinks text={title} target={target} /></Text>)}
    <BoardText text={headline} target={target} />
    {target && <RequestPoints parts={parts} target={target} />}
    <Text style={{ color: colors.foregroundMuted }}>{label}</Text>
    {details && <Disclosure label="Background">
      <BoardText text={details} target={target} />
    </Disclosure>}
    <QuestionPreviewLinks preview={preview} reviewUrl={reviewUrl} />
  </View>;
}
