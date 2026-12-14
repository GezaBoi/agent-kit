import { useRpc, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Image, Text, View } from "react-native";
import { boardFileRpc, type FileTarget } from "../shared/file-preview";
import { BoardLinks } from "./board-links";
import { BoardAppearance, Copy, Page, styles, useAppearance } from "./ui";

export function FileViewer(props: PluginScreenProps) {
  const { theme, layout, openScreen } = props;
  return <BoardAppearance.Provider value={{ theme, layout, openScreen }}>
    <Page><FileContent {...props} /></Page>
  </BoardAppearance.Provider>;
}

function FileContent({ host, params, layout }: PluginScreenProps) {
  const call = useRpc(boardFileRpc);
  const scope = params.scope === "workspace" ? { kind: "workspace", workspaceId: params.workspaceId }
    : params.scope === "project" ? { kind: "project", projectId: params.projectId }
    : { kind: params.scope };
  const input = boardFileRpc.input.safeParse({
    path: params.path, compatibleImages: layout.platform !== "web",
    ...(params.agentId ? { agentId: params.agentId, requestId: params.requestId } : {
      scope, repositoryKey: params.repositoryKey,
      ...(params.goalId ? { goalId: params.goalId } : { deliverable: params.deliverable }),
    }),
  }).data;
  const preview = useQuery({
    queryKey: ["work-board-file", host.id, input],
    queryFn: () => {
      if (!input) throw new Error("Invalid file reference.");
      return call(input);
    },
    enabled: Boolean(input),
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
  });
  const file = preview.data;
  if (!input || preview.isError) return <Copy tone="warning">This file is unavailable for Work Board preview.</Copy>;
  if (!file) return <Copy tone="muted">Loading file…</Copy>;
  return <View style={styles.section}>
    <View style={styles.stack}>
      <Copy heading="page">{file.name}</Copy>
      <Copy tone="muted">{file.size.toLocaleString()} bytes</Copy>
    </View>
    {file.kind === "image" && <PreviewImage key={input.path} name={file.name} uri={`data:${file.mime};base64,${file.data}`} />}
    {file.kind === "text" && <Code text={file.text} />}
    {file.kind === "markdown" && <Markdown text={file.text} target={input} />}
    {file.kind === "metadata" && <Copy tone="muted">Preview unavailable for this file type.</Copy>}
    {file.kind === "too-large" && <Copy tone="muted">This file exceeds the {file.limit > 1024 * 1024
      ? `${file.limit / (1024 * 1024)} MiB` : `${file.limit / 1024} KiB`} preview limit.</Copy>}
  </View>;
}

function PreviewImage({ name, uri }: { name: string; uri: string }) {
  const { colors } = useAppearance().theme;
  const [aspectRatio, setAspectRatio] = useState(4 / 3);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let active = true;
    Image.getSize(uri, (width, height) => {
      if (active && width > 0 && height > 0) setAspectRatio(width / height);
    }, () => {});
    return () => { active = false; };
  }, [uri]);
  return failed ? <Copy tone="muted">This image could not be displayed.</Copy>
    : <Image accessibilityLabel={name} accessibilityRole="image" source={{ uri }} resizeMode="contain"
      onError={() => setFailed(true)}
      style={{ width: "100%", aspectRatio, backgroundColor: colors.surface1 }} />;
}

function Code({ text }: { text: string }) {
  const { colors } = useAppearance().theme;
  return <View style={{ padding: 10, borderRadius: 6, backgroundColor: colors.surface1 }}>
    <Text selectable style={{ color: colors.foreground, fontFamily: "monospace", fontSize: 13, lineHeight: 19 }}>{text}</Text>
  </View>;
}

function Markdown({ text, target }: { text: string; target: FileTarget }) {
  const { colors } = useAppearance().theme;
  return <View style={styles.stack}>
    {text.split(/(^ {0,3}```[^\n]*\n[\s\S]*?^ {0,3}```[ \t]*$)/m).map((chunk, index) => {
      if (index % 2) return <Code key={index} text={chunk.split("\n").slice(1, -1).join("\n")} />;
      return chunk.trim().split(/\n(?:[ \t]*\n)+/).filter(Boolean).map((block, blockIndex) =>
        <View key={`${index}/${blockIndex}`} style={{ gap: 3 }}>
          {block.split("\n").map((line, lineIndex) => {
            const heading = /^ {0,3}(#{1,6})\s+(.+)$/.exec(line);
            const content = (heading?.[2] ?? line).replace(/^(\s*)[-*+]\s+/, "$1• ");
            return <Copy key={lineIndex} heading={heading ? (heading[1].length === 1 ? "section" : "item") : undefined}>
              {content.split(/(\*\*[^*]+\*\*|`[^`]+`)/).filter(Boolean).map((part, partIndex) =>
                part.startsWith("**") && part.endsWith("**") ?
                  <Text key={partIndex} style={{ fontWeight: "700" }}><BoardLinks text={part.slice(2, -2)} target={target} /></Text>
                  : part.startsWith("`") && part.endsWith("`") ?
                    <Text key={partIndex} style={{ fontFamily: "monospace", backgroundColor: colors.surface2 }}>{part.slice(1, -1)}</Text>
                    : <BoardLinks key={partIndex} text={part} target={target} />)}
            </Copy>;
          })}
        </View>);
    })}
  </View>;
}
