import { useHosts, useRpc } from "@getpaseo/plugin/client";
import type { RpcInput } from "@getpaseo/plugin";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { View } from "react-native";
import { boardGoalReviewRpc, type BoardGoal, type BoardScope } from "../shared/board";
import { errorText, goalKey, refreshBoardLists } from "./data";
import { Button, Copy, Input, styles } from "./ui";

export function GoalReviewAction({ scope, repositoryKey, goal, hostId, undo, onReviewed }: {
  scope: BoardScope; repositoryKey: string; goal: BoardGoal; hostId?: string; undo?: boolean;
  onReviewed?: (updated: BoardGoal) => void;
}) {
  const call = useRpc(boardGoalReviewRpc);
  const cache = useQueryClient();
  const online = useHosts().some(({ serverId, status }) => status === "online" && (!hostId || serverId === hostId));
  const [reason, setReason] = useState("");
  const [showReason, setShowReason] = useState(false);
  const mutation = useMutation({
    mutationFn: (input: RpcInput<typeof boardGoalReviewRpc>) => call(input),
    networkMode: "always",
    retry: false,
    onSuccess: ({ goal }) => {
      setReason("");
      setShowReason(false);
      onReviewed?.(goal);
    },
    onSettled: () => {
      if (hostId) refreshBoardLists(cache, hostId);
      else void cache.invalidateQueries({ queryKey: goalKey });
    },
  });
  const current = mutation.data?.goal && mutation.data.goal.updated_at >= goal.updated_at ? mutation.data.goal : goal;
  const stateAt = current.closure?.at ?? current.ready_to_close_at;
  if (!stateAt || current.implicit) return null;
  const base = { scope, repositoryKey, goalId: current.id, revision: current.updated_at, stateAt };
  const disabled = !online || mutation.isPending;
  return <View style={styles.stack}>
    {mutation.error && <Copy tone="warning">{errorText(mutation.error)}</Copy>}
    {current.closure ? showReason ? <>
      <Input label="Reason for reopening" value={reason} change={setReason} disabled={disabled} singleLine maxLength={500} androidTouchTarget />
      <View style={styles.row}>
        <Button label="Reopen goal" androidTouchTarget primary disabled={disabled || !reason.trim() || reason.trim().length > 500}
          press={() => mutation.mutate({ ...base, kind: "reopen", reason: reason.trim() })} />
        <Button label="Cancel" androidTouchTarget disabled={mutation.isPending} press={() => setShowReason(false)} />
      </View>
    </> : <View style={styles.row}>
      {(undo || mutation.data?.goal.closure) && <Button label="Undo closure" androidTouchTarget disabled={disabled}
        press={() => mutation.mutate({ ...base, kind: "reopen", reason: "Undo closure" })} />}
      {!undo && <Button label="Reopen goal" androidTouchTarget disabled={disabled} press={() => setShowReason(true)} />}
    </View> : !undo && <View style={styles.row}>
      <Button label="Close goal" androidTouchTarget primary disabled={disabled}
        press={() => mutation.mutate({ ...base, kind: "close" })} />
    </View>}
  </View>;
}
