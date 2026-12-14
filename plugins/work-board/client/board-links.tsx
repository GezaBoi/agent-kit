import { openExternalUrl } from "@getpaseo/plugin/client";
import { Text, View } from "react-native";
import { boardLinkLabels, parseBoardLinks } from "../shared/board-links";
import type { BoardItem, BoardScope } from "../shared/board";
import type { FileTarget } from "../shared/file-preview";
import { fileScreenId } from "./scope";
import { Button, Copy, styles, useAppearance } from "./ui";

export function itemFileTarget(item: BoardItem, scope: BoardScope = { kind: "global" }): FileTarget {
  return { scope, repositoryKey: item.repository_key, deliverable: item.deliverable };
}

function locationParams(target: FileTarget) {
  if ("agentId" in target) return target;
  const { scope, ...identity } = target;
  if (scope.kind === "workspace") return { ...identity, scope: scope.kind, workspaceId: scope.workspaceId };
  if (scope.kind === "project") return { ...identity, scope: scope.kind, projectId: scope.projectId };
  return { ...identity, scope: scope.kind };
}

export function BoardLinks({ text, target }: { text: string; target?: FileTarget | null }) {
  const { theme, openScreen } = useAppearance();
  return <>{parseBoardLinks(text).map(({ text, path, href }, index) => {
    const press = path && target && openScreen
      ? () => openScreen({ screenId: fileScreenId, params: { ...locationParams(target), path } })
      : href ? () => { void openExternalUrl(href).catch(() => {}); } : undefined;
    return press ? <Text key={index} accessibilityRole="link" onPress={press}
      style={{ color: theme.colors.foreground, textDecorationLine: "underline" }}>{text}</Text> : text;
  })}</>;
}

export function Choice({ text, index, target, press, disabled, radio, selected }: {
  text: string; index?: number; target?: FileTarget | null; press: () => void;
  disabled?: boolean; radio?: boolean; selected?: boolean;
}) {
  const prefix = index === undefined ? "" : `${index + 1}. `;
  const label = prefix + boardLinkLabels(text);
  if (!parseBoardLinks(text).some(({ path, href }) => href || (path && target))) {
    return <Button label={label} press={press} disabled={disabled} radio={radio} selected={selected} />;
  }
  const picking = radio || selected !== undefined;
  return <View style={styles.row}>
    <Copy>{prefix}<BoardLinks text={text} target={target} /></Copy>
    <Button label={picking ? (selected ? "Selected" : "Select") : "Answer"} accessibilityLabel={`${picking ? "Select" : "Answer"} ${label}`}
      press={press} disabled={disabled} radio={radio} selected={selected} />
  </View>;
}
