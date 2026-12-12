import type { PluginClientContext } from "@getpaseo/plugin/client";
import { agentPanelId } from "./scope";

export function openAgentBoard(layout: ReturnType<PluginClientContext["workspaceLayout"]>, agentId: string) {
  const chat = layout.open({ panelId: "paseo/agent", params: { agentId } });
  const board = { panelId: agentPanelId, params: { agentId } };
  if (chat.paneId) {
    try {
      // The default reveal intent keeps an existing board in its current pane.
      layout.open(board, { placement: { type: "split", paneId: chat.paneId, side: "right", size: 0.38 } });
      return;
    } catch {
      // A pane that cannot split any further can still host the board tab.
    }
  }
  layout.open(board);
}
