import type { PluginWorkspaceSnapshot, RpcOutput } from "@getpaseo/plugin";
import type { boardAttentionRpc } from "../shared/board";

export function ownerWaitWorkspace(workspace: Pick<PluginWorkspaceSnapshot, "id" | "archivingAt">) {
  return workspace.archivingAt ? null : workspace.id;
}

type WorkspaceCounts = RpcOutput<typeof boardAttentionRpc>["workspaces"];
// Every row reads the same immutable query response on its host.
const countsByResponse = new WeakMap<WorkspaceCounts, Map<string, number>>();

export function ownerWaitBadge(workspaces: WorkspaceCounts, workspaceId: string) {
  let counts = countsByResponse.get(workspaces);
  if (!counts) {
    counts = new Map();
    for (const { workspaceId: id, count } of workspaces) {
      counts.set(id, counts.has(id) ? 0 : count);
    }
    countsByResponse.set(workspaces, counts);
  }
  return ownerWaitCountLabel(counts.get(workspaceId));
}

export function ownerWaitCountLabel(count: number | undefined) {
  if (!count) return null;
  return {
    label: String(count),
    accessibilityLabel: `${count} ${count === 1 ? "item" : "items"} waiting on you`,
  };
}
