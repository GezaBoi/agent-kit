import type { PluginScreenParams } from "@getpaseo/plugin/client";
import { Pressable } from "react-native";
import type { BoardItem, GoalRepository } from "../shared/board";
import { BoardSupportingLinks } from "./board-links";
import { boardReadError, useGoalList, type Target } from "./data";
import { goalScreenId } from "./scope";
import { Copy, useAppearance } from "./ui";

type Context = NonNullable<BoardItem["questions"][number]["context"]>;
type Source = NonNullable<Context["sources"]>[number];
export type WalkthroughTarget = Target & { scope: { kind: "workspace"; workspaceId: string } };

export function WalkthroughContext({ context, text, target, exclude, hostId }: {
  context: Context;
  text: string[];
  target: WalkthroughTarget;
  exclude: (string | undefined)[];
  hostId: string;
}) {
  return <>
    <Copy selectable>{context.summary}</Copy>
    <BoardSupportingLinks text={text} target={target} exclude={exclude} />
    {context.sources?.length ? <WalkthroughSources sources={context.sources} target={target} hostId={hostId} /> : null}
  </>;
}

function WalkthroughSources({ sources, target, hostId }: {
  sources: Source[];
  target: WalkthroughTarget;
  hostId: string;
}) {
  const { openScreen } = useAppearance();
  const { scope, repositoryKey } = target;
  const canResolve = sources.some(({ kind, revision, label }) => kind !== "attachment" && revision === undefined && label.trim());
  const board = useGoalList({ scope, repositoryKey }, hostId, Boolean(openScreen && canResolve));
  const repo = boardReadError(board) ? undefined : board.data?.repositories.find((row) => row.repository_key === repositoryKey);
  if (!repo || !openScreen) return null;

  return sources.map((source, index) => {
    const destination = walkthroughDestination(repo, source);
    if (!destination) return null;

    return <Pressable key={index} accessibilityRole="link"
      style={{ minHeight: 48, minWidth: 48, justifyContent: "center", alignSelf: "flex-start", maxWidth: "100%" }}
      onPress={() => openScreen({ screenId: goalScreenId, params: {
        workspaceId: scope.workspaceId, repositoryKey, ...destination,
      } })}>
      <Copy tone="accent">{source.label}</Copy>
    </Pressable>;
  });
}

export function walkthroughDestination(repo: GoalRepository, { kind, ref, revision, label }: Source): PluginScreenParams | null {
  // The host can resolve only records already visible in this workspace's
  // Board. Remote attachments and pinned revisions need a source resolver.
  if (revision !== undefined || kind === "attachment" || !label.trim()) return null;
  if (kind === "project") return repo.global_id === ref ? {} : null;
  for (const goal of repo.goals) {
    if (kind === "goal" && goal.global_id === ref) return { goalId: goal.id };
    if (kind === "deliverable") {
      const item = goal.deliverables.find((row) => row.global_id === ref && row.repository_key === repo.repository_key);
      if (item) return { goalId: goal.id, deliverable: item.deliverable };
    }
  }
  return null;
}
