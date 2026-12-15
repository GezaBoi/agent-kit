import { useRpc } from "@getpaseo/plugin/client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { View } from "react-native";
import { boardQueueActionRpc, type BoardItem, type BoardScope } from "../shared/board";
import { boardLinkLabels } from "../shared/board-links";
import { ownerRequestCopy } from "../shared/question-copy";
import { useBoardActions } from "./actions";
import { BoardLinks, itemFileTarget } from "./board-links";
import { Disclosure } from "./board-summary";
import { errorText, refreshBoardLists, updateBoardItem, type Target } from "./data";
import { sinceLabel, type GoalAsk } from "./goal-data";
import { Button, Copy, styles } from "./ui";
import { activeDeliverableWait } from "./view-data";

export function StandaloneWait({ ask, target, scope, now, hideSummary }: {
  ask: GoalAsk; target: Target | null; scope: BoardScope; now: number; hideSummary?: boolean;
}) {
  const { headline, details } = ownerRequestCopy(ask.text);
  const files = itemFileTarget(ask.item, scope);
  return <View style={styles.stack}>
    {!hideSummary && <>
      <Copy heading="item"><BoardLinks text={headline} target={files} /></Copy>
      <Copy tone={ask.aged ? "warning" : "muted"}>{sinceLabel(ask.since, now)}</Copy>
    </>}
    {details && <Disclosure label="Request background"><Copy><BoardLinks text={details} target={files} /></Copy></Disclosure>}
    <MarkOwnerWaitDone item={ask.item} target={target} />
  </View>;
}

function MarkOwnerWaitDone({ item, target }: { item: BoardItem; target: Target | null }) {
  const { host } = useBoardActions();
  const call = useRpc(boardQueueActionRpc);
  const cache = useQueryClient();
  const [confirm, setConfirm] = useState(false);
  const mutation = useMutation({
    mutationFn: call,
    retry: false,
    onSuccess: ({ item: updated }) => { updateBoardItem(cache, host.id, updated); },
    onSettled: () => { refreshBoardLists(cache, host.id); },
  });
  const wait = activeDeliverableWait(item);
  if (!target || !wait || wait.question_id || item.status === "done" || item.waiting_on_others?.length
    || item.questions.some(({ answer, state, derived }) => !answer && (state === "with_owner" || derived?.scheduled))) {
    return null;
  }
  return <View style={styles.stack}>
    {confirm ? <>
      <Copy>Mark {boardLinkLabels(item.title)} done?</Copy>
      <View style={styles.row}>
        <Button label="Confirm done" primary disabled={mutation.isPending} press={() => mutation.mutate({
          ...target, revision: item.updated_at, kind: "done", waitSince: wait.since,
        })} />
        <Button label="Cancel" disabled={mutation.isPending} press={() => setConfirm(false)} />
      </View>
    </> : <Button label="Mark done" press={() => setConfirm(true)} />}
    {mutation.isError && <Copy tone="warning">{errorText(mutation.error)}</Copy>}
  </View>;
}
