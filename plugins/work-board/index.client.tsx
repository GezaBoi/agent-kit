import type { PluginClientContext, PluginSidebarItemProps } from "@getpaseo/plugin/client";
import { SidebarRow } from "@getpaseo/plugin/client/ui";
import { AgentBoardPanel, BoardScreen } from "./client/board";
import { registerBoardCommands } from "./client/commands";
import { GoalScreen } from "./client/goal-screen";
import { GoalsOverview } from "./client/goals-sidebar";
import { OwnerWaitBadge, ownerWaitIcon } from "./client/owner-wait-badge";
import { BoardPill } from "./client/pills";
import { agentPanelId, goalScreenId, screenId } from "./client/scope";

export default function contribute(client: PluginClientContext) {
  const removers = [
    client.addComposerPillItem({ id: "board", title: "Work board", Component: BoardPill }),
    client.addScreen({
      id: screenId, title: "All deliverables",
      Component: (props) => <BoardScreen {...props}
        selectProject={(repositoryKey) => client.openScreen({ screenId, params: repositoryKey ? { repositoryKey } : {} })}
        openGoals={(repositoryKey, workspaceId) => client.openScreen({
          screenId: goalScreenId, params: workspaceId ? { repositoryKey, workspaceId } : { repositoryKey },
        })} />,
    }),
    client.addScreen({
      id: goalScreenId, title: "Work board",
      Component: (props) => <GoalScreen {...props}
        open={(params) => client.openScreen({ screenId: goalScreenId, params })}
        openDeliverables={(params) => client.openScreen({ screenId, params })} />,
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
      Component: ({ currentScreen, openScreen }: PluginSidebarItemProps) => {
        return <SidebarRow icon="LayoutGrid" active={currentScreen?.screenId === goalScreenId}
          onPress={() => openScreen({ screenId: goalScreenId })} />;
      },
    }),
    client.addAgentPanel({
      id: agentPanelId, title: "Work board", icon: "LayoutGrid",
      Component: AgentBoardPanel,
    }),
    ...registerBoardCommands(client),
  ];

  if (client.addWorkspaceRowBadgeItem) {
    removers.push(client.addWorkspaceRowBadgeItem({
      id: "owner-wait",
      title: "Waiting on you",
      icon: ownerWaitIcon,
      Component: OwnerWaitBadge,
    }));
  }

  return () => {
    for (const remove of removers.reverse()) remove();
  };
}
