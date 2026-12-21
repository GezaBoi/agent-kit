import type { PluginScreenProps } from "@getpaseo/plugin/client";
import { createContext, useContext, type ReactNode } from "react";
import { Pressable, ScrollView, StyleSheet, Text, TextInput, View } from "react-native";

import { submitOnModifiedEnter, submitShortcutLabel } from "./web-keyboard";

type Appearance = Pick<PluginScreenProps, "layout"> & {
  openScreen?: PluginScreenProps["openScreen"];
  theme: PluginScreenProps["theme"] & { fontSize?: { sm?: number; base?: number; lg?: number; xl?: number } };
};
export const BoardAppearance = createContext<Appearance | null>(null);

export function useAppearance() {
  const appearance = useContext(BoardAppearance);
  if (!appearance) throw new Error("Missing work board appearance.");
  return appearance;
}

export function useColors() {
  return useAppearance().theme.colors;
}

export const styles = StyleSheet.create({
  stack: { gap: 8, minWidth: 0 },
  section: { gap: 12, minWidth: 0 },
  row: { flexDirection: "row", alignItems: "center", flexWrap: "wrap", gap: 8 },
  split: { flexDirection: "row", alignItems: "center", flexWrap: "wrap", justifyContent: "space-between", gap: 8 },
  card: { padding: 14, gap: 9, borderWidth: 1, borderRadius: 10, minWidth: 0 },
});

export function Page({ children }: { children: ReactNode }) {
  const appearance = useContext(BoardAppearance);
  const colors = useColors();
  return <ScrollView
    style={{ flex: 1, backgroundColor: colors.surface0 }}
    contentContainerStyle={{ padding: appearance?.layout.compact ? 14 : 22, gap: 20, paddingBottom: 36 }}
    keyboardShouldPersistTaps="handled"
  >{children}</ScrollView>;
}

export function Copy({ children, tone = "normal", heading, lines, selectable }: {
  children: ReactNode;
  lines?: number;
  selectable?: boolean;
  tone?: "normal" | "muted" | "warning" | "danger" | "success" | "accent";
  heading?: "page" | "section" | "item";
}) {
  const { colors, fontSize } = useAppearance().theme;
  const color = {
    normal: colors.foreground, muted: colors.foregroundMuted, warning: colors.statusWarning,
    danger: colors.statusDanger, success: colors.statusSuccess, accent: colors.accent,
  }[tone];
  const size = heading ? { page: fontSize?.xl ?? 24, section: fontSize?.lg ?? 17, item: fontSize?.base ?? 15 }[heading]
    : tone === "muted" ? fontSize?.sm ?? 13 : fontSize?.base ?? 14;
  return <Text accessibilityRole={heading ? "header" : undefined} numberOfLines={lines} selectable={selectable}
    style={{ color, fontSize: size, lineHeight: size + 5, fontWeight: heading ? "700" : "400", flexShrink: 1 }}>
    {children}
  </Text>;
}

export function radioAccessibility(selected?: boolean, disabled?: boolean) {
  const checked = selected ?? false;
  return {
    accessibilityRole: "radio",
    accessibilityState: { checked, disabled },
    "aria-checked": checked,
  } as const;
}

export function Button({ label, accessibilityLabel, press, disabled, selected, primary, radio, quiet, note, badge, androidTouchTarget, selectable }: {
  label: string;
  accessibilityLabel?: string;
  press: () => void;
  disabled?: boolean;
  selected?: boolean;
  primary?: boolean;
  radio?: boolean;
  quiet?: boolean;
  note?: string;
  badge?: string; androidTouchTarget?: boolean;
  selectable?: boolean;
}) {
  const { layout, theme: { colors, fontSize } } = useAppearance();
  const minimumSize = androidTouchTarget && layout.platform === "android" ? 48 : 44;
  return <Pressable
    accessibilityLabel={accessibilityLabel ?? (note || badge ? [label, badge, note].filter(Boolean).join(", ") : undefined)}
    {...(radio ? radioAccessibility(selected, disabled) : { accessibilityRole: "button", accessibilityState: { disabled, selected } })}
    disabled={disabled}
    onPress={press}
    style={({ pressed }) => ({
      minHeight: minimumSize, minWidth: minimumSize, justifyContent: "center", paddingHorizontal: 11, paddingVertical: 6,
      borderRadius: 8, borderWidth: quiet ? 0 : 1, flexShrink: 1, opacity: disabled ? 0.6 : pressed ? 0.75 : 1,
      backgroundColor: primary ? colors.accent : selected || (quiet && pressed) ? colors.surface2
        : quiet ? "transparent" : colors.surface1,
      borderColor: primary || selected ? colors.accent : colors.border,
    })}
  >
    <View style={badge ? styles.split : undefined}>
      <Text selectable={selectable} style={{ color: primary ? colors.accentForeground : quiet ? colors.foregroundMuted : colors.foreground,
        fontWeight: "600", fontSize: fontSize?.base ?? 13, flexShrink: 1 }}>
        {label}
      </Text>
      {badge && <Text style={{ color: colors.statusSuccess, fontWeight: "700", fontSize: fontSize?.sm ?? 12 }}>{badge}</Text>}
    </View>
    {note && <Copy tone="muted" selectable={selectable}>{note}</Copy>}
  </Pressable>;
}

export function SubmitHint({ compact, action = "send" }: { compact?: boolean; action?: "send" | "confirm" }) {
  const { layout } = useAppearance();
  if (layout.platform !== "web" || layout.compact || compact) return null;
  const shortcut = submitShortcutLabel();
  return shortcut && <Copy tone="muted">{shortcut} to {action}</Copy>;
}

export function Input({ label, value, change, disabled, placeholder = label, focus, singleLine, submit,
  androidTouchTarget, maxLength = singleLine ? 16 : 4000 }: {
  label: string; value: string; change: (value: string) => void; disabled?: boolean;
  placeholder?: string; focus?: (focused: boolean) => void; singleLine?: boolean; submit?: () => void;
  androidTouchTarget?: boolean; maxLength?: number;
}) {
  const { layout, theme: { colors, fontSize } } = useAppearance();
  const singleLineHeight = androidTouchTarget && layout.platform === "android" ? 48 : 44;
  return <TextInput
    accessibilityLabel={label}
    placeholder={placeholder}
    placeholderTextColor={colors.foregroundMuted}
    value={value}
    onChangeText={change}
    onKeyPress={layout.platform === "web" && !singleLine && !disabled && submit
      ? (event) => submitOnModifiedEnter(event, submit) : undefined}
    editable={!disabled}
    onFocus={focus ? () => focus(true) : undefined}
    onBlur={focus ? () => focus(false) : undefined}
    maxLength={maxLength}
    autoCapitalize={singleLine ? "none" : undefined}
    autoCorrect={singleLine ? false : undefined}
    multiline={!singleLine}
    style={{
      color: colors.foreground, backgroundColor: colors.surface0, borderColor: colors.border,
      borderWidth: 1, borderRadius: 8, padding: 10, fontSize: fontSize?.base ?? 14, minHeight: singleLine ? singleLineHeight : 56,
      textAlignVertical: singleLine ? "center" : "top",
    }}
  />;
}

export function Chip({ children, tone = "muted" }: {
  children: ReactNode;
  tone?: "muted" | "danger" | "warning" | "success" | "accent";
}) {
  const colors = useColors();
  return <View style={{ backgroundColor: colors.surface2, borderRadius: 5, paddingHorizontal: 7, paddingVertical: 2, flexShrink: 1 }}>
    <Copy tone={tone}>{children}</Copy>
  </View>;
}

export function Card({ children, stale, muted, highlighted }: {
  children: ReactNode; stale?: boolean; muted?: boolean; highlighted?: boolean;
}) {
  const colors = useColors();
  return <View style={[
    styles.card,
    {
      backgroundColor: muted ? colors.surface0 : colors.surface1,
      borderColor: highlighted ? colors.accent : colors.border,
      borderStyle: stale && !muted ? "dashed" : "solid",
    },
  ]}>{children}</View>;
}

export function age(at: string, now = Date.now()) {
  const minutes = Math.max(0, Math.floor((now - Date.parse(at)) / 60_000));
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  if (minutes < 1440) return `${Math.floor(minutes / 60)}h ago`;
  return `${Math.floor(minutes / 1440)}d ago`;
}
