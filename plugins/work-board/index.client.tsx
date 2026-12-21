import type { PluginClientContext, PluginScreenParams, PluginSidebarItemProps } from "@getpaseo/plugin/client";
import { SidebarRow, WorkspaceRowBadge } from "@getpaseo/plugin/client/ui";
import { AgentBoardPanel, BoardScreen } from "./client/board";
import { ChatQuestions } from "./client/chat-questions";
import { registerBoardCommands } from "./client/commands";
import { FileViewer } from "./client/file-viewer";
import { GoalScreen } from "./client/goal-screen";
import { goalGraphId, goalGraphParams, GoalDependencyScreen } from "./client/goal-graph";
import { GoalsOverview } from "./client/goals-sidebar";
import { OwnerWaitBadge, ownerWaitIcon } from "./client/owner-wait-badge";
import { BoardPill } from "./client/pills";
import { QueueScreen } from "./client/queue";
import { choiceActions, queueActionScope } from "./client/queue-data";
import { useQueueSource } from "./client/queue-source";
import { BoardAppearance } from "./client/ui";
import { agentPanelId, fileScreenId, goalScreenId, queueScreenId, screenId } from "./client/scope";

function QueueSidebar({ host, currentScreen, openScreen }: PluginSidebarItemProps) {
  const { attention } = useQueueSource(host.id);
  const count = attention.waiting;
  return <SidebarRow icon="LayoutGrid" active={currentScreen?.screenId === queueScreenId}
    trailing={count > 0 ? <WorkspaceRowBadge tone="warning" label={String(count)}
      accessibilityLabel={`${count} waiting on you`} /> : undefined}
    onPress={() => openScreen({ screenId: queueScreenId })} />;
}

function reviewOrigin({ reviewWorkspaceId, reviewServerId }: PluginScreenParams): PluginScreenParams {
  return reviewWorkspaceId && reviewServerId ? { reviewWorkspaceId, reviewServerId } : {};
}

export default function contribute(client: PluginClientContext) {
  const removers = [
    client.addComposerPillItem({ id: "board", title: "Work board", Component: BoardPill }),
    client.addScreen({ id: fileScreenId, title: "File preview", Component: FileViewer }),
    client.addScreen({ id: goalGraphId, title: "Dependencies", Component: GoalDependencyScreen }),
    client.addWorkspacePanel({
      id: goalGraphId, title: "Dependencies", icon: "GitBranch", locations: ["workspace"],
      params: goalGraphParams, Component: GoalDependencyScreen,
    }),
    client.addScreen({ id: queueScreenId, title: "Queue", Component: QueueScreen }),
    ...choiceActions.flatMap((id, index) => [
      client.addAction({ id, title: `Answer Queue choice ${index + 1}`, context: "global" }),
      client.addKeybinding({ action: id, combo: String(index + 1), when: { scope: queueActionScope } }),
    ]),
    client.addScreen({
      id: screenId, title: "All deliverables",
      Component: (props) => <BoardScreen {...props}
        selectProject={(repositoryKey) => client.openScreen({ screenId, params: { ...reviewOrigin(props.params), ...(repositoryKey ? { repositoryKey } : {}) } })}
        openGoals={(repositoryKey, workspaceId) => client.openScreen({
          screenId: goalScreenId, params: { ...reviewOrigin(props.params), repositoryKey, ...(workspaceId ? { workspaceId } : {}) },
        })} />,
    }),
    client.addScreen({
      id: goalScreenId, title: "Work board",
      Component: (props) => <GoalScreen {...props}
        open={(params) => client.openScreen({ screenId: goalScreenId, params: { ...reviewOrigin(props.params), ...params } })}
        openDeliverables={(params) => client.openScreen({ screenId, params: { ...reviewOrigin(props.params), ...params } })} />,
    }),
    client.addSidebarView({
      id: "work-board-goals", title: "Work board goals",
      Component: ({ dismiss, active, ...props }) => {
        const openScreen: PluginClientContext["openScreen"] = (input) => {
          client.openScreen(input);
          dismiss();
        };
        return <BoardAppearance.Provider value={{ theme: props.theme, layout: props.layout, openScreen }}>
          <GoalsOverview {...props} openQueue={(params) => openScreen({ screenId: queueScreenId, params })}
            open={(params) => openScreen({ screenId: goalScreenId, params: active.workspace
            ? { ...params, reviewWorkspaceId: active.workspace.id, reviewServerId: active.workspace.hostId }
            : params })} />
        </BoardAppearance.Provider>;
      },
    }),
    client.addSidebarHeaderItem({
      id: "work-board", title: "Work board",
      Component: QueueSidebar,
    }),
    client.addAgentPanel({
      id: agentPanelId, title: "Work board", icon: "LayoutGrid",
      Component: AgentBoardPanel,
    }),
    ...registerBoardCommands(client),
  ];

  if (client.addChatFooterItem) {
    removers.push(client.addChatFooterItem({ id: "owner-questions", Component: ChatQuestions }));
  }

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
