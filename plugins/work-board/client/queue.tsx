import type { RpcInput } from "@getpaseo/plugin";
import { useActionHandler, useActionScope, useAgent, useRpc, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useMemo, useRef, useState } from "react";
import { View } from "react-native";
import { boardNotBefore, boardQueueActionRpc } from "../shared/board";
import { ChatButton, confirmation, useDelivery, usePreview } from "./actions";
import { Surface } from "./board";
import { boardKey, errorText, refreshBoardLists, updateBoardItem, useBoardList } from "./data";
import { Later } from "./later";
import { choiceActions, projectQueue, queueActionScope, queueToday, queueTurn, type QueueAnswer, type QueueCard } from "./queue-data";
import { QueueChoices, QueueLayout } from "./queue-layout";
import { goalScreenId, screenId } from "./scope";
import { age, Button, Card, Copy, Input, styles } from "./ui";
import { scopedTarget } from "./views";

const globalScope = { kind: "global" } as const;

export function QueueScreen(props: PluginScreenProps) {
  return <Surface {...props}><QueueContent key={props.host.id} {...props} /></Surface>;
}

function QueueContent({ host, layout, theme, openScreen }: PluginScreenProps) {
  const board = useBoardList(host.id, globalScope);
  const cache = useQueryClient();
  const projection = useMemo(() => projectQueue(board.data?.repositories ?? []), [board.data]);
  const [skipped, setSkipped] = useState<ReadonlySet<string>>(() => new Set());
  const [lastAnswerKey, setLastAnswerKey] = useState<string>();
  const [showHistory, setShowHistory] = useState(false);
  const [historyLimit, setHistoryLimit] = useState(10);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string>();
  const busy = useRef(false);
  const { card, skippedCount } = queueTurn(projection.cards, skipped);
  const lastAnswer = projection.answers.find(({ key }) => key === lastAnswerKey);
  const today = board.data?.ownerTimezone
    ? queueToday(board.data.repositories, Date.now(), board.data.ownerTimezone) : null;

  async function act(run: () => Promise<unknown>) {
    if (busy.current) return;
    busy.current = true;
    setPending(true);
    setError(undefined);
    try {
      await run();
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      busy.current = false;
      setPending(false);
    }
  }

  return <QueueLayout compact={layout.compact}>
    <View style={styles.split}>
      <Copy heading="page">Queue</Copy>
      <View style={styles.row}>
        <Button label="Projects" press={() => openScreen({ screenId })} />
        <Button label="Goals" press={() => openScreen({ screenId: goalScreenId })} />
        <Button label={board.isFetching ? "Refreshing…" : "Refresh"}
          disabled={board.isFetching || pending} press={() => {
            setError(undefined);
            void board.refetch();
            void cache.invalidateQueries({ queryKey: [...boardKey(host.id), "preview"] });
          }} />
      </View>
    </View>
    {board.isError && <Copy tone="warning">{errorText(board.error)}</Copy>}
    {error && <View accessibilityLiveRegion="polite"><Copy tone="warning">{error}</Copy></View>}
    {pending && <View accessibilityLiveRegion="polite"><Copy tone="muted">Saving…</Copy></View>}
    {lastAnswer && <View accessibilityLiveRegion="polite"><AnswerStatus row={lastAnswer} /></View>}
    {card ? <CurrentCard key={card.key} card={card} hostId={host.id} desktop={layout.platform === "web"}
      busy={pending} act={act} skip={() => {
        if (busy.current) return;
        setError(undefined);
        setSkipped((current) => new Set([...current, card.key]));
      }} answering={() => setLastAnswerKey(card.key)} />
      : board.data ? <Card><Copy heading="section">
        {skippedCount ? "You’ve reached the end of Queue" : "Nothing needs you"}
      </Copy></Card> : board.isFetching ? <Copy tone="muted">Loading Queue…</Copy> : null}
    {skippedCount > 0 && <View style={styles.row}>
      <Button label={`Revisit skipped (${skippedCount})`} disabled={pending}
        press={() => { setError(undefined); setSkipped(new Set()); }} />
    </View>}
    <Later rows={projection.later} theme={theme} />
    {projection.answers.length > 0 && <View style={styles.stack}>
      <View style={styles.row}>
        <Button label={showHistory ? "Hide answer history" : "Answer history"} selected={showHistory}
          press={() => setShowHistory(!showHistory)} />
      </View>
      {showHistory && projection.answers.slice(0, historyLimit).map((row) => <Card key={row.key} muted>
        <Copy tone="muted">{row.repo.project} · {row.item.title}</Copy>
        <Copy>{row.question.text}</Copy>
        <Copy tone="muted">{row.question.answer.text}</Copy>
        <AnswerStatus row={row} />
      </Card>)}
      {showHistory && projection.answers.length > historyLimit && <View style={styles.row}>
        <Button label="Show more" press={() => setHistoryLimit(historyLimit + 10)} />
      </View>}
    </View>}
    {today ? <Copy tone="muted">{today.answered} answered today · {today.shipped} shipped today</Copy>
      : board.data && <Copy tone="warning">Check the board owner time zone to see today’s totals.</Copy>}
  </QueueLayout>;
}

function AnswerStatus({ row }: { row: QueueAnswer }) {
  return <View style={styles.row}>
    <Copy tone={row.tone}>{row.delivery}</Copy>
    {row.shipped && <Copy tone="success">Shipped</Copy>}
  </View>;
}

function AskingAgent({ agentId, fallbackRole, title }: { agentId: string; fallbackRole?: string | null; title?: string }) {
  const name = useAgent(agentId, (agent) => agent.title);
  const role = useAgent(agentId, (agent) => agent.labels.role);
  return <Copy tone="muted" lines={1}>{title || name || agentId}{(role || fallbackRole) && ` · ${role || fallbackRole}`}</Copy>;
}

function CurrentCard({ card, hostId, desktop, busy, act, skip, answering }: {
  card: QueueCard;
  hostId: string;
  desktop: boolean;
  busy: boolean;
  act: (run: () => Promise<unknown>) => Promise<void>;
  skip: () => void;
  answering: () => void;
}) {
  const { item } = card;
  const question = card.kind === "question" ? card.question : null;
  const target = scopedTarget(card.repo, item);
  const actionTarget = target && { ...target, revision: item.updated_at };
  const [draft, setDraft] = useState("");
  const [scheduling, setScheduling] = useState(false);
  const [date, setDate] = useState("");
  const [inputFocused, setInputFocused] = useState(false);
  const preview = usePreview(actionTarget && question
    ? { ...actionTarget, kind: "answer", questionId: question.id } : null);
  const delivery = useDelivery(preview);
  const recipients = confirmation(preview);
  const primary = preview.data?.recipients.find(({ kind }) => kind === "primary");
  const callQueueAction = useRpc(boardQueueActionRpc);
  const cache = useQueryClient();
  const action = useMutation({
    mutationFn: async (input: RpcInput<typeof boardQueueActionRpc>) => {
      await cache.cancelQueries({ queryKey: [...boardKey(hostId), "list"] });
      return callQueueAction(input);
    },
    retry: false,
    networkMode: "always",
    onSuccess: ({ item: updated }) => { updateBoardItem(cache, hostId, updated); },
    onSettled: () => { refreshBoardLists(cache, hostId); },
  });
  const accept = !!(actionTarget && question && recipients) && !busy && !scheduling;
  const scope = useActionScope(queueActionScope, { active: desktop && accept && !inputFocused });
  const agentId = question?.asked_by ?? item.owner;
  const doneBlocked = card.kind === "wait" && item.questions.some(({ answer, state, derived }) =>
    !answer && (state === "with_owner" || derived?.scheduled));
  const since = card.kind === "question" ? `Asked ${age(card.question.asked_at)}` : `Waiting ${age(card.wait.since)}`;
  const context = item.next || (item.goal !== item.title && item.goal) || since;
  const notBefore = date.trim();
  const validDate = boardNotBefore.safeParse(notBefore).success;

  function answer(text: string) {
    if (!accept || !actionTarget || !recipients || !question || !text.trim()) return;
    void act(() => {
      answering();
      return delivery.mutateAsync({ ...actionTarget, kind: "answer", questionId: question.id,
        text, confirmedRecipients: recipients });
    });
  }

  function saveLater() {
    if (!actionTarget || !validDate || busy) return;
    const input = card.kind === "question"
      ? { ...actionTarget, kind: "defer-question" as const, questionId: card.question.id, notBefore }
      : { ...actionTarget, kind: "defer-wait" as const, waitSince: card.wait.since, notBefore };
    void act(() => action.mutateAsync(input));
  }

  function markDone() {
    if (!actionTarget || card.kind !== "wait" || busy) return;
    void act(() => action.mutateAsync({ ...actionTarget, kind: "done", waitSince: card.wait.since }));
  }

  return <Card>
    <Copy tone="muted">{card.repo.project}</Copy>
    <Copy heading="section">{item.title}</Copy>
    {agentId ? <AskingAgent agentId={agentId} title={primary?.title}
      fallbackRole={agentId === item.owner ? item.role : null} /> : item.role && <Copy tone="muted">{item.role}</Copy>}
    <Copy heading="item">{card.kind === "question" ? card.question.text : card.wait.reason}</Copy>
    <Copy tone="muted" lines={1}>{context}</Copy>
    {!target && <Copy tone="warning">Open this project in its Paseo workspace to act on this card.</Copy>}
    {doneBlocked && <Copy tone="muted">This deliverable has unanswered owner or scheduled questions. Skip this wait to keep working through Queue.</Copy>}
    {question && !scheduling && <>
      {question.choices.slice(0, choiceActions.length).map((choice, index) => <ChoiceBinding key={index}
        id={choiceActions[index]} scope={scope} enabled={desktop && accept && !inputFocused} answer={() => answer(choice)} />)}
      {target && preview.isError ? <Copy tone="warning">{errorText(preview.error)}</Copy>
        : target && !recipients && <Copy tone="muted">Checking recipient…</Copy>}
      <QueueChoices choices={question.choices} disabled={!accept} answer={answer} />
      {question.free_text_allowed && <View style={styles.stack}>
        <Input label="Your answer" value={draft} change={setDraft} focus={setInputFocused} disabled={!accept} />
        <View style={styles.row}>
          <Button label="Send answer" primary disabled={!accept || !draft.trim()} press={() => answer(draft)} />
        </View>
      </View>}
    </>}
    {scheduling ? <View style={styles.stack}>
      <Copy tone="muted">Use the project’s owner time zone. A date alone starts at midnight.</Copy>
      <Input label="Not before" placeholder="YYYY-MM-DD or YYYY-MM-DDTHH:MM"
        value={date} change={setDate} disabled={busy} singleLine />
      <View style={styles.row}>
        <Button label="Schedule" primary disabled={busy || !validDate || !target} press={saveLater} />
        <Button label="Cancel" disabled={busy} press={() => { setScheduling(false); setInputFocused(false); }} />
      </View>
    </View> : <View style={styles.row}>
      {card.kind === "wait" && <Button label="Done" primary disabled={busy || !target || doneBlocked} press={markDone} />}
      <Button label="Later" disabled={busy || !target} press={() => setScheduling(true)} />
      <ChatButton target={agentId ? target : null} disabled={busy}
        destination={question ? { kind: "asker", questionId: question.id } : { kind: "owner" }} />
      <Button label="Skip" disabled={busy} press={skip} />
    </View>}
  </Card>;
}

function ChoiceBinding({ id, scope, enabled, answer }: {
  id: string; scope: ReturnType<typeof useActionScope>; enabled: boolean; answer: () => void;
}) {
  useActionHandler(id, answer, { scope, enabled });
  return null;
}
