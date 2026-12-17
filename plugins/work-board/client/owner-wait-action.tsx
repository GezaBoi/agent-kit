import type { RpcInput } from "@getpaseo/plugin";
import { useHosts, useRpc } from "@getpaseo/plugin/client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { View } from "react-native";
import { boardNotBefore, boardQueueActionRpc, standaloneOwnerRequest, type BoardItem, type BoardScope } from "../shared/board";
import { boardLinkLabels, parseBoardLinks } from "../shared/board-links";
import { ownerRequestCopy } from "../shared/question-copy";
import { useBoardActions } from "./actions";
import { BoardLinks, itemFileTarget } from "./board-links";
import { Disclosure } from "./board-summary";
import { boardKey, errorText, refreshBoardLists, updateBoardItem, type Target } from "./data";
import { sinceLabel, type GoalAsk } from "./goal-data";
import { OwnerWaitDiscussion } from "./question-discussion";
import { queueScreenId } from "./scope";
import { Button, Copy, Input, styles, useAppearance } from "./ui";
import { activeDeliverableWait } from "./view-data";

export function StandaloneWait({ ask, target, scope, now, hideSummary }: {
  ask: GoalAsk; target: Target | null; scope: BoardScope; now: number; hideSummary?: boolean;
}) {
  const { headline, details } = ownerRequestCopy(ask.text);
  const linkedHeadline = hideSummary && parseBoardLinks(headline).some(({ path, href }) => path || href);
  const files = itemFileTarget(ask.item, scope);
  return <View style={styles.stack}>
    {!hideSummary && <>
      <Copy heading="item"><BoardLinks text={headline} target={files} /></Copy>
      <Copy tone={ask.aged ? "warning" : "muted"}>{sinceLabel(ask.since, now)}</Copy>
    </>}
    {(details || linkedHeadline) && <Disclosure label="Request background">
      {linkedHeadline && <Copy><BoardLinks text={headline} target={files} /></Copy>}
      {details && <Copy><BoardLinks text={details} target={files} /></Copy>}
    </Disclosure>}
    <StandaloneWaitActions item={ask.item} target={target} />
  </View>;
}

function StandaloneWaitActions({ item, target }: { item: BoardItem; target: Target | null }) {
  const { openScreen } = useAppearance();
  const wait = activeDeliverableWait(item);
  if (wait?.pr_number) {
    return <Button label="Review approval in Queue" disabled={!openScreen} press={() =>
      openScreen?.({ screenId: queueScreenId, params: {
        repositoryKey: item.repository_key, deliverable: item.deliverable, prNumber: String(wait.pr_number),
      } })} />;
  }
  return target && wait && standaloneOwnerRequest(item, wait.since) &&
    <OwnerWaitActions key={wait.since} item={item} target={target} waitSince={wait.since} />;
}

export function OwnerWaitActions({ item, target, waitSince, disabled, run }: {
  item: BoardItem; target: Target; waitSince: string; disabled?: boolean;
  run?: (action: () => Promise<unknown>) => Promise<void>;
}) {
  const { host, navigation } = useBoardActions();
  const online = useHosts().some(({ serverId, status }) => serverId === host.id && status === "online");
  const call = useRpc(boardQueueActionRpc);
  const cache = useQueryClient();
  const [mode, setMode] = useState<"actions" | "later" | "done">("actions");
  const [date, setDate] = useState("");
  const mutation = useMutation({
    mutationFn: async (input: RpcInput<typeof boardQueueActionRpc>) => {
      await cache.cancelQueries({ queryKey: [...boardKey(host.id), "list"] });
      return call(input);
    },
    networkMode: "always",
    retry: false,
    onSuccess: ({ item: updated }) => { updateBoardItem(cache, host.id, updated); },
    onSettled: () => { refreshBoardLists(cache, host.id); },
  });
  const locked = disabled || !online || mutation.isPending;
  const doneBlocked = Boolean(item.waiting_on_others?.length) || item.questions.some(({ answer, state, derived }) =>
    !answer && (state === "with_owner" || derived?.scheduled));
  const notBefore = date.trim();
  const validDate = boardNotBefore.safeParse(notBefore).success;
  const cancel = () => { mutation.reset(); setMode("actions"); };

  function submit(kind: "done" | "defer-wait") {
    if (locked || (kind === "done" ? doneBlocked : !validDate)) return;
    const base = { ...target, revision: item.updated_at, waitSince };
    const input: RpcInput<typeof boardQueueActionRpc> = kind === "done"
      ? { ...base, kind } : { ...base, kind, notBefore };
    if (run) void run(() => mutation.mutateAsync(input));
    else mutation.mutate(input);
  }

  return <View style={styles.stack}>
    {mode === "later" ? <>
      <Copy tone="muted">Use the project’s owner time zone. A date alone starts at midnight.</Copy>
      <Input androidTouchTarget label="Not before" placeholder="YYYY-MM-DD or YYYY-MM-DDTHH:MM"
        value={date} change={setDate} disabled={locked} singleLine />
      <View style={styles.row}>
        <Button androidTouchTarget label="Schedule" primary disabled={locked || !validDate} press={() => submit("defer-wait")} />
        <Button androidTouchTarget label="Cancel" disabled={mutation.isPending} press={cancel} />
      </View>
    </> : mode === "done" ? <>
      <Copy>Mark {boardLinkLabels(item.title)} done?</Copy>
      <View style={styles.row}>
        <Button androidTouchTarget label="Confirm done" primary disabled={locked || doneBlocked} press={() => submit("done")} />
        <Button androidTouchTarget label="Cancel" disabled={mutation.isPending} press={cancel} />
      </View>
    </> : <OwnerWaitDiscussion item={item} target={target} waitSince={waitSince}
      host={host} navigation={navigation} disabled={locked}>
      {(opening) => <>
        <Button androidTouchTarget label="Later" disabled={locked || opening} press={() => setMode("later")} />
        <Button androidTouchTarget label="Mark done" quiet disabled={locked || opening || doneBlocked} press={() => setMode("done")} />
      </>}
    </OwnerWaitDiscussion>}
    {!run && mutation.isError && <View accessibilityLiveRegion="polite">
      <Copy tone="warning">{errorText(mutation.error)}</Copy>
    </View>}
  </View>;
}
