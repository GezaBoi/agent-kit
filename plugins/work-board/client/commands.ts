import type { PluginClientContext } from "@getpaseo/plugin/client";
import { boardListRpc } from "../shared/board";
import { openAgentBoard } from "./open-agent-board";
import { canOpenAgentBoard, goalScreenId, resolveAgentBoard } from "./scope";

export function registerBoardCommands(client: Pick<PluginClientContext, "addCommandCenterItem" | "addSlashCommand">) {
  return [
    client.addCommandCenterItem({
      id: "open-project-board", title: "Open work board for this project workspace", icon: "LayoutGrid",
      context: "workspace", keywords: ["goals", "deliverables", "questions", "blockers"],
      onSelect({ workspace, openScreen }) {
        openScreen({ screenId: goalScreenId, params: { workspaceId: workspace.id } });
      },
    }),
    client.addSlashCommand({
      name: "board", description: "Open the work board for this project", argumentHint: "", context: "agent",
      async onSubmit({ workspace, agent, paseo, rpc, openScreen, workspaceLayout }) {
        if (workspace.projectKind === "git" && workspace.projectId) {
          const hostId = paseo.agents.ref(agent.id).address.serverId;
          const roleScope = await resolveAgentBoard(paseo, agent.labels, hostId, workspace.projectId);
          if (roleScope?.kind === "deliverable" && roleScope.worker) {
            const { repositories: [repo] } = await rpc(boardListRpc, {
              scope: { kind: "workspace", workspaceId: workspace.id },
            });
            if (!canOpenAgentBoard(roleScope, repo?.items.map((item) => item.deliverable) ?? [])) {
              throw new Error("This worker’s parent Lead deliverable is not on the board yet.");
            }
          }
          if (roleScope) {
            openAgentBoard(workspaceLayout, agent.id);
            return;
          }
        }
        openScreen({ screenId: goalScreenId, params: { workspaceId: workspace.id } });
      },
    }),
  ];
}
