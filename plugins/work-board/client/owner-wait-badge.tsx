import { useWorkspace, type PluginWorkspaceRowBadgeItemProps } from "@getpaseo/plugin/client";
import { WorkspaceRowBadge } from "@getpaseo/plugin/client/ui";
import { useBoardAttention } from "./data";
import { ownerWaitBadge, ownerWaitProject } from "./owner-wait-data";

export const ownerWaitIcon = "MessageCircle";

export function OwnerWaitBadge({ host, workspaceId }: PluginWorkspaceRowBadgeItemProps) {
  const projectId = useWorkspace(workspaceId, ownerWaitProject);
  return projectId ? <ProjectOwnerWaitBadge hostId={host.id} projectId={projectId} /> : null;
}

function ProjectOwnerWaitBadge({ hostId, projectId }: { hostId: string; projectId: string }) {
  const board = useBoardAttention(hostId);
  const badge = board.isSuccess ? ownerWaitBadge(board.data.projects, projectId) : null;
  if (!badge) return null;

  return <WorkspaceRowBadge icon={ownerWaitIcon} label={badge.label} tone="warning"
    accessibilityLabel={badge.accessibilityLabel} />;
}
