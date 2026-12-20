import { Icon } from "@getpaseo/plugin/client/ui";
import type { ReactNode } from "react";
import { Pressable, ScrollView, Text, View } from "react-native";
import { boardLinkLabels, parseBoardLinks } from "../shared/board-links";
import type { BoardItem } from "../shared/board";
import type { FileTarget } from "../shared/file-preview";
import { BoardText, Choice, itemFileTarget } from "./board-links";
import { queueCardTitle, queueProjectFor, type ActiveQueueCard, type QueueProject } from "./queue-data";
import { Copy, styles, useColors } from "./ui";

export type QueuePager = {
  index: number;
  size: number;
  previous?: () => void;
  next?: () => void;
  disabled?: boolean;
};

export function QueueLayout({ compact, children }: { compact: boolean; children: ReactNode }) {
  return <View style={{ width: "100%", maxWidth: compact ? 620 : 1180, alignSelf: "center", gap: compact ? 12 : 16 }}>
    {children}
  </View>;
}

export function QueueBody({ index, compact, children }: { index?: ReactNode; compact: boolean; children: ReactNode }) {
  return <View style={{ flexDirection: compact ? "column" : "row", alignItems: "stretch", gap: 12, minWidth: 0 }}>
    {index}
    <View style={{ flex: 1, minWidth: 0 }}>{children}</View>
  </View>;
}

export function ProjectDot({ projectKey }: { projectKey: string }) {
  const colors = useColors();
  const palette = [colors.accent, colors.statusSuccess, colors.statusWarning, colors.statusDanger];
  let hash = 0;
  for (const char of projectKey) hash = (Math.imul(hash, 31) + char.charCodeAt(0)) >>> 0;
  return <View accessible={false} style={{ width: 8, height: 8, borderRadius: 4, flexShrink: 0,
    backgroundColor: palette[hash % palette.length] }} />;
}

export function ProjectLabel({ project }: { project: QueueProject }) {
  const colors = useColors();
  return <View style={{ flexDirection: "row", alignItems: "center", gap: 8, minWidth: 0 }}>
    <ProjectDot projectKey={project.key} />
    <Text style={{ flexShrink: 1, color: colors.foreground, fontWeight: "700", fontSize: 15 }}>{project.label}</Text>
  </View>;
}

function PagerButton({ previous, press, disabled }: { previous?: boolean; press?: () => void; disabled?: boolean }) {
  const colors = useColors();
  return <Pressable onPress={press} disabled={disabled || !press} accessibilityRole="button"
    accessibilityLabel={previous ? "Previous request" : "Next request"}
    accessibilityState={{ disabled: disabled || !press }}
    style={({ pressed }) => ({ width: 44, height: 44, borderRadius: 8, alignItems: "center", justifyContent: "center",
      opacity: !press || disabled ? 0.4 : 1, backgroundColor: pressed ? colors.surface2 : "transparent" })}>
    <Icon name={previous ? "ChevronLeft" : "ChevronRight"} size={16} color={colors.foregroundMuted} />
  </Pressable>;
}

export function QueueCardHeader({ project, pager, children }: { project: QueueProject; pager: QueuePager; children?: ReactNode }) {
  const colors = useColors();
  return <View style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between", gap: 8,
    borderBottomWidth: 1, borderColor: colors.border, paddingBottom: 8, minWidth: 0 }}>
    <View style={{ flex: 1, minWidth: 0, gap: 2 }}>
      <ProjectLabel project={project} />
      {children}
    </View>
    <View style={{ flexDirection: "row", alignItems: "center" }}>
      <PagerButton previous press={pager.previous} disabled={pager.disabled} />
      <Text style={{ color: colors.foregroundMuted, fontSize: 12, fontVariant: ["tabular-nums"] }}>
        {pager.index + 1} of {pager.size}
      </Text>
      <PagerButton press={pager.next} disabled={pager.disabled} />
    </View>
  </View>;
}

export function QueueIndex({ cards, projectForCard, selected, disabled, select, compact }: {
  cards: ActiveQueueCard[]; projectForCard: ReadonlyMap<string, QueueProject>;
  selected: string; disabled: boolean; select: (key: string) => void; compact: boolean;
}) {
  const colors = useColors();
  return <View style={{ width: compact ? "100%" : "27%", minWidth: compact ? 0 : 180, maxWidth: compact ? undefined : 270,
    alignSelf: "flex-start", minHeight: 0, borderWidth: 1,
    borderColor: colors.border, borderRadius: 10, padding: 8, gap: 6 }}>
    <Copy heading="item">Requests</Copy>
    <ScrollView nestedScrollEnabled keyboardShouldPersistTaps="handled" style={{ maxHeight: compact ? 168 : 540 }}
      contentContainerStyle={compact ? { flexDirection: "row", flexWrap: "wrap" } : undefined}>
      {cards.map((card) => <QueueRequestRow key={card.key} card={card} project={queueProjectFor(card, projectForCard)}
        active={selected === card.key} disabled={disabled} compact={compact} select={select} colors={colors} />)}
    </ScrollView>
  </View>;
}

export function QueueRequestRow({ card, project, active, disabled, compact, select, colors }: {
  card: ActiveQueueCard; project: QueueProject; active: boolean; disabled: boolean; compact: boolean;
  select: (key: string) => void; colors: ReturnType<typeof useColors>;
}) {
  const headline = queueCardTitle(card);
  const title = boardLinkLabels(headline);
  const target = card.kind === "question" ? itemFileTarget(card.item)
    : card.kind === "live" && card.requestKind === "question" ? { agentId: card.agentId, requestId: card.requestId } : null;
  const linked = Boolean(target && parseBoardLinks(headline).some(({ path, href }) => path || href));
  const width = compact ? "50%" as const : undefined;
  const action = "Select request";
  const control = <Pressable onPress={() => select(card.key)} disabled={disabled}
    accessibilityRole="button" accessibilityState={{ selected: active, disabled }}
    accessibilityLabel={`${linked ? `${action} · ` : ""}${project.label}, ${title}`}
    style={({ pressed }) => ({ flexDirection: "row", alignItems: "flex-start", gap: 7, minHeight: 44,
      width: linked ? undefined : width, padding: 8, borderRadius: 7,
      backgroundColor: active || pressed ? colors.surface2 : "transparent" })}>
    <View style={{ paddingTop: 4 }}><ProjectDot projectKey={project.key} /></View>
    <View style={{ flex: 1, minWidth: 0 }}>
      <Text selectable={Boolean(target) && !linked} numberOfLines={3}
        style={{ color: colors.foreground, fontSize: 13, fontWeight: "600" }}>{linked ? action : title}</Text>
      <Copy tone="muted" lines={1}>{project.label}</Copy>
    </View>
  </Pressable>;
  return linked ? <View style={{ width, minWidth: 0, paddingHorizontal: 8, paddingTop: 8 }}>
    <BoardText heading="item" text={headline} target={target} />
    {control}
  </View> : control;
}

type CountProps = { label: string; count: number };
function Count({ label, count }: CountProps) {
  const colors = useColors();
  return <Text accessibilityLabel={`${count} ${label}`} style={{ minWidth: 20, textAlign: "center",
    color: colors.foregroundMuted, backgroundColor: colors.surface2, paddingHorizontal: 5, borderRadius: 6,
    fontWeight: "700", fontSize: 12, fontVariant: ["tabular-nums"] }}>{count}</Text>;
}

export function QueueCountControl({ label, count, selected, press, projectKey, disabled }: {
  label: string; count?: number;
  selected: boolean; press: () => void; projectKey?: string; disabled?: boolean;
}) {
  const colors = useColors();
  return <Pressable onPress={press} disabled={disabled} accessibilityRole="button"
    accessibilityState={{ selected, disabled }} accessibilityLabel={count ? `${label}, ${count}` : label}
    style={({ pressed }) => ({ flexDirection: "row", flexShrink: 0, alignItems: "center", gap: 6,
      minHeight: 44, paddingHorizontal: 10, borderWidth: 1, borderRadius: 8,
      borderColor: selected ? colors.accent : colors.border, backgroundColor: selected || pressed ? colors.surface2 : colors.surface0 })}>
    {projectKey && <ProjectDot projectKey={projectKey} />}
    <Text style={{ color: colors.foreground, fontSize: 13, fontWeight: selected ? "700" : "500" }}>{label}</Text>
    {!!count && <Count label="requests" count={count} />}
  </Pressable>;
}

export function QueueDisclosure({ label, expanded, press, children, summary, minimumSize = 44,
  expandedIcon = "ChevronDown" }: {
  label: string; expanded: boolean; press: () => void; children: ReactNode; summary?: string; minimumSize?: number;
  expandedIcon?: "ChevronDown" | "ChevronUp";
}) {
  const colors = useColors();
  return <View style={{ borderBottomWidth: 1, borderColor: colors.border }}>
    <Pressable accessibilityRole="button" accessibilityState={{ expanded }} onPress={press}
      accessibilityLabel={summary ? `${label}, ${summary}` : undefined}
      style={({ pressed }) => ({ ...styles.split, minHeight: minimumSize, minWidth: minimumSize, paddingHorizontal: 2,
        backgroundColor: pressed ? colors.surface2 : "transparent" })}>
      <Text style={{ flexShrink: 1, color: colors.foreground, fontWeight: "600" }}>{label}
        {summary && <Text style={{ color: colors.foregroundMuted, fontWeight: "400" }}> · {summary}</Text>}</Text>
      <Icon name={expanded ? expandedIcon : "ChevronRight"} size={16} color={colors.foregroundMuted} />
    </Pressable>
    {expanded && <View style={{ gap: 8, paddingVertical: 8 }}>{children}</View>}
  </View>;
}

export function QueueChoices({ choices, details, target, disabled, answer, selected }: {
  target?: FileTarget;
  choices: readonly string[];
  details?: BoardItem["questions"][number]["choice_details"];
  disabled: boolean;
  selected?: string;
  answer: (index: number) => void;
}) {
  if (!choices.length) return null;
  return <View style={styles.stack}>
    {choices.map((choice, index) => <Choice key={index} text={choice} index={index} target={target}
      recommended={details?.[index]?.recommended} consequence={details?.[index]?.consequence}
      selected={selected === undefined ? undefined : selected === choice}
      disabled={disabled} press={() => answer(index)} />)}
  </View>;
}
