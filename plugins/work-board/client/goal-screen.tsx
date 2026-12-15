import { useRpc, type PluginScreenParams, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useMutationState } from "@tanstack/react-query";
import { useState } from "react";
import { View } from "react-native";
import { boardGoalLeadRpc, repositoryKey, slug, type BoardGoal, type BoardScope, type GoalRepository } from "../shared/board";
import { boardLinkLabels } from "../shared/board-links";
import { BoardLinks, itemFileTarget } from "./board-links";
import { BoardActions, QuestionCard } from "./actions";
import { errorText, goalKey, useGoalList } from "./data";
import { findGoal, goalAsks, goalProgress, goalStatusLabel } from "./goal-data";
import { GoalsOverview, sinceLabel } from "./goals-sidebar";
import { useBoardQuery } from "./query";
import { boardRefreshMs } from "./scope";
import { age, BoardAppearance, Button, Card, Chip, Copy, Page, styles, useColors } from "./ui";
import { overviewAnswerMutationKey, questionKey } from "./view-data";
import { DeliverableView, scopedTarget, statusLabel } from "./views";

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
    {props.params.goalId ? <BoardActions.Provider value={{ host: props.host, navigation: props.navigation }}>
      <Page><GoalContent key={props.host.id} {...props} /></Page>
    </BoardActions.Provider> : <GoalsOverview {...props} scope={goalScope(props.params)}
      repositoryKey={repositoryKey.safeParse(props.params.repositoryKey).data}
      walkthrough={{ host: props.host, navigation: props.navigation }} />}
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
  const now = list.dataUpdatedAt;
  return <View style={styles.section}>
    <View style={styles.split}>
      <Button label={deliverable ? "‹ Goal" : "‹ Work board"}
        press={() => open(deliverable ? parent : scope.kind === "workspace" ? { workspaceId: scope.workspaceId } : {})} />
      {repo && goal && !deliverable && <LeadChat repo={repo} goal={goal} scope={scope} host={host} navigation={navigation} />}
    </View>
    {list.isError && <Copy tone="warning">{errorText(list.error)}</Copy>}
    {list.isPending && <Copy tone="muted">Loading goals…</Copy>}
    {list.data && !repo && <Copy tone="muted">This repository is no longer on the work board.</Copy>}
    {repo && params.goalId && !goal && <Copy tone="muted">This goal is no longer on the board.</Copy>}
    {repo && goal && (deliverable
      ? item ? <DeliverableView key={item.deliverable} repo={repo} item={item}
        scope={scope.kind === "workspace" || repo.projectId ? scope : undefined} now={now} />
        : <Copy tone="muted">This deliverable is no longer attached to the goal.</Copy>
      : <GoalDetail key={`${key}/${goal.id}`} repo={repo} goal={goal} scope={scope}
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

function PhaseProgress({ steps }: { steps: BoardGoal["steps"] }) {
  const colors = useColors();
  const { phases } = goalProgress(steps);
  if (!phases.length) return null;
  return <View accessibilityLabel="Phase progress" style={styles.row}>
    {phases.map(({ label, state }) => <View key={label} style={{ gap: 3, minWidth: 65, flexBasis: "28%", flexGrow: 1 }}>
      <View style={{ height: 4, borderRadius: 2, backgroundColor: state === "current" ? colors.accent
        : state === "done" ? colors.statusSuccess : colors.surface2 }} />
      <Copy tone={state === "done" ? "success" : state === "pending" ? "muted" : "normal"}>
        {label}{state === "done" ? " ✓" : state === "current" ? " · Current" : ""}
      </Copy>
    </View>)}
  </View>;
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
  const progress = goalProgress(goal.steps);
  const status = goal.status === "waiting_on_owner" && asks.length ? "Waiting on you" : goalStatusLabel(goal);
  return <>
    <View style={styles.stack}>
      <View style={styles.row}>
        <Chip>{repo.project}</Chip>
        {progress.chip && <Chip>{progress.chip}</Chip>}
        <Chip tone={status === "Waiting on you" ? "warning" : goal.status === "done" ? "success" : "muted"}>{status}</Chip>
        {asks.length > 0 && status !== "Waiting on you" && <Chip tone="warning">Waiting on you</Chip>}
      </View>
      <Copy heading="page"><BoardLinks text={goal.title} target={goalFiles} /></Copy>
      <Copy tone="muted">Created {age(goal.created_at, now)} · Updated {age(goal.updated_at, now)}</Copy>
      {goal.parked && goal.status !== "done" && <Copy tone="muted"><BoardLinks text={goal.parked.reason} target={goalFiles} /></Copy>}
      <PhaseProgress steps={goal.steps} />
    </View>
    {pendingAsks.map((ask) => <Card key={ask.key} highlighted={ask === focusedAsk}>
      <View style={styles.split}>
        <Copy tone="warning">Waiting on you</Copy>
        <Copy tone={ask.aged ? "warning" : "muted"}>{sinceLabel(ask.since, now)}</Copy>
      </View>
      {ask.question ? <QuestionCard item={ask.item} question={ask.question}
        target={scopedTarget(repo, ask.item, actionScope)} now={now} overview /> : <Copy><BoardLinks text={ask.text} target={itemFileTarget(ask.item, scope)} /></Copy>}
      <Button label={`Open ${boardLinkLabels(ask.item.title)} ›`} press={() => openItem(ask.item.deliverable)} />
    </Card>)}
    {resolved.map(({ item, question }) => <QuestionCard key={questionKey(item, question.id)}
      item={item} question={question} target={scopedTarget(repo, item, actionScope)} now={now} overview />)}
    {focusItem && !focusedAsk && !resolved.some(({ item, question }) => item === focusItem && question.id === params.questionId) &&
      <Button label={`Open ${boardLinkLabels(focusItem.title)} ›`} press={() => openItem(focusItem.deliverable)} />}
    <View style={styles.stack}>
      <Copy heading="section">Remaining steps · {goal.remaining_steps.length} of {goal.steps.length}</Copy>
      {goal.remaining_steps.length === 0 && <Copy tone="muted">No remaining steps recorded.</Copy>}
      {goal.remaining_steps.length > 0 && <Card>
        {goal.remaining_steps.map((step) => <View key={step.id} style={styles.stack}>
          <Copy><BoardLinks text={step.text} target={step.deliverable
            ? { scope, repositoryKey: repo.repository_key, deliverable: step.deliverable } : goalFiles} /></Copy>
          {step.phase && <Copy tone="muted">{step.phase}</Copy>}
        </View>)}
      </Card>}
    </View>
    <View style={styles.stack}>
      <Copy heading="section">Deliverables · {goal.deliverables.length}</Copy>
      {goal.deliverables.length === 0 && <Copy tone="muted">No deliverables attached.</Copy>}
      {goal.deliverables.filter((item) => item.repository_key === repo.repository_key).map((item) => <Card key={item.deliverable}>
        <Copy heading="item"><BoardLinks text={item.title} target={itemFileTarget(item, scope)} /></Copy>
        <Button label="Open deliverable ›" press={() => openItem(item.deliverable)} />
        <View style={styles.row}>
          <Chip>{statusLabel(item)}</Chip>
          {item.derived.open_question_count > 0 && <Copy tone="muted">
            {item.derived.open_question_count} {item.derived.open_question_count === 1 ? "open question" : "open questions"}
          </Copy>}
          {item.pr && <Copy tone="muted">PR #{item.pr.number}{item.pr.ci ? ` · CI ${item.pr.ci}` : ""}</Copy>}
        </View>
      </Card>)}
    </View>
  </>;
}
