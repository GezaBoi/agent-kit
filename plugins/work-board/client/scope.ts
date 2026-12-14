import type { PluginClientContext } from "@getpaseo/plugin/client";
import { slug, type BoardItem } from "../shared/board";
import { isOrchestratorRole } from "../shared/roles";

export const fileScreenId = "file-preview";
export const screenId = "board";
export const queueScreenId = "board-queue";
export const goalScreenId = "board-goal";
export const agentPanelId = "agent-board";
export const boardRefreshMs = 60_000;

type Paseo = PluginClientContext["paseo"];
type Labels = Readonly<Record<string, string>>;
export type AgentBoardScope = { kind: "project" } | { kind: "deliverable"; deliverable: string; worker: boolean };

export function canOpenAgentBoard(scope: AgentBoardScope, deliverables: readonly string[]) {
  return scope.kind !== "deliverable" || !scope.worker || deliverables.includes(scope.deliverable);
}

export function boardPillLabel(scope: AgentBoardScope, items: readonly BoardItem[] = []) {
  if (!canOpenAgentBoard(scope, items.map((item) => item.deliverable))) return null;
  const count = items.reduce((total, item) => total + item.derived.open_question_count + item.blockers.length, 0);
  return count ? `Board · ${count}` : "Board";
}

export function isOrchestrator(labels: Labels) {
  return isOrchestratorRole(labels.role);
}

export function parentId(labels: Labels, hostId: string) {
  const parentHost = labels["paseo.parent-server-id"];
  const id = labels["paseo.parent-agent-id"];
  return (!parentHost || parentHost === hostId) && id && /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(id)
    ? id : undefined;
}

function leadDeliverable(labels: Labels) {
  if (labels.role?.trim().toLowerCase() !== "lead") return;
  return slug.safeParse(labels.deliverable).data;
}

export async function resolveAgentBoard(
  paseo: Paseo, labels: Labels, hostId: string, projectId: string,
): Promise<AgentBoardScope | null> {
  if (isOrchestrator(labels)) return { kind: "project" };
  let deliverable = leadDeliverable(labels);
  const worker = labels.role?.trim().toLowerCase() !== "lead";
  if (worker) {
    const id = parentId(labels, hostId);
    if (!id) return null;
    const result = await paseo.agents.ref(id).refresh();
    if (result?.agent.id !== id || result.agent.internal || result.project?.projectKey !== projectId) return null;
    deliverable = leadDeliverable(result.agent.labels);
  }
  return deliverable ? { kind: "deliverable", deliverable, worker } : null;
}
