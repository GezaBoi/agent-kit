import type { PluginClientContext, PluginSidebarItemProps } from "@getpaseo/plugin/client";
import { SidebarRow } from "@getpaseo/plugin/client/ui";
import { useCallback } from "react";
import { AgentBoardPanel, BoardScreen } from "./client/board";
import { GoalScreen } from "./client/goal-screen";
import { GoalsOverview } from "./client/goals-sidebar";
import { registerBoardPills } from "./client/pills";
import { agentPanelId, canOpenAgentBoard, goalScreenId, resolveAgentBoard, screenId } from "./client/scope";
import { boardListRpc } from "./shared/board";

export default function contribute(client: PluginClientContext) {
  const remembered = new Map<string, Record<string, string>>();
  const pills = registerBoardPills(client);

  const removers = [
    client.addScreen({
      id: screenId, title: "Work board",
      Component: (props) => {
        const { id } = props.host;
        const rememberProject = useCallback((repositoryKey: string, workspaceId?: string) => {
          remembered.set(id, workspaceId ? { repositoryKey, workspaceId } : { repositoryKey });
        }, [id]);
        return <BoardScreen {...props} refreshBadges={pills.refresh} rememberProject={rememberProject}
          selectProject={(repositoryKey) => client.openScreen({ screenId, params: repositoryKey ? { repositoryKey } : {} })}
          openGoals={(repositoryKey, workspaceId) => client.openScreen({
            screenId: goalScreenId, params: workspaceId ? { repositoryKey, workspaceId } : { repositoryKey },
          })} />;
      },
    }),
    client.addScreen({
      id: goalScreenId, title: "Work board goals",
      Component: (props) => <GoalScreen {...props} refreshBadges={pills.refresh}
        open={(params) => client.openScreen({ screenId: goalScreenId, params })} />,
    }),
    client.addSidebarView({
      id: "work-board-goals", title: "Work board goals",
      Component: ({ dismiss, ...props }) => <GoalsOverview {...props} open={(params) => {
        client.openScreen({ screenId: goalScreenId, params });
        dismiss();
      }} />,
    }),
    client.addSidebarHeaderItem({
      id: "work-board", title: "Work board",
      Component: ({ currentScreen, host, openScreen }: PluginSidebarItemProps) => {
        return <SidebarRow icon="LayoutGrid" active={currentScreen?.screenId === screenId}
          onPress={() => openScreen({ screenId, params: remembered.get(host.id) })} />;
      },
    }),
    client.addAgentPanel({
      id: agentPanelId, title: "Work board", icon: "LayoutGrid",
      Component: (props) => <AgentBoardPanel {...props} refreshBadges={pills.refresh} />,
    }),
    client.addCommandCenterItem({
      id: "open-project-board", title: "Open work board for this project workspace", icon: "LayoutGrid",
      context: "workspace", keywords: ["deliverables", "questions", "blockers"],
      async onSelect({ workspace, rpc, openScreen }) {
        const scope = { kind: "workspace", workspaceId: workspace.id } as const;
        const { repositories: [repo] } = await rpc(boardListRpc, { scope });
        if (!repo) throw new Error("No board repository was found for this workspace.");
        openScreen({ screenId, params: { repositoryKey: repo.repository_key, workspaceId: workspace.id } });
      },
    }),
    client.addSlashCommand({
      name: "board", description: "Open the work board for this agent", argumentHint: "", context: "agent",
      async onSubmit({ workspace, agent }) {
        if (workspace.projectKind === "git" && workspace.projectId) {
          const hostId = client.paseo.agents.ref(agent.id).address.serverId;
          const roleScope = await resolveAgentBoard(client.paseo, agent.labels, hostId, workspace.projectId);
          if (roleScope?.kind === "deliverable" && roleScope.worker) {
            const { repositories: [repo] } = await client.rpc(boardListRpc, {
              scope: { kind: "workspace", workspaceId: workspace.id },
            });
            if (!canOpenAgentBoard(roleScope, repo?.items.map((item) => item.deliverable) ?? [])) {
              throw new Error("This worker’s parent Lead deliverable is not on the board yet.");
            }
          }
        }
        client.openPanel(agentPanelId, { workspaceId: workspace.id, agentId: agent.id });
      },
    }),
  ];

  return () => {
    pills.dispose();
    for (const remove of removers.reverse()) remove();
  };
}
