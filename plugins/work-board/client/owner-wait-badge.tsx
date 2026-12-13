import { useWorkspace, type PluginWorkspaceRowBadgeItemProps } from "@getpaseo/plugin/client";
import { WorkspaceRowBadge } from "@getpaseo/plugin/client/ui";
import { useBoardAttention } from "./data";
import { ownerWaitBadge, ownerWaitWorkspace } from "./owner-wait-data";

export const ownerWaitIcon = "MessageCircle";

export function OwnerWaitBadge({ host, workspaceId }: PluginWorkspaceRowBadgeItemProps) {
  const eligibleId = useWorkspace(workspaceId, ownerWaitWorkspace);
  return eligibleId ? <WorkspaceOwnerWaitBadge hostId={host.id} workspaceId={eligibleId} /> : null;
}

function WorkspaceOwnerWaitBadge({ hostId, workspaceId }: { hostId: string; workspaceId: string }) {
  const board = useBoardAttention(hostId);
  const badge = board.isSuccess ? ownerWaitBadge(board.data.workspaces, workspaceId) : null;
  if (!badge) return null;

  return <WorkspaceRowBadge icon={ownerWaitIcon} label={badge.label} tone="warning"
    accessibilityLabel={badge.accessibilityLabel} />;
}
