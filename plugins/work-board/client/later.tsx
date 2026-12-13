import type { PluginScreenProps } from "@getpaseo/plugin/client";
import { useState } from "react";
import { Pressable, Text, View } from "react-native";
import type { laterRows } from "./view-data";

type Row = ReturnType<typeof laterRows>[number] & { title?: string; open?: () => void };

export function Later({ rows, theme }: { rows: readonly Row[]; theme: PluginScreenProps["theme"] }) {
  const [expanded, setExpanded] = useState(false);
  if (!rows.length) return null;
  const { colors } = theme;
  return <View style={{ gap: 5 }}>
    <Pressable accessibilityRole="button" accessibilityState={{ expanded }}
      onPress={() => setExpanded(!expanded)} style={{ minHeight: 44, justifyContent: "center" }}>
      <Text style={{ color: colors.foreground, fontWeight: "700" }}>Later ({rows.length}) {expanded ? "⌄" : "›"}</Text>
    </Pressable>
    {expanded && rows.map(({ key, title, text, label, open }) => {
      const content = <>
        {title && <Text style={{ color: colors.foreground, fontWeight: "600" }}>{title}</Text>}
        <Text style={{ color: colors.foreground }}>{text}</Text>
        <Text style={{ color: colors.foregroundMuted }}>{label}</Text>
      </>;
      const style = { gap: 4, padding: 8, backgroundColor: colors.surface1, borderRadius: 7 };
      return open
        ? <Pressable key={key} accessibilityRole="link" onPress={open} style={style}>{content}</Pressable>
        : <View key={key} style={style}>{content}</View>;
    })}
  </View>;
}
