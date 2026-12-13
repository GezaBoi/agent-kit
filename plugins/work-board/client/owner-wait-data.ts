import type { PluginWorkspaceSnapshot, RpcOutput } from "@getpaseo/plugin";
import type { boardAttentionRpc } from "../shared/board";

export function ownerWaitProject(workspace: Pick<PluginWorkspaceSnapshot, "projectKind" | "projectId" | "archivingAt">) {
  return workspace.projectKind === "git" && !workspace.archivingAt ? workspace.projectId : null;
}

export function ownerWaitBadge(projects: RpcOutput<typeof boardAttentionRpc>["projects"], projectId: string) {
  const [match, duplicate] = projects.filter((row) => row.projectId === projectId);
  if (!match?.count || duplicate) return null;
  const { count } = match;
  return {
    label: String(count),
    accessibilityLabel: `${count} ${count === 1 ? "item" : "items"} waiting on you`,
  };
}
