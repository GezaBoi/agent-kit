import { type PluginComposerPillItemProps, useAgent, useWorkspaceLayout } from "@getpaseo/plugin/client";
import { ComposerPill } from "@getpaseo/plugin/client/ui";
import { useBoardList } from "./data";
import { openAgentBoard } from "./open-agent-board";
import { boardPillLabel, type AgentBoardScope } from "./scope";
import { useAgentBoardScope } from "./use-agent-board-scope";

export function BoardPill({ host, workspaceId, agentId }: PluginComposerPillItemProps) {
  const hidden = useAgent(agentId, (agent) => agent.background);
  const { data: scope } = useAgentBoardScope(host.id, workspaceId, agentId);
  return scope && !hidden
    ? <ScopedPill hostId={host.id} workspaceId={workspaceId} agentId={agentId} scope={scope} />
    : null;
}

function ScopedPill({ hostId, workspaceId, agentId, scope }: {
  hostId: string; workspaceId: string; agentId: string; scope: AgentBoardScope;
}) {
  const layout = useWorkspaceLayout(workspaceId);
  const deliverable = scope.kind === "deliverable" ? scope.deliverable : undefined;
  const board = useBoardList(hostId, { kind: "workspace", workspaceId }, deliverable);
  const label = boardPillLabel(scope, board.data?.repositories[0]?.items);
  return label && <ComposerPill icon="LayoutGrid" label={label} title="Open scoped work board"
    onPress={() => openAgentBoard(layout, agentId)} />;
}
