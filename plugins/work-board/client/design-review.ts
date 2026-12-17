import type { PluginScreenParams, PluginScreenProps } from "@getpaseo/plugin/client";
import type { BoardItem } from "../shared/board";

export type ReviewWorkspace = { workspaceId: string; serverId: string };

export function reviewWorkspaceFromParams(params: PluginScreenParams, serverId: string): ReviewWorkspace | undefined {
  const { reviewWorkspaceId, reviewServerId, workspaceId } = params;
  if (reviewWorkspaceId && reviewWorkspaceId.length <= 256 && reviewServerId && reviewServerId.length <= 256) {
    return { workspaceId: reviewWorkspaceId, serverId: reviewServerId };
  }
  return workspaceId && workspaceId.length <= 256 ? { workspaceId, serverId } : undefined;
}

export type LinkedDesignReview = { url: string; workspaceId: string };

export function linkedDesignReview(questionId: string | null, wait: BoardItem["owner_wait"]): LinkedDesignReview | null {
  if (!questionId || wait?.question_id !== questionId || !wait.design_url || !wait.design_workspace) return null;
  return { url: wait.design_url, workspaceId: wait.design_workspace };
}

export function openDesignReview(
  navigation: PluginScreenProps["navigation"],
  review: LinkedDesignReview,
  serverId: string,
  currentWorkspace?: ReviewWorkspace,
) {
  if (!navigation?.openBrowser) throw new Error("Workspace browser is unavailable on this platform.");
  navigation.openBrowser({ url: review.url, ...(currentWorkspace ?? { workspaceId: review.workspaceId, serverId }) });
}
