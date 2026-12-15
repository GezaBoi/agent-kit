import { useHosts, useRpc, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useToast } from "@getpaseo/plugin/client/ui";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";
import { View } from "react-native";
import { boardDiscussionRpc, type BoardItem } from "../shared/board";
import { errorText, refreshBoardLists, updateBoardItem, type Target } from "./data";
import { Button, Copy } from "./ui";

const unconfirmed = "Context delivery could not be confirmed. Check the orchestrator’s chat before sending it yourself.";

export function QuestionDiscussion({ target, item, question, disabled, host, navigation }: {
  target: Target; item: BoardItem; question: BoardItem["questions"][number]; disabled?: boolean;
} & Pick<PluginScreenProps, "host" | "navigation">) {
  const discuss = useRpc(boardDiscussionRpc);
  const online = useHosts().some(({ serverId, status }) => serverId === host.id && status === "online");
  const toast = useToast();
  const cache = useQueryClient();
  const opening = useRef(false);
  const receipt = (actionItem: BoardItem) => actionItem.delivery_receipts
    .find(({ kind, question_id }) => kind === "discuss" && question_id === question.id)?.recipients[0];
  const action = useMutation({
    retry: false,
    networkMode: "always",
    mutationFn: async () => {
      const { item: updated, agentId } = await discuss({ ...target, revision: item.updated_at, questionId: question.id });
      updateBoardItem(cache, host.id, updated);
      if (!agentId) toast.error("The orchestrator changed before the context could be sent.");
      else if (receipt(updated)?.status === "unconfirmed") toast.error(unconfirmed);
      if (agentId) navigation?.openAgent({ agentId, serverId: host.id });
      return updated;
    },
    onError: (error) => { toast.error(errorText(error)); },
    onSettled: () => {
      opening.current = false;
      refreshBoardLists(cache, host.id);
    },
  });
  const delivery = receipt(item) ?? (action.data && receipt(action.data));
  return <>
    <Button label={action.isPending ? "Opening orchestrator chat…"
      : delivery ? "Open orchestrator chat" : "Iterate with orchestrator"}
      disabled={disabled || action.isPending || !navigation || !online} press={() => {
        if (opening.current || !online) return;
        opening.current = true;
        action.mutate();
      }} />
    <View accessibilityLiveRegion="polite">
      {action.isError && <Copy tone="warning">{errorText(action.error)}</Copy>}
      {delivery?.status === "pending" && <Copy tone="muted">Context delivery is pending. Check the orchestrator’s chat for the message.</Copy>}
      {delivery?.status === "unconfirmed" && <Copy tone="warning">{unconfirmed}</Copy>}
    </View>
  </>;
}
