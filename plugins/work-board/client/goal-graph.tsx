import { useState } from "react";
import { View } from "react-native";
import type { PluginScreenProps } from "@getpaseo/plugin/client";
import { z } from "zod";
import { repositoryKey, slug, type BoardGoal, type GoalRepository } from "../shared/board";
import { boardLinkLabels } from "../shared/board-links";
import { boardReadError, errorText, useGoalList } from "./data";
import { dependencyGraph, type DependencyView } from "./dependency-graph";
import type { WorkNode } from "./goal-dependencies";
import { findGoal, goalMilestoneSummary } from "./goal-data";
import { goalScreenId } from "./scope";
import { BoardAppearance, Copy, Card, Chip, Button, Page, styles } from "./ui";

export const goalGraphId = "board-dependencies";
export const goalGraphParams = z.object({
  repositoryKey, goalId: slug, view: z.enum(["map", "path"]),
});

export function GoalDependencyScreen(props: Pick<PluginScreenProps, "theme" | "layout" | "host" | "navigation" | "openScreen">
  & { params: Readonly<Record<string, string>>; workspaceId?: string }) {
  const parsed = goalGraphParams.safeParse(props.params);
  const workspaceId = props.workspaceId ?? props.params.workspaceId;
  const scope = workspaceId ? { kind: "workspace", workspaceId } as const : { kind: "global" } as const;
  const list = useGoalList({ scope, repositoryKey: parsed.data?.repositoryKey }, props.host.id, parsed.success);
  const repo = list.data?.repositories.find(({ repository_key }) => repository_key === parsed.data?.repositoryKey);
  const goal = repo && parsed.success && findGoal(repo.goals, parsed.data.goalId);
  return <BoardAppearance.Provider value={{ theme: props.theme, layout: props.layout, openScreen: props.openScreen }}>
    <Page>
      {boardReadError(list) && <Copy tone="warning">{errorText(list.error)}</Copy>}
      {parsed.success && list.isPending && <Copy tone="muted">Loading dependencies…</Copy>}
      {parsed.success && list.isSuccess && !goal && <Copy tone="muted">This goal is no longer on the board.</Copy>}
      {repo && goal && parsed.success && <GoalDependencyGraph key={`${goal.id}/${parsed.data.view}`}
        goal={goal} repo={repo} initialView={parsed.data.view} now={list.dataUpdatedAt} open={(node, agentId) => {
          if (agentId && props.navigation) {
            props.navigation.openAgent({ agentId, serverId: props.host.id });
          } else {
            props.openScreen({ screenId: goalScreenId, params: { repositoryKey: repo.repository_key,
              goalId: node.goalId, ...(workspaceId ? { workspaceId } : {}),
              ...(node.item ? { deliverable: node.item.deliverable } : node.step ? { stepId: node.step.id } : {}) } });
          }
        }} />}
    </Page>
  </BoardAppearance.Provider>;
}

export function GoalDependencyGraph({ goal, repo, initialView, now, open }: {
  goal: BoardGoal;
  repo: GoalRepository;
  initialView: DependencyView;
  now: number;
  open: (node: WorkNode, agentId?: string) => void;
}) {
  const [mode, setMode] = useState(initialView);
  const [details, setDetails] = useState(false);
  const [width, setWidth] = useState(0);
  const graph = dependencyGraph(goal, repo.goals, mode, now);
  const milestone = goalMilestoneSummary(graph);
  return <View style={styles.section} onLayout={({ nativeEvent }) => setWidth(nativeEvent.layout.width)}>
    <Copy heading="page">Dependencies</Copy>
    <Copy heading="item">{boardLinkLabels(goal.title)}</Copy>
    {milestone && <Copy>{milestone}</Copy>}
    <Copy tone="muted">Each box is a board item or goal step. An arrow means the earlier box has to finish before the next one can proceed. Columns show that order.</Copy>
    {graph.hasRecordedCycle && <Copy tone="warning">Some prerequisites form a loop. The board needs a dependency update to show their order.</Copy>}
    <View style={styles.row}>
      <Button label="Next milestone" selected={mode === "path"} press={() => setMode("path")} />
      <Button label="All dependencies" selected={mode === "map"} press={() => setMode("map")} />
    </View>
    <View style={width >= 690 && graph.columns.length <= 3
      ? { flexDirection: "row", alignItems: "flex-start", gap: 12 } : styles.section}>
      {graph.columns.map(([depth, nodes]) => <View key={depth} style={{ ...styles.stack, flex: 1 }}>
        <Copy heading="section">{depth === 0 ? "First" : `After column ${depth}`}</Copy>
        {nodes.map((node) => {
          const state = graph.state(node);
          const worker = node.item?.derived.worker;
          return <Card key={node.key} highlighted={graph.path.has(node.key)}>
            <Button label={node.title} quiet press={() => open(node)} />
            <Chip tone={state.tone}>{state.text}</Chip>
            {graph.waits(node).map(({ target, mode }, index) => target && (
              <Copy key={`${target.key}/${mode}/${index}`} tone="muted">
                {target.title} → {node.title}
              </Copy>
            ))}
            {worker && (worker.status === "running" || worker.status === "initializing") &&
              <Button label="Open worker chat" quiet press={() => open(node, worker.agent.id)} />}
          </Card>;
        })}
      </View>)}
    </View>
    {!graph.nodes.length && <Copy tone="muted">No work is recorded for this goal.</Copy>}
    <Button label={details ? "Hide details" : "Details"} quiet press={() => setDetails(!details)} />
    {details && !graph.hasRecordedCycle &&
      <Copy tone="muted">Longest recorded chain · {graph.longestRecordedChain} {graph.longestRecordedChain === 1 ? "item or step" : "items and steps"}</Copy>}
  </View>;
}
