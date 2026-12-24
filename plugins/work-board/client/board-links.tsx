import { openExternalUrl, type PluginScreenParams } from "@getpaseo/plugin/client";
import { copyText, useToast } from "@getpaseo/plugin/client/ui";
import type { ComponentProps } from "react";
import { Text, View } from "react-native";
import { boardLinkLabels, isLoopbackBoardUrl, parseBoardLinks, webDestination, type BoardLinkPart } from "../shared/board-links";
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
  return <InlineLinks parts={parseBoardLinks(text)} target={target} documentLabels={documentLabels} />;
}

function InlineLinks({ parts, target, documentLabels, selectable }: {
  parts: BoardLinkPart[]; target?: FileTarget | null; documentLabels?: boolean; selectable?: boolean;
}) {
  const { theme, openScreen } = useAppearance();
  return <>{parts.map(({ text, path, href }, index) => {
    const press = path && target && openScreen
      ? () => openScreen({ screenId: fileScreenId, params: { ...locationParams(target), path } })
      : href && !(selectable && isLoopbackBoardUrl(href)) ? () => { void openExternalUrl(href).catch(() => {}); } : undefined;
    const file = path?.split("/").pop();
    const webFile = documentLabels && href ? new URL(href).pathname.split("/").pop() : undefined;
    const label = documentLabels ? file || (webFile?.includes(".") ? webFile : "Document ›") : text;
    return press ? <Text key={index} accessibilityRole="link" onPress={press} selectable={selectable}
      style={{ color: theme.colors.foreground, textDecorationLine: "underline" }}>{label}</Text> : text;
  })}</>;
}

type BoardTextProps = Pick<ComponentProps<typeof Copy>, "heading" | "tone"> & { prefix?: string; suffix?: string };

export function BoardText({ text, ...props }: BoardTextProps & { text: string; target?: FileTarget | null }) {
  return <SelectableLinks {...props} parts={parseBoardLinks(text)} />;
}

export function BoardSupportingLinks({ text, target, exclude }: { text: string[]; target: FileTarget; exclude: (string | undefined)[] }) {
  const links = new Map<string, BoardLinkPart>();
  for (const part of text.flatMap(parseBoardLinks)) {
    const destination = part.href ?? part.path;
    if (destination && !exclude.includes(destination) && !links.has(destination)) links.set(destination, part);
  }
  return [...links].map(([destination, part]) =>
    <SelectableLinks key={destination} parts={[part]} target={target} />);
}

export function PreviewBoardLink({ label, url }: { label: string; url: string }) {
  const part = webDestination(label, url);
  if (!part.href) return null;
  const openLabel = isLoopbackBoardUrl(part.href) ? label : `Open ${label.toLowerCase()}`;
  return <SelectableLinks parts={[{ ...part, text: openLabel }]} copyLabel={label} />;
}

function SelectableLinks({ parts, target, heading, tone, prefix, suffix, copyLabel }: BoardTextProps & {
  parts: BoardLinkPart[]; target?: FileTarget | null; copyLabel?: string;
}) {
  const links = [...new Map(parts.flatMap(({ text, href }) => href ? [[href, text] as const] : []))];
  return <>
    <Copy heading={heading} tone={tone} selectable>
      {prefix}<InlineLinks parts={parts} target={target} selectable />{suffix}
    </Copy>
    {links.length > 0 && <View style={styles.row}>
      {links.map(([href, label]) => <CopyLink key={href} href={href} label={copyLabel ?? label}
        showLabel={Boolean(copyLabel) || links.length > 1} />)}
    </View>}
    {links.some(([href]) => isLoopbackBoardUrl(href)) &&
      <Copy tone="muted">Loopback addresses refer to the Work Board host.</Copy>}
  </>;
}

function CopyLink({ href, label, showLabel }: { href: string; label: string; showLabel: boolean }) {
  const toast = useToast();
  return <Button quiet label={showLabel ? `Copy link · ${label}` : "Copy link"} accessibilityLabel={`Copy link to ${label}`}
    press={() => {
      void copyText(href).then(() => toast.show("Link copied", { variant: "success" }),
        () => toast.error("Couldn’t copy link."));
    }} />;
}

export function Choice({ text, index, target, press, disabled, radio, selected, recommended, consequence, walkthroughNote, androidTouchTarget }: {
  text: string; index?: number; target?: FileTarget | null; press: () => void;
  disabled?: boolean; radio?: boolean; selected?: boolean; recommended?: boolean; consequence?: string; walkthroughNote?: string;
  androidTouchTarget?: boolean;
}) {
  const prefix = index === undefined ? "" : `${index + 1}. `;
  const label = prefix + boardLinkLabels(text);
  const badge = recommended ? "Recommended" : undefined;
  const note = consequence ? boardLinkLabels(consequence) : undefined;
  const description = [note, walkthroughNote].filter(Boolean).join("\n");
  const hasLinks = (value: string) => parseBoardLinks(value).some(({ path, href }) => href || (path && target));
  if (!hasLinks(text) && !(consequence && hasLinks(consequence))) {
    return <Button label={label} press={press} disabled={disabled} radio={radio} selected={selected}
      badge={badge} note={description || undefined} androidTouchTarget={androidTouchTarget} selectable />;
  }
  const picking = radio || selected !== undefined;
  return <View style={styles.stack}>
    <BoardText prefix={prefix} text={text} target={target} />
    {consequence && <BoardText tone="muted" text={consequence} target={target} />}
    {walkthroughNote && <Copy tone="muted" selectable>{walkthroughNote}</Copy>}
    <Button label={picking ? (selected ? "Selected" : "Select") : "Answer"} accessibilityLabel={[`${picking ? "Select" : "Answer"} ${label}`, badge, description].filter(Boolean).join(", ")}
      press={press} disabled={disabled} radio={radio} selected={selected} badge={badge} note={note} androidTouchTarget={androidTouchTarget} />
  </View>;
}
