import { openExternalUrl, type PluginScreenParams } from "@getpaseo/plugin/client";
import { Text, View } from "react-native";
import { boardLinkLabels, parseBoardLinks } from "../shared/board-links";
import type { BoardItem, BoardScope } from "../shared/board";
import type { FileTarget } from "../shared/file-preview";
import { fileScreenId } from "./scope";
import { Button, Copy, styles, useAppearance } from "./ui";

export function itemFileTarget(item: BoardItem, scope: BoardScope = { kind: "global" }): FileTarget {
  return { scope, repositoryKey: item.repository_key, deliverable: item.deliverable };
}

function locationParams(target: FileTarget): PluginScreenParams {
  if ("agentId" in target) return { agentId: target.agentId, requestId: target.requestId };
  const { scope, repositoryKey } = target;
  const params: PluginScreenParams = { scope: scope.kind, repositoryKey };
  if ("deliverable" in target) params.deliverable = target.deliverable;
  else params.goalId = target.goalId;
  if (scope.kind === "workspace") params.workspaceId = scope.workspaceId;
  if (scope.kind === "project") params.projectId = scope.projectId;
  return params;
}

export function BoardLinks({ text, target, documentLabels }: {
  text: string; target?: FileTarget | null; documentLabels?: boolean;
}) {
  const { theme, openScreen } = useAppearance();
  return <>{parseBoardLinks(text).map(({ text, path, href }, index) => {
    const press = path && target && openScreen
      ? () => openScreen({ screenId: fileScreenId, params: { ...locationParams(target), path } })
      : href ? () => { void openExternalUrl(href).catch(() => {}); } : undefined;
    const file = path?.split("/").pop();
    const webFile = documentLabels && href ? new URL(href).pathname.split("/").pop() : undefined;
    const label = documentLabels ? file || (webFile?.includes(".") ? webFile : "Document ›") : text;
    return press ? <Text key={index} accessibilityRole="link" onPress={press}
      style={{ color: theme.colors.foreground, textDecorationLine: "underline" }}>{label}</Text> : text;
  })}</>;
}

export function Choice({ text, index, target, press, disabled, radio, selected, recommended, consequence, androidTouchTarget }: {
  text: string; index?: number; target?: FileTarget | null; press: () => void;
  disabled?: boolean; radio?: boolean; selected?: boolean; recommended?: boolean; consequence?: string; androidTouchTarget?: boolean;
}) {
  const prefix = index === undefined ? "" : `${index + 1}. `;
  const label = prefix + boardLinkLabels(text);
  const badge = recommended ? "Recommended" : undefined;
  const note = consequence ? boardLinkLabels(consequence) : undefined;
  if (!parseBoardLinks(text).some(({ path, href }) => href || (path && target))) {
    return <Button label={label} press={press} disabled={disabled} radio={radio} selected={selected} badge={badge} note={note} androidTouchTarget={androidTouchTarget} />;
  }
  const picking = radio || selected !== undefined;
  return <View style={styles.row}>
    <Copy>{prefix}<BoardLinks text={text} target={target} /></Copy>
    <Button label={picking ? (selected ? "Selected" : "Select") : "Answer"} accessibilityLabel={[`${picking ? "Select" : "Answer"} ${label}`, badge, note].filter(Boolean).join(", ")}
      press={press} disabled={disabled} radio={radio} selected={selected} badge={badge} note={note} androidTouchTarget={androidTouchTarget} />
  </View>;
}
