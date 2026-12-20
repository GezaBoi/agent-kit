import { useState, type ReactNode } from "react";
import { View } from "react-native";
import type { FileTarget } from "../shared/file-preview";
import { boardLinkLabels } from "../shared/board-links";
import { BoardLinks } from "./board-links";
import { QueueDisclosure } from "./queue-layout";
import { Copy, styles, useColors } from "./ui";

export function Disclosure({ label, expandedLabel, children, initiallyExpanded = false }: {
  label: string; expandedLabel?: string; children: ReactNode; initiallyExpanded?: boolean;
}) {
  const [expanded, setExpanded] = useState(initiallyExpanded);
  return <QueueDisclosure label={expanded && expandedLabel ? expandedLabel : label} expanded={expanded}
    expandedIcon={expandedLabel ? "ChevronUp" : undefined} press={() => setExpanded(!expanded)}>
    {children}
  </QueueDisclosure>;
}

export function About({ points, title, target }: { points?: string[]; title: string; target: FileTarget }) {
  const key = (text: string) => boardLinkLabels(text).trim().toLowerCase().replace(/[.!?]+$/, "");
  const content = [...new Set(points ?? [])].filter((point) => key(point) !== key(title));
  if (!content.length) return null;
  if (content.length === 1) return <Copy><BoardLinks text={content[0]} target={target} /></Copy>;
  return <View role="list" style={styles.stack}>
    {content.map((point) => <View key={point} role="listitem" style={{ flexDirection: "row", gap: 7 }}>
      <Copy>•</Copy>
      <View style={{ flex: 1, minWidth: 0 }}><Copy><BoardLinks text={point} target={target} /></Copy></View>
    </View>)}
  </View>;
}

export function ProgressLine({ done, total, label }: { done: number; total: number; label: string }) {
  const colors = useColors();
  if (!total) return null;
  return <View accessibilityRole="progressbar" accessibilityLabel={label}
    accessibilityValue={{ min: 0, max: total, now: done }}
    style={{ height: 4, borderRadius: 2, backgroundColor: colors.surface2, overflow: "hidden" }}>
    <View style={{ width: `${100 * done / total}%`, height: "100%", backgroundColor: colors.statusSuccess }} />
  </View>;
}
