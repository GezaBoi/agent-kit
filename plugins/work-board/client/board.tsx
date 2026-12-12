import {
  type PluginAgentPanelProps,
  type PluginScreenProps,
  useAgent,
  usePaseo,
  useWorkspace,
} from "@getpaseo/plugin/client";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState, type ReactNode } from "react";
import { View } from "react-native";
import { repositoryKey, type BoardScope } from "../shared/board";
import { BoardActions } from "./actions";
import { boardKey, errorText, useBoardList } from "./data";
import { boardRefreshMs, resolveAgentBoard, type AgentBoardScope } from "./scope";
import { BoardAppearance, Button, Copy, Page, styles } from "./ui";
import { DeliverableView, Overview, ProjectView } from "./views";

type SurfaceProps = Pick<PluginScreenProps, "theme" | "host" | "layout" | "navigation"> & { refreshBadges: () => void };

function Surface({ theme, host, layout, navigation, refreshBadges, children }: SurfaceProps & { children: ReactNode }) {
  return <BoardAppearance.Provider value={{ theme, layout }}>
    <BoardActions.Provider value={{ host, navigation, refreshBadges }}>
      <Page>{children}</Page>
    </BoardActions.Provider>
  </BoardAppearance.Provider>;
}

function Refresh({ refresh, loading, error }: { refresh: () => void; loading: boolean; error?: Error | null }) {
  return <View style={styles.split}>
    {error && <Copy tone="warning">{errorText(error)}</Copy>}
    <Button label={loading ? "Refreshing…" : "Refresh board"} disabled={loading} press={refresh} />
  </View>;
}

type ScreenProps = PluginScreenProps & {
  refreshBadges: () => void;
  selectProject: (key?: string) => void;
  rememberProject: (key: string, workspaceId?: string) => void;
  openGoals: (key: string, workspaceId?: string) => void;
};

export function BoardScreen(props: ScreenProps) {
  const { host, layout, params, rememberProject, selectProject, openGoals } = props;
  const key = repositoryKey.safeParse(params.repositoryKey).data;
  const workspaceId = key && params.workspaceId?.length <= 256 ? params.workspaceId : undefined;
  const catalog = useBoardList(host.id, { kind: "global" });
  const selected = catalog.data?.repositories.find((repo) => repo.repository_key === key);
  // The poll timestamp advances question ages even when the data is unchanged.
  const now = catalog.dataUpdatedAt;
  const [width, setWidth] = useState(0);
  useEffect(() => {
    if (selected && !workspaceId) rememberProject(selected.repository_key);
  }, [rememberProject, selected, workspaceId]);

  return <Surface {...props}>
    <View style={styles.section} onLayout={({ nativeEvent }) => setWidth(nativeEvent.layout.width)}>
      <View style={styles.split}>
        <View style={styles.row}>
          <Button label={key ? "← All projects" : "All projects"} selected={!key} press={() => selectProject()} />
          {catalog.data?.repositories.map((repo) => (
            <Button key={repo.repository_key} label={repo.project} selected={key === repo.repository_key}
              press={() => selectProject(repo.repository_key)} />
          ))}
          {key && (selected || workspaceId) && <Button label="Project goals" press={() => openGoals(key, workspaceId)} />}
        </View>
        {!workspaceId && <Refresh refresh={() => { void catalog.refetch(); }} loading={catalog.isFetching} error={catalog.error} />}
      </View>
      {workspaceId && key ? <WorkspaceProject host={host} workspaceId={workspaceId} expectedKey={key}
        compact={layout.compact || width < 720} rememberProject={rememberProject} />
        : selected ? <ProjectView key={key} repo={selected} now={now}
          compact={layout.compact || width < 720} host={host} />
        : key && catalog.data ? <Copy tone="muted">This repository is no longer on the work board. Choose a project above.</Copy>
        : catalog.data ? <Overview hostId={host.id} repositories={catalog.data.repositories} now={now} openProject={selectProject} />
        : catalog.isPending && <Copy tone="muted">Loading work board…</Copy>}
    </View>
  </Surface>;
}

function WorkspaceProject({ host, workspaceId, expectedKey, compact, rememberProject }: {
  host: SurfaceProps["host"]; workspaceId: string; expectedKey: string; compact: boolean;
  rememberProject: ScreenProps["rememberProject"];
}) {
  const scope = { kind: "workspace", workspaceId } as const;
  const board = useBoardList(host.id, scope);
  const repo = board.data?.repositories[0];
  const matches = repo?.repository_key === expectedKey;
  useEffect(() => {
    if (matches) rememberProject(expectedKey, workspaceId);
  }, [expectedKey, matches, rememberProject, workspaceId]);

  return <>
    <Refresh refresh={() => { void board.refetch(); }} loading={board.isFetching} error={board.error} />
    {matches && repo ? <ProjectView repo={repo} scope={scope} now={board.dataUpdatedAt} host={host} compact={compact} />
      : repo ? <Copy tone="warning">This workspace belongs to a different repository now.</Copy>
      : board.isPending && <Copy tone="muted">Loading project board…</Copy>}
  </>;
}

export function AgentBoardPanel(props: PluginAgentPanelProps & Pick<SurfaceProps, "refreshBadges">) {
  const { host, layout, workspaceId, params } = props;
  const [width, setWidth] = useState(0);
  const labels = useAgent(params.agentId, (agent) => agent.workspaceId === workspaceId ? agent.labels : null);
  const projectId = useWorkspace(workspaceId, (workspace) => workspace.projectKind === "git" ? workspace.projectId : null);
  const paseo = usePaseo();
  const resolution = useQuery({
    queryKey: [...boardKey(host.id), "agent-scope", params.agentId, projectId, labels],
    enabled: Boolean(labels && projectId),
    queryFn: () => labels && projectId ? resolveAgentBoard(paseo, labels, host.id, projectId) : null,
    retry: false,
    refetchInterval: boardRefreshMs,
  });
  const scope: BoardScope = { kind: "workspace", workspaceId };

  return <Surface {...props}>
    <View style={styles.section} onLayout={({ nativeEvent }) => setWidth(nativeEvent.layout.width)}>
      {resolution.data ? <ScopedBoard key={params.agentId} host={host} scope={scope} agentId={params.agentId}
        roleScope={resolution.data} compact={layout.compact || width < 720} />
        : resolution.isError ? <Refresh refresh={() => { void resolution.refetch(); }}
          loading={resolution.isFetching} error={resolution.error} />
        : resolution.isFetching ? <Copy tone="muted">Resolving this agent’s board…</Copy>
        : <Copy tone="muted">This agent needs a Git workspace and either an Orchestrator role, a Lead deliverable, or a parent Lead with a deliverable.</Copy>}
    </View>
  </Surface>;
}

function ScopedBoard({ host, scope, roleScope, agentId, compact }: {
  host: SurfaceProps["host"]; scope: BoardScope; agentId: string; compact: boolean;
  roleScope: AgentBoardScope;
}) {
  const deliverable = roleScope.kind === "deliverable" ? roleScope.deliverable : undefined;
  const board = useBoardList(host.id, scope, deliverable);
  const repo = board.data?.repositories[0];
  const item = repo?.items.find((row) => row.deliverable === deliverable);
  const empty = "No board entries yet. The board fills as the Orchestrator records project work and Leads record their deliverables.";
  return <>
    <Refresh refresh={() => { void board.refetch(); }} loading={board.isFetching} error={board.error} />
    {repo ? deliverable ? item ? <DeliverableView repo={repo} item={item} scope={scope} now={board.dataUpdatedAt}
      highlight={roleScope.kind === "deliverable" && roleScope.worker ? agentId : undefined} />
      : <Copy tone="muted">{repo?.items.length ? `No board entry for ${deliverable}. ` : ""}{empty}</Copy>
      : <ProjectView repo={repo} scope={scope} now={board.dataUpdatedAt} host={host} compact={compact} />
      : board.isPending ? <Copy tone="muted">Loading scoped board…</Copy> : <Copy tone="muted">{empty}</Copy>}
  </>;
}
