import {
  useRpc,
  type PluginAgentPanelProps,
  type PluginScreenParams,
  type PluginScreenProps,
} from "@getpaseo/plugin/client";
import { useState, type ReactNode } from "react";
import { View } from "react-native";
import { repositoryKey } from "../shared/board";
import { boardVersionsRpc } from "../shared/versions";
import { BoardReadWarnings } from "./board-read-warnings";
import { BoardActions } from "./actions";
import { boardKey, boardReadError, errorText, useBoardList, useGoalList } from "./data";
import { reviewWorkspaceFromParams, type ReviewWorkspace } from "./design-review";
import { successorDeliverable } from "./goal-data";
import { GoalScreen } from "./goal-screen";
import { useBoardQuery } from "./query";
import { goalScreenId } from "./scope";
import { BoardAppearance, Button, Copy, Page, styles } from "./ui";
import { useAgentBoardScope } from "./use-agent-board-scope";
import { DeliverableView, Overview, ProjectView } from "./views";

type SurfaceProps = Pick<PluginScreenProps, "theme" | "host" | "layout" | "navigation" | "openScreen">;

export function Surface({ theme, host, layout, navigation, openScreen, reviewWorkspace, children }: SurfaceProps & {
  reviewWorkspace?: ReviewWorkspace; children: ReactNode;
}) {
  return <BoardAppearance.Provider value={{ theme, layout, openScreen }}>
    <BoardActions.Provider value={{ host, navigation, reviewWorkspace }}>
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
  selectProject: (key?: string) => void;
  openGoals: (key: string, workspaceId?: string) => void;
};

export function BoardScreen(props: ScreenProps) {
  const { host, layout, params, selectProject, openGoals } = props;
  const key = repositoryKey.safeParse(params.repositoryKey).data;
  const workspaceId = key && params.workspaceId?.length <= 256 ? params.workspaceId : undefined;
  const catalog = useBoardList(host.id, { kind: "global" });
  const loadVersions = useRpc(boardVersionsRpc);
  const versions = useBoardQuery(host.id, {
    queryKey: [...boardKey(host.id), "versions"],
    queryFn: () => loadVersions({}),
    enabled: !key,
    staleTime: 60_000,
  });
  const selected = catalog.data?.repositories.find((repo) => repo.repository_key === key);
  const unavailable = catalog.data?.unavailableProjects?.filter((row) => !key || row.repositoryKey === key);
  // The poll timestamp advances question ages even when the data is unchanged.
  const now = catalog.dataUpdatedAt;
  const [width, setWidth] = useState(0);

  return <Surface {...props} reviewWorkspace={reviewWorkspaceFromParams(params, host.id)}>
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
        {!workspaceId && <Refresh refresh={() => {
          void catalog.refetch();
          if (!key) void versions.refetch();
        }} loading={catalog.isFetching} error={boardReadError(catalog)} />}
      </View>
      {!workspaceId && <BoardReadWarnings projects={unavailable} />}
      {workspaceId && key ? <WorkspaceProject host={host} workspaceId={workspaceId} expectedKey={key}
        compact={layout.compact || width < 720} />
        : selected ? <ProjectView key={key} repo={selected} now={now}
          refreshProject={async () => (await catalog.refetch({ throwOnError: true })).data}
          compact={layout.compact || width < 720} />
        : key && catalog.data ? !unavailable?.length && <Copy tone="muted">This repository is no longer on the work board. Choose a project above.</Copy>
        : catalog.data ? <Overview hostId={host.id} repositories={catalog.data.repositories}
          now={now} openProject={selectProject} versions={versions.data} />
        : catalog.isPending && <Copy tone="muted">Loading work board…</Copy>}
    </View>
  </Surface>;
}

function WorkspaceProject({ host, workspaceId, expectedKey, compact }: {
  host: SurfaceProps["host"]; workspaceId: string; expectedKey: string; compact: boolean;
}) {
  const scope = { kind: "workspace", workspaceId } as const;
  const board = useBoardList(host.id, scope);
  const repo = board.data?.repositories[0];
  const matches = repo?.repository_key === expectedKey;

  return <>
    <Refresh refresh={() => { void board.refetch(); }} loading={board.isFetching} error={boardReadError(board)} />
    {matches && repo ? <ProjectView repo={repo} scope={scope} now={board.dataUpdatedAt} compact={compact}
      refreshProject={async () => (await board.refetch({ throwOnError: true })).data} />
      : repo ? <Copy tone="warning">This workspace belongs to a different repository now.</Copy>
      : board.isPending && <Copy tone="muted">Loading project board…</Copy>}
  </>;
}

export function AgentBoardPanel(props: PluginAgentPanelProps) {
  const { host, workspaceId, params } = props;
  const resolution = useAgentBoardScope(host.id, workspaceId, params.agentId);
  if (resolution.data?.kind === "project") {
    return <ProjectGoalsPanel key={`${params.agentId}/${workspaceId}`} {...props} />;
  }

  return <Surface {...props} reviewWorkspace={{ workspaceId, serverId: host.id }}>
    <View style={styles.section}>
      {resolution.data?.kind === "deliverable" ? <ScopedBoard key={params.agentId} host={host}
        workspaceId={workspaceId} openScreen={props.openScreen} deliverable={resolution.data.deliverable}
        highlight={resolution.data.worker ? params.agentId : undefined} />
        : resolution.isError ? <Refresh refresh={() => { void resolution.refetch(); }}
          loading={resolution.isFetching} error={resolution.error} />
        : resolution.isFetching ? <Copy tone="muted">Resolving this agent’s board…</Copy>
        : <Copy tone="muted">This agent needs a Git workspace and either an Orchestrator role, a Lead deliverable, or a parent Lead with a deliverable.</Copy>}
    </View>
  </Surface>;
}

function ProjectGoalsPanel({ workspaceId, layout, ...props }: PluginAgentPanelProps) {
  const [route, setRoute] = useState<PluginScreenParams>({});
  const [width, setWidth] = useState(0);

  return <View style={{ flex: 1 }} onLayout={({ nativeEvent }) => setWidth(nativeEvent.layout.width)}>
    <GoalScreen {...props} layout={{ ...layout, compact: layout.compact || width < 720 }}
      params={{ ...route, workspaceId }} open={setRoute} projectOnly />
  </View>;
}

function ScopedBoard({ host, workspaceId, deliverable, highlight, openScreen }: {
  host: SurfaceProps["host"]; workspaceId: string; deliverable: string; highlight?: string; openScreen: SurfaceProps["openScreen"];
}) {
  const scope = { kind: "workspace", workspaceId } as const;
  const board = useBoardList(host.id, scope, deliverable);
  const repo = board.data?.repositories[0];
  const item = repo?.items.find((row) => row.deliverable === deliverable);
  const goals = useGoalList({ scope, repositoryKey: repo?.repository_key }, host.id, Boolean(item));
  const projectGoals = goals.data?.repositories.find(({ repository_key }) => repository_key === repo?.repository_key)?.goals;
  const goal = projectGoals?.find(({ deliverables }) =>
    deliverables.some((row) => row.deliverable === deliverable && row.repository_key === repo?.repository_key));
  const successor = successorDeliverable(item, projectGoals);
  const empty = "No board entries yet. The board fills as the Orchestrator records project work and Leads record their deliverables.";
  return <>
    <Refresh refresh={() => { void board.refetch(); }} loading={board.isFetching} error={boardReadError(board)} />
    {repo ? item ? <DeliverableView repo={repo} item={item} scope={scope} now={board.dataUpdatedAt} highlight={highlight} goal={goal}
      successor={successor && { title: successor.item.title,
        open: () => openScreen({ screenId: goalScreenId, params: { workspaceId,
          repositoryKey: repo.repository_key, goalId: successor.goalId, deliverable: successor.item.deliverable } }) }}
      openGoal={goal && ((stepId) => openScreen({ screenId: goalScreenId,
        params: { workspaceId, repositoryKey: repo.repository_key, goalId: goal.id, ...(stepId ? { stepId } : {}) } }))} />
      : <Copy tone="muted">{repo.items.length ? `No board entry for ${deliverable}. ` : ""}{empty}</Copy>
      : board.isPending ? <Copy tone="muted">Loading scoped board…</Copy> : <Copy tone="muted">{empty}</Copy>}
  </>;
}
