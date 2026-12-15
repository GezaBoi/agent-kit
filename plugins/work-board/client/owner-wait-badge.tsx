import { useWorkspace, type PluginWorkspaceRowBadgeItemProps } from "@getpaseo/plugin/client";
import { WorkspaceRowBadge } from "@getpaseo/plugin/client/ui";
import { ownerWaitCountLabel, ownerWaitWorkspace } from "./owner-wait-data";
import { useQueueSource } from "./queue-source";

export const ownerWaitIcon = "MessageCircle";

export function OwnerWaitBadge({ host, workspaceId }: PluginWorkspaceRowBadgeItemProps) {
  const eligibleId = useWorkspace(workspaceId, ownerWaitWorkspace);
  return eligibleId ? <WorkspaceOwnerWaitBadge hostId={host.id} workspaceId={eligibleId} /> : null;
}

function WorkspaceOwnerWaitBadge({ hostId, workspaceId }: { hostId: string; workspaceId: string }) {
  const { attention } = useQueueSource(hostId);
  const badge = ownerWaitCountLabel(attention.byWorkspace.get(workspaceId));
  if (!badge) return null;

  return <WorkspaceRowBadge icon={ownerWaitIcon} label={badge.label} tone="warning"
    accessibilityLabel={badge.accessibilityLabel} />;
}
