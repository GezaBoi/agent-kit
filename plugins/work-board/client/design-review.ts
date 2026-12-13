import type { PluginScreenProps } from "@getpaseo/plugin/client";
import type { BoardItem } from "../shared/board";

export type LinkedDesignReview = { url: string; workspaceId: string };

export function linkedDesignReview(questionId: string | null, wait: BoardItem["owner_wait"]): LinkedDesignReview | null {
  if (!questionId || wait?.question_id !== questionId || !wait.design_url || !wait.design_workspace) return null;
  return { url: wait.design_url, workspaceId: wait.design_workspace };
}

export function openDesignReview(
  navigation: PluginScreenProps["navigation"],
  review: LinkedDesignReview,
  serverId: string,
) {
  if (!navigation?.openBrowser) throw new Error("Workspace browser is unavailable on this platform.");
  navigation.openBrowser({ url: review.url, workspaceId: review.workspaceId, serverId });
}
