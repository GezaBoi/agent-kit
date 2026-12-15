import type { PluginScreenParams, PluginScreenProps, PluginSidebarViewProps } from "@getpaseo/plugin/client";
import { useState } from "react";
import { Pressable, ScrollView, Text, View } from "react-native";
import { boardLinkLabels, parseBoardLinks } from "../shared/board-links";
import type { FileTarget } from "../shared/file-preview";
import { BoardLinks, itemFileTarget } from "./board-links";
import type { BoardGoal, BoardScope, GoalRepository } from "../shared/board";
import { errorText, useGoalList } from "./data";
import { goalOverview, goalProgress, goalStatusLabel, type GoalAsk } from "./goal-data";
import { Later } from "./later";
import { ProjectWalkthrough } from "./walkthrough";

// The SDK's theme type omits the typography tokens exposed by newer clients.
type Theme = PluginSidebarViewProps["theme"] & { fontSize?: { sm?: number; base?: number } };
type OpenGoal = (params: PluginScreenParams) => void;

export function sinceLabel(since: string, now: number) {
  const date = new Date(since);
  const today = new Date(now);
  const label = date.toDateString() === today.toDateString() ? "today"
    : date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  return `since ${label}`;
}

function RowText({ theme, text, small, muted, warning, target, lines = 1 }: {
  theme: Theme; text: string; small?: boolean; muted?: boolean; warning?: boolean; target?: FileTarget; lines?: number;
}) {
  const linked = target && hasLinks(text);
  return <Text numberOfLines={linked ? undefined : lines} style={{
    color: warning ? theme.colors.statusWarning : muted ? theme.colors.foregroundMuted : theme.colors.foreground,
    fontSize: theme.fontSize?.sm ?? 12, lineHeight: small ? 15 : 17,
    fontWeight: small ? "400" : "600", flexShrink: 1, minWidth: 0,
  }}>{target ? <BoardLinks text={text} target={target} /> : text}</Text>;
}

function hasLinks(text: string) {
  return parseBoardLinks(text).some(({ path, href }) => path || href);
}

function statusLine(goal: BoardGoal, now: number) {
  const label = goalStatusLabel(goal);
  if (goal.status === "done" && goal.done_at) return `${label} ${sinceLabel(goal.done_at, now).replace(/^since /, "")}`;
  if (goal.status === "idle" && goal.parked && !hasLinks(goal.parked.reason)) return `${label} · ${goal.parked.reason}`;
  if (goal.status === "active" && goal.live_running_status === "in_review") {
    const review = goal.deliverables.find((item) => item.status === "in_review");
    const pr = review?.pr;
    if (pr) return `${label} · PR #${pr.number}${pr.review ? ` · ${pr.review}` : ""}`;
  }
  if (goal.status === "active") {
    const count = goal.remaining_steps.length;
    return [label, count ? `${count} ${count === 1 ? "step" : "steps"} left` : ""].filter(Boolean).join(" · ");
  }
  return label;
}

export function GoalRow({ theme, repo, goal, asks, now, open, scope }: {
  theme: Theme; repo: Pick<GoalRepository, "repository_key">; goal: BoardGoal; asks: GoalAsk[]; scope: BoardScope;
  now: number; open: OpenGoal;
}) {
  const { colors } = theme;
  const phase = goal.status !== "done" && goalProgress(goal.steps).chip;
  const muted = goal.status === "idle" || goal.status === "scheduled" || goal.status === "done";
  const pointer = asks[0] ? `↑ Waiting on you ${sinceLabel(asks[0].since, now)}` : null;
  const running = goal.status === "active";
  const summary = pointer && !running ? pointer : statusLine(goal, now);
  const files = { scope, repositoryKey: repo.repository_key, goalId: goal.id };
  const titleLinks = hasLinks(goal.title);
  const current = running ? goal.deliverables.find((item) => item.status === "in_progress") : undefined;
  const next = current?.next;
  const nextLinks = next && hasLinks(next);
  const parked = goal.status === "idle" ? goal.parked?.reason : undefined;
  const parkedLinks = parked && hasLinks(parked);
  return <View style={{ borderWidth: 1, borderRadius: 6, borderColor: colors.border, backgroundColor: colors.surface1 }}>
    {titleLinks && <View style={{ paddingHorizontal: 10, paddingTop: 6 }}>
      <RowText theme={theme} text={goal.title} target={files} muted={muted} lines={2} />
    </View>}
    <Pressable
      accessibilityRole="button"
      accessibilityLabel={`${boardLinkLabels(goal.title)}, ${summary}${pointer && running ? `, ${pointer}` : ""}${phase ? `, ${phase}` : ""}`}
      onPress={() => open({ repositoryKey: repo.repository_key, goalId: goal.id })}
      style={({ pressed }) => ({
        minHeight: 44, paddingHorizontal: 10, paddingVertical: 6, gap: 8, flexDirection: "row",
        alignItems: "center", borderRadius: 6,
        backgroundColor: pressed ? colors.surface2 : colors.surface1,
      })}
    >
      <View style={{ flex: 1, minWidth: 0, gap: 2 }}>
        {!titleLinks && <RowText theme={theme} text={boardLinkLabels(goal.title)} muted={muted} lines={2} />}
        <View style={{ flexDirection: "row", alignItems: "center", minWidth: 0, gap: 6 }}>
          {phase && <View style={{ maxWidth: "48%", flexShrink: 1, borderRadius: 4, paddingHorizontal: 5, backgroundColor: colors.surface2 }}>
            <RowText theme={theme} text={phase} small />
          </View>}
          <RowText theme={theme} text={boardLinkLabels(next && !nextLinks ? `${summary} · ${next}` : summary)} small muted warning={Boolean(pointer && !running)} />
        </View>
        {pointer && running && <RowText theme={theme} text={pointer} small warning />}
      </View>
      <Text accessible={false} style={{ color: colors.foregroundMuted }}>›</Text>
    </Pressable>
    {(nextLinks || parkedLinks) && <View style={{ paddingHorizontal: 10, paddingBottom: 6, gap: 2 }}>
      {nextLinks && current && <RowText theme={theme} text={next} target={itemFileTarget(current, scope)} small muted />}
      {parkedLinks && <RowText theme={theme} text={parked} target={files} small muted />}
    </View>}
  </View>;
}

function WaitRow({ ask, theme, now, open, compact, scope }: { ask: GoalAsk; theme: Theme; now: number; open: OpenGoal; compact: boolean; scope: BoardScope }) {
  const { colors } = theme;
  const where = `${ask.repo.project} · ${ask.goal.title}`;
  const wait = `${sinceLabel(ask.since, now)}${ask.aged ? ` · ${Math.floor((now - Date.parse(ask.since)) / 86_400_000)}d` : ""}`;
  return <View style={{ minHeight: 44, paddingHorizontal: 10, paddingVertical: 7, gap: 3, borderBottomWidth: 1,
    borderColor: colors.border, backgroundColor: colors.surface1 }}>
    <Pressable accessibilityRole="button" accessibilityLabel={`${boardLinkLabels(where)}, ${wait}`}
      onPress={() => open({
        repositoryKey: ask.repo.repository_key, goalId: ask.goal.id, askDeliverable: ask.item.deliverable,
        ...(ask.question ? { questionId: ask.question.id } : {}),
      })}
      style={{ flexDirection: "row", alignItems: "baseline", justifyContent: "space-between", gap: 6, minWidth: 0 }}>
      <View style={{ flex: 1, minWidth: 0 }}><RowText theme={theme} text={`${boardLinkLabels(where)} ›`} lines={2} /></View>
      {!compact && <RowText theme={theme} text={wait} small muted warning={ask.aged} />}
    </Pressable>
    <RowText theme={theme} text={ask.question ? `Question · ${ask.text}` : ask.text}
      target={itemFileTarget(ask.item, scope)} lines={2} small muted />
    {compact && <RowText theme={theme} text={wait} small muted warning={ask.aged} />}
  </View>;
}

function ProjectGoals({ group, theme, now, open, scope }: {
  group: ReturnType<typeof goalOverview>["groups"][number]; theme: Theme; now: number; open: OpenGoal; scope: BoardScope;
}) {
  const { repo, rows, parked } = group;
  const [showParked, setShowParked] = useState(false);
  return <View style={{ gap: 4 }}>
    <Text accessibilityRole="header" style={{ color: theme.colors.foregroundMuted, fontWeight: "700",
      fontSize: theme.fontSize?.sm ?? 12 }}>{repo.project} · {rows.length} {rows.length === 1 ? "goal" : "goals"}</Text>
    {rows.map((row) => <GoalRow key={row.goal.id} {...row} repo={repo} theme={theme} now={now} open={open} scope={scope} />)}
    {parked.length > 0 && <>
      <Pressable accessibilityRole="button" accessibilityState={{ expanded: showParked }}
        style={{ minHeight: 36, justifyContent: "center" }} onPress={() => setShowParked((shown) => !shown)}>
        <RowText theme={theme} text={`Parked (${parked.length}) · ${showParked ? "Hide" : "Show"}`} small muted />
      </Pressable>
      {showParked && parked.map((row) => <GoalRow key={row.goal.id} {...row}
        repo={repo} theme={theme} now={now} open={open} scope={scope} />)}
    </>}
  </View>;
}

export function GoalsOverview({ theme, layout, open, openDeliverables, projectOnly, scope = { kind: "global" }, repositoryKey, walkthrough }: {
  theme: Theme; layout: PluginSidebarViewProps["layout"]; open: OpenGoal;
  openDeliverables?: OpenGoal; projectOnly?: boolean; scope?: BoardScope; repositoryKey?: string;
  walkthrough?: Pick<PluginScreenProps, "host" | "navigation">;
}) {
  const list = useGoalList({ scope, repositoryKey, sidebar: true }, walkthrough?.host.id);
  const now = list.dataUpdatedAt;
  const model = goalOverview(list.data?.repositories ?? [], now);
  const [showDone, setShowDone] = useState(false);
  const workspaceId = scope.kind === "workspace" ? scope.workspaceId : undefined;
  const projectScoped = Boolean(workspaceId || repositoryKey);
  const project = projectScoped ? list.data?.repositories[0] : undefined;
  const openGoal: OpenGoal = (params) => open(workspaceId ? { ...params, workspaceId } : params);
  return <ScrollView style={{ flex: 1, backgroundColor: theme.colors.surface0 }}
    contentContainerStyle={{ padding: layout.compact ? 8 : 12, paddingBottom: 22, gap: 14 }}>
    <View style={{ flexDirection: "row", flexWrap: "wrap", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
      <Text accessibilityRole="header" style={{ color: theme.colors.foreground, fontSize: theme.fontSize?.base ?? 14,
        fontWeight: "700" }}>Work board</Text>
      {projectScoped && !projectOnly && <Pressable accessibilityRole="link" onPress={() => open({})}
        style={{ minHeight: 36, justifyContent: "center" }}>
        <RowText theme={theme} text="All projects" small muted />
      </Pressable>}
      {openDeliverables && (!projectScoped || project) && <Pressable accessibilityRole="link"
        onPress={() => openDeliverables(project
          ? { repositoryKey: project.repository_key, ...(workspaceId ? { workspaceId } : {}) } : {})}
        style={{ minHeight: 36, justifyContent: "center" }}>
        <RowText theme={theme} text="All deliverables" small muted />
      </Pressable>}
      <Pressable accessibilityRole="button" accessibilityLabel="Refresh work board"
        accessibilityState={{ disabled: list.isFetching }} disabled={list.isFetching} hitSlop={6}
        onPress={() => { void list.refetch(); }} style={{ minHeight: 36, justifyContent: "center" }}>
        <RowText theme={theme} text={list.isFetching ? "Refreshing…" : "Refresh"} small muted />
      </Pressable>
    </View>
    {project && walkthrough && <ProjectWalkthrough key={`${walkthrough.host.id}/${project.repository_key}/${project.projectId}`}
      {...walkthrough} repo={project} compact={layout.compact}
      refreshProject={async () => (await list.refetch({ throwOnError: true })).data} />}
    {list.isError && <RowText theme={theme} text={errorText(list.error)} warning lines={3} />}
    {list.isPending && <RowText theme={theme} text="Loading goals…" small muted />}
    {list.data && <>
      <View style={{ gap: 5 }}>
        <Text accessibilityRole="header" style={{ color: theme.colors.statusWarning, fontWeight: "700",
          fontSize: theme.fontSize?.sm ?? 12 }}>Waiting on you ({model.waiting.length})</Text>
        {model.waiting.length > 0 && <View style={{ borderWidth: 1, borderColor: theme.colors.statusWarning, borderRadius: 7, overflow: "hidden" }}>
          {model.waiting.map((ask) => <WaitRow key={ask.key} ask={ask} theme={theme} now={now} open={openGoal} compact={layout.compact} scope={scope} />)}
        </View>}
      </View>
      <Later theme={theme} rows={model.later.map(({ repo, goal, item, ...row }) => ({
        ...row, title: `${repo.project} · ${boardLinkLabels(item.title)}`, target: itemFileTarget(item, scope),
        open: () => openGoal({ repositoryKey: repo.repository_key, goalId: goal.id, deliverable: item.deliverable }),
      }))} />
      {!model.groups.length && <RowText theme={theme} text="No open goals." small muted />}
      {model.groups.map((group) => <ProjectGoals key={group.repo.repository_key}
        group={group} theme={theme} now={now} open={openGoal} scope={scope} />)}
      {model.recent.length > 0 && <View style={{ gap: 4 }}>
        <Pressable accessibilityRole="button" accessibilityState={{ expanded: showDone }}
          style={{ minHeight: 36, justifyContent: "center" }} onPress={() => setShowDone(!showDone)}>
          <RowText theme={theme} text={`${model.recent.length} done this week · ${showDone ? "Hide" : "Show ›"}`} small muted />
        </Pressable>
        {showDone && model.recent.map(({ repo, goal }) => <GoalRow key={`${repo.repository_key}/${goal.id}`}
          repo={repo} goal={goal} asks={[]} theme={theme} now={now} open={openGoal} scope={scope} />)}
      </View>}
    </>}
  </ScrollView>;
}
