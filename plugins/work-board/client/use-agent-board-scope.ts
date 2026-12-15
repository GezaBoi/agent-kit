import { useAgent, usePaseo, useWorkspace } from "@getpaseo/plugin/client";
import { boardKey } from "./data";
import { useBoardQuery } from "./query";
import { boardRefreshMs, isOrchestrator, resolveAgentBoard } from "./scope";

export function useAgentBoardScope(hostId: string, workspaceId: string, agentId: string) {
  const labels = useAgent(agentId, (agent) => agent.workspaceId === workspaceId ? agent.labels : null);
  const projectId = useWorkspace(workspaceId, (workspace) =>
    workspace.projectKind === "git" && !workspace.archivingAt ? workspace.projectId : null);
  const paseo = usePaseo();
  return useBoardQuery(hostId, {
    queryKey: [...boardKey(hostId), "agent-scope", agentId, projectId, labels],
    enabled: Boolean(labels && projectId),
    queryFn: () => labels && projectId ? resolveAgentBoard(paseo, labels, hostId, projectId) : null,
    initialData: labels && projectId && isOrchestrator(labels) ? { kind: "project" } as const : undefined,
    refetchInterval: boardRefreshMs,
  });
}
