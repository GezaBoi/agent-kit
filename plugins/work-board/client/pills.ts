import type { PluginButtonRegistration, PluginClientContext } from "@getpaseo/plugin/client";
import { collectPages } from "../shared/pages";
import { boardListRpc } from "../shared/board";
import { agentPanelId, boardRefreshMs, canOpenAgentBoard, isOrchestrator, parentId, resolveAgentBoard } from "./scope";

type Agent = {
  id: string;
  workspaceId?: string | null;
  labels: Readonly<Record<string, string>>;
  archivedAt?: string | null;
  internal?: boolean;
  background?: boolean;
};

export function registerBoardPills(client: PluginClientContext) {
  const lifetime = new AbortController();
  const agents = new Map<string, Agent>();
  const pills = new Map<string, { workspaceId: string; label: string; button: PluginButtonRegistration }>();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let connecting = false;
  let running = false;
  let dirty = false;

  function remove(id: string) {
    pills.get(id)?.button.remove();
    pills.delete(id);
  }

  function schedule() {
    dirty = true;
    if (!running && !timer && !lifetime.signal.aborted) {
      timer = setTimeout(() => { timer = undefined; void refresh(); }, 500);
    }
  }

  const remember = (agent: Agent) => {
    const old = agents.get(agent.id);
    if (agent.archivedAt || agent.internal || agent.background || !agent.workspaceId) {
      remove(agent.id);
      if (agents.delete(agent.id)) schedule();
      return;
    }
    agents.set(agent.id, agent);
    if (old?.workspaceId !== agent.workspaceId || old.labels.role !== agent.labels.role
      || old.labels.deliverable !== agent.labels.deliverable
      || old.labels["paseo.parent-agent-id"] !== agent.labels["paseo.parent-agent-id"]
      || old.labels["paseo.parent-server-id"] !== agent.labels["paseo.parent-server-id"]) schedule();
  };

  function hostFor(agent: Agent) {
    return client.paseo.agents.ref(agent.id).address.serverId;
  }

  async function refresh() {
    if (lifetime.signal.aborted) return;
    running = true;
    dirty = false;
    const byWorkspace = new Map<string, Agent[]>();
    for (const agent of agents.values()) {
      if (!agent.workspaceId || (!isOrchestrator(agent.labels)
        && agent.labels.role?.trim().toLowerCase() !== "lead" && !parentId(agent.labels, hostFor(agent)))) {
        remove(agent.id);
        continue;
      }
      const group = byWorkspace.get(agent.workspaceId) ?? [];
      group.push(agent);
      byWorkspace.set(agent.workspaceId, group);
    }

    try {
      // Share the board read across a workspace's agents. Keep daemon CLI concurrency bounded.
      for (const [workspaceId, group] of byWorkspace) {
        if (lifetime.signal.aborted) break;
        try {
          const workspace = await client.paseo.workspaces.ref(workspaceId).refresh();
          if (!workspace || workspace.id !== workspaceId || workspace.projectKind !== "git" || workspace.archivingAt) {
            for (const agent of group) remove(agent.id);
            continue;
          }
          const projectId = workspace.projectId;
          let repo;
          try {
            ({ repositories: [repo] } = await client.rpc(boardListRpc, { scope: { kind: "workspace", workspaceId } }));
          } catch { /* The pill remains useful before the board has been created. */ }
          for (const agent of group) {
            if (lifetime.signal.aborted) break;
            const scope = await resolveAgentBoard(client.paseo, agent.labels, hostFor(agent), projectId).catch(() => null);
            if (lifetime.signal.aborted || agents.get(agent.id)?.workspaceId !== workspaceId) continue;
            if (!scope) {
              remove(agent.id);
              continue;
            }
            if (!canOpenAgentBoard(scope, repo?.items.map((item) => item.deliverable) ?? [])) {
              remove(agent.id);
              continue;
            }
            const items = scope.kind === "project" ? repo?.items ?? []
              : (repo?.items ?? []).filter((item) => item.deliverable === scope.deliverable);
            const count = items.reduce((total, item) => total + item.derived.open_question_count + item.blockers.length, 0);
            const label = count ? `Board · ${count}` : "Board";
            const old = pills.get(agent.id);
            if (old?.workspaceId === workspaceId) {
              if (old.label !== label) {
                old.button.update({ label });
                old.label = label;
              }
              continue;
            }
            remove(agent.id);
            const button = client.addComposerPill({
              id: "board", workspaceId, agentId: agent.id,
              button: {
                title: "Open scoped work board", icon: "LayoutGrid", label,
                behavior: {
                  kind: "action",
                  onPress: () => client.openPanel(agentPanelId, { workspaceId, agentId: agent.id }),
                },
              },
            });
            pills.set(agent.id, { workspaceId, label, button });
          }
        } catch {
          for (const agent of group) remove(agent.id);
        }
      }
    } finally {
      running = false;
      if (dirty) schedule();
    }
  }

  const connect = () => {
    if (connecting || lifetime.signal.aborted) return;
    connecting = true;
    void collectPages((cursor) => client.paseo.agents.list({
      filter: { includeArchived: false, includeInternal: false, includeBackground: false },
      sort: [{ key: "created_at", direction: "asc" }],
      page: { limit: 100, cursor },
      signal: lifetime.signal,
    })).then((entries) => {
      if (lifetime.signal.aborted) return;
      const seen = new Set(entries.map(({ agent }) => agent.id));
      for (const id of agents.keys()) {
        if (!seen.has(id)) {
          agents.delete(id);
          remove(id);
          schedule();
        }
      }
      for (const { agent } of entries) remember(agent);
    }).catch(() => {}).finally(() => { connecting = false; });
  };
  connect();
  const poll = setInterval(() => {
    connect();
    schedule();
  }, boardRefreshMs);
  return {
    refresh: schedule,
    dispose() {
      lifetime.abort();
      clearTimeout(timer);
      clearInterval(poll);
      for (const id of pills.keys()) remove(id);
    },
  };
}
