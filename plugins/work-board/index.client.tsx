import type { PluginClientContext, PluginScreenProps, PluginSidebarItemProps } from "@getpaseo/plugin/client";
import { SidebarRow, WorkspaceRowBadge } from "@getpaseo/plugin/client/ui";
import type { ComponentType } from "react";
import { AgentBoardPanel, BoardScreen } from "./client/board";
import { registerBoardCommands } from "./client/commands";
import { FileViewer } from "./client/file-viewer";
import { GoalScreen } from "./client/goal-screen";
import { GoalsOverview } from "./client/goals-sidebar";
import { OwnerWaitBadge, ownerWaitIcon } from "./client/owner-wait-badge";
import { BoardPill } from "./client/pills";
import { BoardComposerLookup } from "./client/question-discussion";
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

export default function contribute(client: PluginClientContext) {
  const composers = client.composers?.bind(client);
  const withComposers = <Props extends object>(Component: ComponentType<Props>) =>
    (props: Props) => <BoardComposerLookup.Provider value={composers}><Component {...props} /></BoardComposerLookup.Provider>;
  const removers = [
    client.addComposerPillItem({ id: "board", title: "Work board", Component: BoardPill }),
    client.addScreen({ id: fileScreenId, title: "File preview", Component: FileViewer }),
    client.addScreen({ id: queueScreenId, title: "Queue", Component: QueueScreen }),
    ...choiceActions.flatMap((id, index) => [
      client.addAction({ id, title: `Answer Queue choice ${index + 1}`, context: "global" }),
      client.addKeybinding({ action: id, combo: String(index + 1), when: { scope: queueActionScope } }),
    ]),
    client.addScreen({
      id: screenId, title: "All deliverables",
      Component: withComposers((props: PluginScreenProps) => <BoardScreen {...props}
        selectProject={(repositoryKey) => client.openScreen({ screenId, params: repositoryKey ? { repositoryKey } : {} })}
        openGoals={(repositoryKey, workspaceId) => client.openScreen({
          screenId: goalScreenId, params: workspaceId ? { repositoryKey, workspaceId } : { repositoryKey },
        })} />),
    }),
    client.addScreen({
      id: goalScreenId, title: "Work board",
      Component: withComposers((props: PluginScreenProps) => <GoalScreen {...props}
        open={(params) => client.openScreen({ screenId: goalScreenId, params })}
        openDeliverables={(params) => client.openScreen({ screenId, params })} />),
    }),
    client.addSidebarView({
      id: "work-board-goals", title: "Work board goals",
      Component: ({ dismiss, ...props }) => {
        const openScreen: PluginClientContext["openScreen"] = (input) => {
          client.openScreen(input);
          dismiss();
        };
        return <BoardAppearance.Provider value={{ theme: props.theme, layout: props.layout, openScreen }}>
          <GoalsOverview {...props} open={(params) => openScreen({ screenId: goalScreenId, params })} />
        </BoardAppearance.Provider>;
      },
    }),
    client.addSidebarHeaderItem({
      id: "work-board", title: "Work board",
      Component: QueueSidebar,
    }),
    client.addAgentPanel({
      id: agentPanelId, title: "Work board", icon: "LayoutGrid",
      Component: withComposers(AgentBoardPanel),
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
