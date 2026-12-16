import type { usePaseo } from "@getpaseo/plugin/client";
import { collectPages } from "../shared/pages";
import { isOrchestratorRole, orchestratorRoleLabels } from "../shared/roles";

type Agents = ReturnType<typeof usePaseo>["agents"];
type AgentDirectory = Awaited<ReturnType<Agents["list"]>>;
type Entry = AgentDirectory["entries"][number];
type Candidate = {
  agent: Pick<Entry["agent"], "id" | "title" | "labels" | "archivedAt" | "internal">;
  project?: Pick<NonNullable<Entry["project"]>, "projectKey"> | null;
};
type AgentList = (options: NonNullable<Parameters<Agents["list"]>[0]>) => Promise<{
  entries: Candidate[];
  pageInfo: AgentDirectory["pageInfo"];
}>;

export async function listProjectOrchestrators(agents: { list: AgentList }, projectId: string) {
  const candidates = new Map<string, { agentId: string; title: string }>();
  for (const role of orchestratorRoleLabels) {
    const entries = await collectPages((cursor) => agents.list({
      filter: { projectKeys: [projectId], labels: { role }, includeArchived: false },
      page: { limit: 50, cursor },
    }));
    for (const { agent, project } of entries) {
      if (project?.projectKey === projectId && isOrchestratorRole(agent.labels.role) && !agent.archivedAt && !agent.internal) {
        candidates.set(agent.id, { agentId: agent.id, title: agent.title?.trim() || agent.id });
      }
    }
  }
  return [...candidates.values()];
}

type Project = { repository_key: string; projectId: string | null };
export type RefreshProject = () => Promise<{ repositories: Project[] } | undefined>;

type RevalidateOptions = {
  repo: Project;
  refreshProject: RefreshProject;
  refreshOrchestrators: () => Promise<{ agentId: string }[] | undefined>;
  agentId: string;
  explicitlyChosen: boolean;
};

async function revalidateOrchestrator({ repo, refreshProject, refreshOrchestrators, agentId, explicitlyChosen }: RevalidateOptions) {
  const board = await refreshProject();
  if (!repo.projectId || !board?.repositories.some((row) =>
    row.repository_key === repo.repository_key && row.projectId === repo.projectId)) {
    throw new Error("The project’s repository mapping changed. Reopen the intended project board.");
  }
  const current = await refreshOrchestrators();
  if (!current?.some((agent) => agent.agentId === agentId) || (!explicitlyChosen && current.length !== 1)) {
    return { kind: "changed", multiple: Boolean(current && current.length > 1) } as const;
  }
  return { kind: "current" } as const;
}

export async function openOwnerOrchestrator({
  ...options
}: RevalidateOptions & { openAgent: () => void }) {
  const result = await revalidateOrchestrator(options);
  if (result.kind === "changed") return result;
  try {
    options.openAgent();
  } catch {
    return { kind: "navigation-failed" } as const;
  }
  return { kind: "opened" } as const;
}

export async function startOwnerWalkthrough({
  repo, refreshProject, refreshOrchestrators, agentId, explicitlyChosen, send, openAgent,
}: RevalidateOptions & {
  send: ReturnType<Agents["ref"]>["send"];
  openAgent: () => void;
}) {
  const result = await revalidateOrchestrator({ repo, refreshProject, refreshOrchestrators, agentId, explicitlyChosen });
  if (result.kind === "changed") return result;
  await send("/o", { activeTurnBehavior: "queue" });
  try {
    openAgent();
  } catch {
    return { kind: "navigation-failed" } as const;
  }
  return { kind: "opened" } as const;
}
