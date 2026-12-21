import { useRpc, type PluginScreenParams, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useMutationState } from "@tanstack/react-query";
import { useState } from "react";
import { Pressable, View } from "react-native";
import { boardGoalLeadRpc, repositoryKey, slug, type BoardGoal, type BoardScope, type GoalRepository } from "../shared/board";
import { boardLinkLabels, repeatsBoardText } from "../shared/board-links";
import { BoardLinks, itemFileTarget } from "./board-links";
import { BoardActions, QuestionCard } from "./actions";
import { boardReadError, errorText, goalKey, useGoalList } from "./data";
import { About, Disclosure, ProgressLine } from "./board-summary";
import { AgentName } from "./agent-name";
import { deliverableNextCopy, deliverableProgress } from "./deliverable-data";
import { answerUnlocks, findGoal, goalAsks, goalMilestoneSummary, goalOutsideDue, goalProgress, goalStatusLabel, readyToClose, successorDeliverable } from "./goal-data";
import { goalWork } from "./goal-dependencies";
import { GoalReviewAction } from "./goal-review";
import { reviewWorkspaceFromParams } from "./design-review";
import { GoalsOverview } from "./goals-sidebar";
import { useBoardQuery } from "./query";
import { StandaloneWait } from "./owner-wait-action";
import { boardRefreshMs, queueScreenId } from "./scope";
import { BoardReadWarnings } from "./board-read-warnings";
import { age, BoardAppearance, Button, Card, Chip, Copy, Page, styles, useAppearance, useColors } from "./ui";
import { overviewAnswerMutationKey, questionKey } from "./view-data";
import { DeliverableView, scopedTarget } from "./views";

type Props = Pick<PluginScreenProps, "theme" | "host" | "layout" | "navigation" | "params" | "openScreen"> & {
  open: (params: PluginScreenParams) => void;
  projectOnly?: boolean;
  openDeliverables?: (params: PluginScreenParams) => void;
};

const globalScope = { kind: "global" } as const;

function goalScope(params: PluginScreenParams) {
  const workspaceId = params.workspaceId && params.workspaceId.length <= 256 ? params.workspaceId : undefined;
  return workspaceId ? { kind: "workspace", workspaceId } as const : globalScope;
}

export function GoalScreen(props: Props) {
  return <BoardAppearance.Provider value={{ theme: props.theme, layout: props.layout, openScreen: props.openScreen }}>
    <BoardActions.Provider value={{ host: props.host, navigation: props.navigation,
      reviewWorkspace: reviewWorkspaceFromParams(props.params, props.host.id) }}>
      {props.params.goalId ? <Page><GoalContent key={props.host.id} {...props} /></Page>
        : <GoalsOverview {...props} scope={goalScope(props.params)}
          repositoryKey={repositoryKey.safeParse(props.params.repositoryKey).data}
          openQueue={(params) => props.openScreen({ screenId: queueScreenId, params })}
          walkthrough={{ host: props.host, navigation: props.navigation }} />}
    </BoardActions.Provider>
  </BoardAppearance.Provider>;
}

function GoalContent({ params, host, navigation, open }: Props) {
  const key = repositoryKey.safeParse(params.repositoryKey).data;
  const goalId = slug.safeParse(params.goalId).data;
  const deliverable = slug.safeParse(params.deliverable).data;
  const scope = goalScope(params);
  const list = useGoalList({ scope, repositoryKey: key }, host.id);
  const repo = list.data?.repositories.find((row) => row.repository_key === key);
  const goal = repo && findGoal(repo.goals, goalId);
  const item = goal?.deliverables.find((row) => row.repository_key === key && row.deliverable === deliverable);
  const { deliverable: _deliverable, ...parent } = params;
  const successor = successorDeliverable(item, repo?.goals);
  const now = list.dataUpdatedAt;
  return <View style={styles.section}>
    <View style={styles.split}>
      <Button label={deliverable ? "‹ Goal" : "‹ Work board"}
        press={() => open(deliverable ? parent : scope.kind === "workspace" ? { workspaceId: scope.workspaceId } : {})} />
      {repo && goal && !deliverable && <LeadChat repo={repo} goal={goal} scope={scope} host={host} navigation={navigation} />}
    </View>
    {boardReadError(list) && <Copy tone="warning">{errorText(list.error)}</Copy>}
    {list.isPending && <Copy tone="muted">Loading goals…</Copy>}
    <BoardReadWarnings projects={list.data?.unavailableProjects} />
    {list.data && !repo && !list.data.unavailableProjects?.length && <Copy tone="muted">This repository is no longer on the work board.</Copy>}
    {repo && params.goalId && !goal && <Copy tone="muted">This goal is no longer on the board.</Copy>}
    {repo && goal && (deliverable
      ? item ? <DeliverableView key={item.deliverable} repo={repo} item={item}
        scope={scope.kind === "workspace" || repo.projectId ? scope : undefined} now={now} goal={goal}
        successor={successor && { title: successor.item.title,
          open: () => open({ ...parent, goalId: successor.goalId, deliverable: successor.item.deliverable, stepId: "" }) }}
        openGoal={(stepId) => open({ ...parent, stepId: stepId ?? "" })} />
        : <Copy tone="muted">This deliverable is no longer attached to the goal.</Copy>
      : <GoalDetail key={`${key}/${goal.id}/${params.stepId ?? ""}`} repo={repo} goal={goal} scope={scope}
        hostId={host.id} now={now} params={params} openItem={(slug) => open({ ...parent, deliverable: slug })} />)}
  </View>;
}

function LeadChat({ repo, goal, scope, host, navigation }: Pick<PluginScreenProps, "host" | "navigation"> & {
  repo: GoalRepository; goal: BoardGoal; scope: BoardScope;
}) {
  const lookup = useRpc(boardGoalLeadRpc);
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState<string>();
  const input = { scope, repositoryKey: repo.repository_key, goalId: goal.id };
  const lead = useBoardQuery(host.id, {
    queryKey: [...goalKey, "lead", input],
    queryFn: () => lookup(input),
    enabled: Boolean(navigation && repo.projectId && goal.deliverables.some(({ owner }) => owner)),
    refetchInterval: boardRefreshMs,
  });
  async function open() {
    setOpening(true);
    setError(undefined);
    try {
      const verified = await lead.refetch();
      if (verified.isSuccess && verified.data.lead) {
        navigation?.openAgent({ agentId: verified.data.lead.agentId, serverId: host.id });
      } else {
        setError("A unique Lead chat is no longer available for this goal.");
      }
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setOpening(false);
    }
  }
  return <>
    {lead.isSuccess && lead.data.lead && navigation && <Button label={opening ? "Opening Lead chat…" : "Open Lead chat"}
      disabled={opening} press={() => { void open(); }} />}
    {error && <Copy tone="warning">{error}</Copy>}
  </>;
}

function GoalDeliverableRow({ item, now, press, projectOwner }: {
  item: BoardGoal["deliverables"][number]; now: number; press: () => void; projectOwner: string;
}) {
  const colors = useColors();
  const { label, latest } = deliverableProgress(item);
  const title = boardLinkLabels(item.title);
  const next = deliverableNextCopy(item)?.headline;
  return <Pressable accessibilityRole="button" accessibilityLabel={[title, label, next && boardLinkLabels(next)].filter(Boolean).join(", ")} onPress={press}
    style={({ pressed }) => ({ minHeight: 44, padding: 10, gap: 3, borderBottomWidth: 1,
      borderColor: colors.border, backgroundColor: pressed ? colors.surface2 : colors.surface1 })}>
    <View style={styles.split}>
      <Copy heading="item">{title}</Copy>
      <Chip tone={label === "Needs you" ? "warning" : label === "Blocked" ? "danger" : label === "Done" ? "success" : "muted"}>{label}</Chip>
    </View>
    {next && <Copy>{boardLinkLabels(next)}</Copy>}
    <View style={styles.row}>
      <AgentName id={item.claim?.by ?? item.owner} role={item.claim ? null : item.role} projectOwner={projectOwner}
        fallback={item.claim ? "Claimed by an agent" : item.owner ? "Deliverable owner" : "Unassigned"} />
      {latest && <Copy tone="muted">Activity {age(latest, now)}</Copy>}
    </View>
  </Pressable>;
}

function GoalDetail({ repo, goal, scope, now, hostId, params, openItem }: {
  repo: GoalRepository; goal: BoardGoal; scope: BoardScope; now: number; hostId: string;
  params: PluginScreenParams; openItem: (slug: string) => void;
}) {
  const asks = goalAsks(repo, goal, now);
  const focusItem = goal.deliverables.find((item) => item.repository_key === repo.repository_key
    && item.deliverable === params.askDeliverable);
  const focusedAsk = asks.find((ask) => ask.item === focusItem && ask.question?.id === (params.questionId || undefined));
  const pendingAsks = focusedAsk ? [focusedAsk, ...asks.filter((ask) => ask !== focusedAsk)] : asks;
  const recent = new Set(useMutationState({
    filters: { mutationKey: overviewAnswerMutationKey(hostId), status: "success" },
    select: (mutation) => mutation.options.mutationKey?.at(-1),
  }));
  const goalFiles = { scope, repositoryKey: repo.repository_key, goalId: goal.id };
  const actionScope = scope.kind === "workspace" ? scope : undefined;
  const resolved = goal.deliverables.flatMap((item) => item.repository_key === repo.repository_key
    ? item.questions.filter((q) => q.answer && (recent.has(questionKey(item, q.id))
      || (item === focusItem && q.id === params.questionId))).map((question) => ({ item, question })) : []);
  const colors = useColors();
  const { layout } = useAppearance();
  const [width, setWidth] = useState(0);
  const items = goal.deliverables.filter((item) => item.repository_key === repo.repository_key);
  const progress = goalProgress({ ...goal, deliverables: items }, asks);
  const wide = !layout.compact && width >= 740;
  const work = goalWork(goal, repo.goals, now);
  const attention = asks.length + goalOutsideDue(goal, repo.repository_key, now) + Number(readyToClose(goal));
  const status = goalStatusLabel(goal, true, work);
  const milestone = goalMilestoneSummary(work);
  const focusStep = params.stepId;
  const columns = wide ? { flexDirection: "row" as const, gap: 18, alignItems: "flex-start" as const } : styles.section;
  const column = wide ? { ...styles.stack, flex: 1 } : styles.stack;
  return <>
    <View style={styles.stack}>
      <View style={styles.row}>
        <Chip>{repo.project}</Chip>
        {(goal.status !== "waiting_on_owner" || !asks.length || goal.waiting_reasons?.length || goal.needs_owner_count) &&
          <Chip tone={readyToClose(goal) || goal.status === "done" ? "success" : "muted"}>{status}</Chip>}
        {Boolean(goal.answered_wait_count) && goal.status !== "idle" &&
          <Chip>{goal.answered_wait_count} answered, agent to act</Chip>}
      </View>
      <Copy heading="page"><BoardLinks text={goal.title} target={goalFiles} /></Copy>
      {!goal.parked && goal.status !== "done" && milestone && <Copy>{milestone}</Copy>}
      <About points={goal.about} title={goal.title} target={goalFiles} />
      {goal.parked && goal.status !== "done" && <Copy tone="muted"><BoardLinks text={goal.parked.reason} target={goalFiles} /></Copy>}
      <View style={{ ...styles.row, backgroundColor: colors.surface1, borderWidth: 1, borderColor: colors.border,
        borderRadius: 8, padding: 10, alignItems: "flex-start" }}>
        {progress.total > 0 && <View style={{ ...styles.stack, flex: 1 }}>
          <Copy heading="item">{progress.done} of {progress.total}</Copy>
          <Copy tone="muted">steps done</Copy>
          <ProgressLine done={progress.done} total={progress.total} label="Steps done" />
        </View>}
        <View style={{ ...styles.stack, flex: 1 }}>
          <Copy heading="item">{progress.total ? progress.underway : items.filter((item) => {
            const state = deliverableProgress(item);
            return !state.attention && state.stage && state.stage !== "Done";
          }).length}</Copy>
          <Copy tone="muted">{progress.total ? "steps underway" : "deliverables underway"}</Copy>
        </View>
        {attention > 0 && <View style={{ ...styles.stack, flex: 1 }}>
          <Copy heading="item" tone="warning">{attention}</Copy>
          <Copy tone="warning">needs you</Copy>
        </View>}
      </View>
      {readyToClose(goal) && <Copy tone="success">{goal.done_at
        ? `Work completed ${new Date(goal.done_at).toLocaleDateString()}`
        : "This goal has no recorded steps or deliverables."}</Copy>}
      {(readyToClose(goal) || goal.closure) &&
        <GoalReviewAction key={goal.id} scope={scope} repositoryKey={repo.repository_key} goal={goal} hostId={hostId} />}
    </View>
    {pendingAsks.length > 0 && <Copy heading="section">Waiting on you</Copy>}
    {pendingAsks.map((ask) => {
      const unlocks = answerUnlocks(work, ask.item.deliverable);
      return <Card key={ask.key} highlighted={ask === focusedAsk}>
        {ask.question ? <QuestionCard item={ask.item} question={ask.question}
          target={scopedTarget(repo, ask.item, actionScope)} now={now} overview />
          : <StandaloneWait ask={ask} scope={scope} now={now} target={scopedTarget(repo, ask.item, actionScope)} />}
        {unlocks && <Copy tone="muted">{unlocks}</Copy>}
        <Button label={`Open ${boardLinkLabels(ask.item.title)} ›`} press={() => openItem(ask.item.deliverable)} />
      </Card>;
    })}
    {resolved.map(({ item, question }) => <QuestionCard key={questionKey(item, question.id)}
      item={item} question={question} target={scopedTarget(repo, item, actionScope)} now={now} overview />)}
    {focusItem && !focusedAsk && !resolved.some(({ item, question }) => item === focusItem && question.id === params.questionId) &&
      <Button label={`Open ${boardLinkLabels(focusItem.title)} ›`} press={() => openItem(focusItem.deliverable)} />}
    <View style={columns} onLayout={({ nativeEvent }) => setWidth(nativeEvent.layout.width)}>
      <View style={column}>
        <Copy heading="section">Steps</Copy>
        {!progress.total && <Copy tone="muted">No steps recorded.</Copy>}
        {progress.groups.map(({ state, steps }) => {
          const label = `${state} · ${steps.length}`;
          const rows = steps.map(({ step, item }) => {
            const title = item ? boardLinkLabels(item.title) : "";
            const showStep = !item || !repeatsBoardText(title, step.text);
            const sharedLabel = Boolean(item) && showStep && title.trim() === boardLinkLabels(step.text).trim();
            return <View key={step.id} style={{ ...styles.stack, padding: 8,
              borderBottomWidth: 1, borderColor: colors.border, backgroundColor: step.id === focusStep ? colors.surface2 : undefined }}>
              <View style={{ flexDirection: "row", alignItems: "flex-start", gap: 8 }}>
                {(state === "Done" || state === "Not started") &&
                  <View accessibilityElementsHidden importantForAccessibility="no-hide-descendants">
                    <Copy tone={state === "Done" ? "success" : "muted"}>{state === "Done" ? "✓" : "○"}</Copy>
                  </View>}
                <View style={{ ...styles.stack, flex: 1 }}>
                  {showStep && <Copy><BoardLinks text={step.text} target={goalFiles} documentLabels={sharedLabel} /></Copy>}
                  {step.phase && <Copy tone="muted">{step.phase}</Copy>}
                  {item && <View style={styles.row}><Button quiet label={sharedLabel ? "Open deliverable ›" : title}
                    accessibilityLabel={`Open deliverable ${title}`} press={() => openItem(item.deliverable)} /></View>}
                </View>
              </View>
            </View>;
          });
          return state === "Done" || state === "Not started"
            ? <Disclosure key={state} label={label} initiallyExpanded={steps.some(({ step }) => step.id === focusStep)}>{rows}</Disclosure>
            : <View key={state} style={styles.stack}>
              <Copy heading="item" tone={state === "Needs you" || state === "Needs an owner" ? "warning" : state === "Blocked" ? "danger" : "normal"}>{label}</Copy>
              {rows}
            </View>;
        })}
      </View>
      <View style={column}>
        <Copy heading="section">Deliverables · {items.length}</Copy>
        {!items.length && <Copy tone="muted">No deliverables attached.</Copy>}
        {items.length > 0 && <View style={{ borderWidth: 1, borderColor: colors.border, borderRadius: 8, overflow: "hidden" }}>
          {[...items].sort((a, b) => Number(asks.some(({ item }) => item === b)) - Number(asks.some(({ item }) => item === a))
            || Number(a.status === "done") - Number(b.status === "done"))
            .map((item) => <GoalDeliverableRow key={item.deliverable} item={item} now={now} projectOwner={repo.project_owner}
              press={() => openItem(item.deliverable)} />)}
        </View>}
      </View>
    </View>
  </>;
}
