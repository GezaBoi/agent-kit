import type { PluginScreenParams, PluginScreenProps, PluginSidebarViewProps } from "@getpaseo/plugin/client";
import { useState } from "react";
import { Pressable, ScrollView, Text, View } from "react-native";
import { boardLinkLabels, parseBoardLinks } from "../shared/board-links";
import type { FileTarget } from "../shared/file-preview";
import { BoardLinks, BoardText, itemFileTarget } from "./board-links";
import { discussionReceipt, type BoardGoal, type BoardScope, type GoalRepository } from "../shared/board";
import { boardReadError, errorText, useGoalList } from "./data";
import { goalMilestoneSummary, goalOutsideDue, goalOverview, goalProgress, goalStatusLabel, readyToClose, sinceLabel, type GoalAsk } from "./goal-data";
import { goalWork } from "./goal-dependencies";
import { GoalReviewAction } from "./goal-review";
import { ProjectAgents } from "./project-agents";
import { ownerRequestCopy, questionCopy } from "../shared/question-copy";
import { Later } from "./later";
import { ProjectWalkthrough } from "./walkthrough";
import { QuestionCard } from "./actions";
import { linkedDesignReview } from "./design-review";
import { StandaloneWait } from "./owner-wait-action";
import { QuestionPreviewLinks } from "./question-details";
import { scopedTarget } from "./views";
import { useQueueSource } from "./queue-source";

// The SDK's theme type omits the typography tokens exposed by newer clients.
type Theme = PluginSidebarViewProps["theme"] & { fontSize?: { sm?: number; base?: number } };
type OpenGoal = (params: PluginScreenParams) => void;

function RowText({ theme, text, small, muted, warning, target, lines = 1, selectable }: {
  theme: Theme; text: string; small?: boolean; muted?: boolean; warning?: boolean; target?: FileTarget; lines?: number;
  selectable?: boolean;
}) {
  const linked = target && hasLinks(text);
  return <Text selectable={selectable} numberOfLines={linked || !lines ? undefined : lines} style={{
    color: warning ? theme.colors.statusWarning : muted ? theme.colors.foregroundMuted : theme.colors.foreground,
    fontSize: theme.fontSize?.sm ?? 12, lineHeight: small ? 15 : 17,
    fontWeight: small ? "400" : "600", flexShrink: 1, minWidth: 0,
  }}>{target ? <BoardLinks text={text} target={target} /> : text}</Text>;
}

function hasLinks(text: string) {
  return parseBoardLinks(text).some(({ path, href }) => path || href);
}

export function GoalRow({ theme, repo, goal, asks, open, scope, hostId, now = Date.now(), onReviewed }: {
  theme: Theme; repo: Pick<GoalRepository, "repository_key"> & Partial<Pick<GoalRepository, "goals">>;
  goal: BoardGoal; asks: GoalAsk[]; scope: BoardScope;
  open: OpenGoal;
  hostId?: string;
  now?: number;
  onReviewed?: (updated: BoardGoal) => void;
}) {
  const { colors } = theme;
  const progress = goalProgress(goal, asks);
  const muted = goal.status === "idle" || goal.status === "scheduled" || goal.status === "done";
  const attention = asks.length + goalOutsideDue(goal, repo.repository_key, now) + Number(readyToClose(goal));
  const pointer = attention ? `${attention} needs you` : "";
  const work = goalWork(goal, repo.goals ?? [goal], now);
  const summary = asks.length ? "" : goalStatusLabel(goal, true, work);
  const counts = progress.total ? `${progress.done} of ${progress.total} steps done` : "";
  const workers = asks.length && work.workers.length ? `${work.workers.length} working` : "";
  const files = { scope, repositoryKey: repo.repository_key, goalId: goal.id };
  const titleLinks = hasLinks(goal.title);
  const next = !goal.parked && goal.status !== "done" && goalMilestoneSummary(work);
  const title = boardLinkLabels(goal.title);
  const about = goal.about?.find((point) => boardLinkLabels(point).toLowerCase() !== title.toLowerCase());
  const parked = goal.parked?.reason;
  const parkedLinks = parked && hasLinks(parked);
  return <View style={{ borderWidth: 1, borderRadius: 6, borderColor: colors.border, backgroundColor: colors.surface1 }}>
    {titleLinks && <View style={{ paddingHorizontal: 10, paddingTop: 6 }}>
      <RowText theme={theme} text={goal.title} target={files} muted={muted} lines={2} />
    </View>}
    <Pressable
      accessibilityRole="button"
      accessibilityLabel={[title, about && boardLinkLabels(about), summary, counts, workers, pointer, next].filter(Boolean).join(", ")}
      onPress={() => open({ repositoryKey: repo.repository_key, goalId: goal.id })}
      style={({ pressed }) => ({
        minHeight: 44, paddingHorizontal: 10, paddingVertical: 6, gap: 8, flexDirection: "row",
        alignItems: "center", borderRadius: 6,
        backgroundColor: pressed ? colors.surface2 : colors.surface1,
      })}
    >
      <View style={{ flex: 1, minWidth: 0, gap: 2 }}>
        {!titleLinks && <RowText theme={theme} text={title} muted={muted} lines={2} />}
        {about && <RowText theme={theme} text={boardLinkLabels(about)} small lines={0} />}
        <RowText theme={theme} text={[summary, counts, workers, pointer].filter(Boolean).join(" · ")} small muted
          warning={attention > 0} lines={0} />
        {next && <RowText theme={theme} text={next} small muted lines={0} />}
        {parked && !parkedLinks && <RowText theme={theme} text={parked} small muted lines={0} />}
      </View>
      <Text accessible={false} style={{ color: colors.foregroundMuted }}>›</Text>
    </Pressable>
    {parkedLinks && <View style={{ paddingHorizontal: 10, paddingBottom: 6, gap: 2 }}>
      {parkedLinks && <RowText theme={theme} text={parked} target={files} small muted />}
    </View>}
    {(readyToClose(goal) || goal.closure) && <View style={{ paddingHorizontal: 10, paddingBottom: 8 }}>
      <GoalReviewAction scope={scope} repositoryKey={repo.repository_key} goal={goal}
        hostId={hostId} onReviewed={onReviewed} />
    </View>}
  </View>;
}

function WaitRow({ ask, theme, now, open, compact, scope, inline }: {
  ask: GoalAsk; theme: Theme; now: number; open: OpenGoal; compact: boolean; scope: BoardScope; inline: boolean;
}) {
  const { colors } = theme;
  const [expanded, setExpanded] = useState(false);
  const itemTitle = boardLinkLabels(ask.item.title);
  const where = `for ${itemTitle} · ${ask.repo.project}`;
  const fallback = `Review the request for ${itemTitle}`;
  const { headline, parts } = ask.question ? questionCopy(ask.question, fallback)
    : { ...ownerRequestCopy(ask.text, fallback), parts: [] };
  const title = boardLinkLabels(headline);
  const files = itemFileTarget(ask.item, scope);
  const linkedTitle = Boolean(ask.question && hasLinks(headline));
  const action = inline ? (expanded ? "Hide question" : "Show question") : "Open question";
  const wait = `${sinceLabel(ask.since, now)}${ask.aged ? ` · ${Math.floor((now - Date.parse(ask.since)) / 86_400_000)}d` : ""}`;
  const openGoal = () => open({
    repositoryKey: ask.repo.repository_key, goalId: ask.goal.id, askDeliverable: ask.item.deliverable,
    ...(ask.question ? { questionId: ask.question.id } : {}),
  });
  return <View style={{ minHeight: 44, paddingHorizontal: 10, paddingVertical: 7, gap: 3, borderBottomWidth: 1,
    borderColor: colors.border, backgroundColor: colors.surface1 }}>
    {linkedTitle && <BoardText heading="item" text={headline} target={files} />}
    <Pressable accessibilityRole="button" accessibilityLabel={`${linkedTitle ? `${action} · ` : ""}${title}, ${where}, ${wait}`}
      accessibilityState={inline ? { expanded } : undefined}
      onPress={() => inline ? setExpanded(!expanded) : openGoal()}
      style={{ flexDirection: "row", alignItems: "center", minHeight: 44, justifyContent: "space-between", gap: 6, minWidth: 0 }}>
      <View style={{ flex: 1, minWidth: 0 }}>
        <RowText theme={theme} text={linkedTitle ? action : title} lines={0} selectable={Boolean(ask.question) && !linkedTitle} />
      </View>
      {!compact && <RowText theme={theme} text={wait} small muted warning={ask.aged} />}
      <Text accessible={false} style={{ color: colors.foregroundMuted }}>{inline && expanded ? "⌄" : "›"}</Text>
    </Pressable>
    <RowText theme={theme} text={where} lines={0} small muted />
    {ask.unlocks && <RowText theme={theme} text={ask.unlocks} lines={0} small muted />}
    {parts.map((part, index) => <BoardText key={index} prefix="• " text={part} target={files} />)}
    {ask.question && !expanded && <QuestionPreviewLinks preview={ask.question.preview}
      reviewUrl={linkedDesignReview(ask.question.id, ask.item.owner_wait)?.url} />}
    {compact && <RowText theme={theme} text={wait} small muted warning={ask.aged} />}
    {ask.question?.discussion_started_at && !expanded &&
      <RowText theme={theme} text="Discussing with orchestrator" lines={0} small warning />}
    {!ask.question && !expanded && ask.item.owner_wait &&
      discussionReceipt(ask.item, { waitSince: ask.item.owner_wait.since })?.status === "accepted" &&
      <RowText theme={theme} text="Started" lines={0} small muted />}
    {inline && expanded && (ask.question ? <QuestionCard item={ask.item} question={ask.question}
      target={scopedTarget(ask.repo, ask.item, scope.kind === "workspace" ? scope : undefined)} now={now} overview hideSummary />
      : <StandaloneWait ask={ask} scope={scope} now={now}
        target={scopedTarget(ask.repo, ask.item, scope.kind === "workspace" ? scope : undefined)} hideSummary />)}
    {inline && expanded && <Pressable accessibilityRole="link" onPress={openGoal}
      style={{ minHeight: 44, justifyContent: "center" }}>
      <RowText theme={theme} text="Open goal ›" small muted />
    </Pressable>}
  </View>;
}

function ProjectGoals({ group, theme, open, scope, now }: {
  group: ReturnType<typeof goalOverview>["groups"][number]; theme: Theme; open: OpenGoal; scope: BoardScope; now: number;
}) {
  const { repo, rows, parked } = group;
  const [showParked, setShowParked] = useState(false);
  return <View style={{ gap: 4 }}>
    <Text accessibilityRole="header" style={{ color: theme.colors.foregroundMuted, fontWeight: "700",
      fontSize: theme.fontSize?.sm ?? 12 }}>{repo.project} · {rows.length} {rows.length === 1 ? "goal" : "goals"}</Text>
    {rows.map((row) => <GoalRow key={row.goal.id} {...row} repo={repo} theme={theme} open={open} scope={scope} now={now} />)}
    {parked.length > 0 && <>
      <Pressable accessibilityRole="button" accessibilityState={{ expanded: showParked }}
        style={{ minHeight: 44, justifyContent: "center" }} onPress={() => setShowParked((shown) => !shown)}>
        <RowText theme={theme} text={`Parked (${parked.length}) · ${showParked ? "Hide" : "Show"}`} small muted />
      </Pressable>
      {showParked && parked.map((row) => <GoalRow key={row.goal.id} {...row}
        repo={repo} theme={theme} open={open} scope={scope} now={now} />)}
    </>}
  </View>;
}

type OverviewProps = {
  theme: Theme; layout: PluginSidebarViewProps["layout"]; open: OpenGoal;
  openDeliverables?: OpenGoal; openQueue: OpenGoal; projectOnly?: boolean; scope?: BoardScope; repositoryKey?: string;
  hostId?: string;
  walkthrough?: Pick<PluginScreenProps, "host" | "navigation">;
};

export function GoalsOverview(props: OverviewProps) {
  const hostId = props.walkthrough?.host.id ?? props.hostId;
  return hostId ? <HostGoalsOverview {...props} hostId={hostId} /> : <GoalsOverviewContent {...props} />;
}

function HostGoalsOverview(props: OverviewProps & { hostId: string }) {
  const source = useQueueSource(props.hostId);
  return <GoalsOverviewContent {...props} source={source} />;
}

function GoalsOverviewContent({ theme, layout, open, openDeliverables, openQueue, projectOnly,
  scope = { kind: "global" }, repositoryKey, hostId, walkthrough, source }: OverviewProps & { source?: ReturnType<typeof useQueueSource> }) {
  const projectScoped = scope.kind !== "global" || Boolean(repositoryKey);
  const scopedList = useGoalList({ scope, repositoryKey, ...(projectScoped && walkthrough ? { roster: true } : {}) },
    hostId, projectScoped || !source);
  const list = projectScoped ? scopedList : source?.goals ?? scopedList;
  const now = list.dataUpdatedAt;
  const model = goalOverview(list.data?.repositories ?? [], now);
  const [showDone, setShowDone] = useState(false);
  const [showReview, setShowReview] = useState(false);
  const [lastClosed, setLastClosed] = useState<{ repositoryKey: string; goal: BoardGoal }>();
  const workspaceId = scope.kind === "workspace" ? scope.workspaceId : undefined;
  const project = projectScoped ? list.data?.repositories[0] : undefined;
  const liveCards = source?.live.cards ?? [];
  const liveCount = projectScoped
    ? project ? liveCards.filter(({ key }) => source?.attention.projectForCard.get(key)?.key === project.repository_key).length : 0
    : liveCards.length;
  const total = projectScoped
    ? source?.attention.projects.find(({ key }) => key === project?.repository_key)?.waiting : source?.attention.waiting;
  const waitingCount = total ?? model.attention;
  const openQueueHere = () => openQueue(project ? { projectFilter: project.repository_key } : {});
  const openGoal: OpenGoal = (params) => open(workspaceId ? { ...params, workspaceId } : params);
  return <ScrollView style={{ flex: 1, backgroundColor: theme.colors.surface0 }}
    contentContainerStyle={{ padding: layout.compact ? 8 : 12, paddingBottom: 22, gap: 14 }}>
    <View style={{ flexDirection: "row", flexWrap: "wrap", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
      <Text accessibilityRole="header" style={{ color: theme.colors.foreground, fontSize: theme.fontSize?.base ?? 14,
        fontWeight: "700" }}>Work board</Text>
      {projectScoped && !projectOnly && <Pressable accessibilityRole="link" onPress={() => open({})}
        style={{ minHeight: 44, justifyContent: "center" }}>
        <RowText theme={theme} text="All projects" small muted />
      </Pressable>}
      {openDeliverables && (!projectScoped || project) && <Pressable accessibilityRole="link"
        onPress={() => openDeliverables(project
          ? { repositoryKey: project.repository_key, ...(workspaceId ? { workspaceId } : {}) } : {})}
        style={{ minHeight: 44, justifyContent: "center" }}>
        <RowText theme={theme} text="All deliverables" small muted />
      </Pressable>}
      <Pressable accessibilityRole="button" accessibilityLabel="Refresh work board"
        accessibilityState={{ disabled: list.isFetching }} disabled={list.isFetching} hitSlop={6}
        onPress={() => { void list.refetch(); }} style={{ minHeight: 44, justifyContent: "center" }}>
        <RowText theme={theme} text={list.isFetching ? "Refreshing…" : "Refresh"} small muted />
      </Pressable>
    </View>
    {project && walkthrough && <ProjectWalkthrough key={`${walkthrough.host.id}/${project.repository_key}/${project.projectId}`}
      {...walkthrough} repo={project} compact={layout.compact}
      refreshProject={async () => (await list.refetch({ throwOnError: true })).data} />}
    {boardReadError(list) && <RowText theme={theme} text={errorText(list.error)} warning lines={3} />}
    {list.data?.unavailableProjects?.map(({ repositoryKey: key, project: name }) => (
      <RowText key={key} theme={theme} text={`Could not read the work board for ${name}.`} warning lines={0} />
    ))}
    {list.isPending && <RowText theme={theme} text="Loading goals…" small muted />}
    {list.data && <>
      <View style={{ gap: 5 }}>
        <Text accessibilityRole="header" style={{ color: theme.colors.statusWarning, fontWeight: "700",
          fontSize: theme.fontSize?.sm ?? 12 }}>Waiting on you{waitingCount ? ` (${waitingCount})` : ""}</Text>
        {model.waiting.length > 0 && <View style={{ borderWidth: 1, borderColor: theme.colors.statusWarning, borderRadius: 7, overflow: "hidden" }}>
          {model.waiting.map((ask) => <WaitRow key={ask.key} ask={ask} theme={theme} now={now} open={openGoal}
          compact={layout.compact} scope={scope} inline={Boolean(walkthrough)} />)}
        </View>}
        {liveCount > 0 && <Pressable accessibilityRole="link" onPress={openQueueHere}
          style={{ minHeight: 44, justifyContent: "center" }}>
          <RowText theme={theme} text={`Paseo requests (${liveCount}) · Open Queue ›`} />
        </Pressable>}
        {model.outside > 0 && <Pressable accessibilityRole="link" onPress={openQueueHere}
          style={{ minHeight: 44, justifyContent: "center" }}>
          <RowText theme={theme} text={`Outside check-ins (${model.outside}) · Open Queue ›`} />
        </Pressable>}
      </View>
      {lastClosed && <View style={{ gap: 5 }}>
        <RowText theme={theme} text={`Closed ${boardLinkLabels(lastClosed.goal.title)}`} small />
        <GoalReviewAction scope={scope} repositoryKey={lastClosed.repositoryKey} goal={lastClosed.goal}
          hostId={hostId} undo onReviewed={() => setLastClosed(undefined)} />
      </View>}
      {model.review.length > 0 && <View style={{ gap: 5 }}>
        <Pressable accessibilityRole="button" accessibilityState={{ expanded: showReview }}
          style={{ minHeight: 44, justifyContent: "center" }} onPress={() => setShowReview(!showReview)}>
          <RowText theme={theme} text={`Review completed work · ${model.review.length} ${model.review.length === 1 ? "goal" : "goals"}`} />
        </Pressable>
        {showReview && model.review.map(({ repo, goal }) =>
          <GoalRow key={`${repo.repository_key}/${goal.id}`} repo={repo} goal={goal} asks={[]}
            theme={theme} open={openGoal} scope={scope} hostId={hostId} now={now}
            onReviewed={(updated) => setLastClosed(updated.closure ? { repositoryKey: repo.repository_key, goal: updated } : undefined)} />)}
      </View>}
      <Later theme={theme} rows={model.later.map(({ repo, goal, item, ...row }) => ({
        ...row, title: `${repo.project} · ${boardLinkLabels(item.title)}`, target: itemFileTarget(item, scope),
        open: () => openGoal({ repositoryKey: repo.repository_key, goalId: goal.id, deliverable: item.deliverable }),
      }))} />
      {!model.groups.length && !model.review.length && !list.data.unavailableProjects?.length
        && <RowText theme={theme} text="No open goals." small muted />}
      {model.groups.map((group) => <ProjectGoals key={group.repo.repository_key}
        group={group} theme={theme} open={openGoal} scope={scope} now={now} />)}
      {model.recent.length > 0 && <View style={{ gap: 4 }}>
        <Pressable accessibilityRole="button" accessibilityState={{ expanded: showDone }}
          style={{ minHeight: 44, justifyContent: "center" }} onPress={() => setShowDone(!showDone)}>
          <RowText theme={theme} text={`${model.recent.length} done this week · ${showDone ? "Hide" : "Show ›"}`} small muted />
        </Pressable>
        {showDone && model.recent.map(({ repo, goal }) => <GoalRow key={`${repo.repository_key}/${goal.id}`}
          repo={repo} goal={goal} asks={[]} theme={theme} open={openGoal} scope={scope} hostId={hostId} now={now} />)}
      </View>}
      {project?.projectId && walkthrough && <ProjectAgents key={project.projectId}
        {...walkthrough} repo={project} theme={theme} now={now} />}
    </>}
  </ScrollView>;
}
