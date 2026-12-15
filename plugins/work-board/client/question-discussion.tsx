import { useRpc, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useToast } from "@getpaseo/plugin/client/ui";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";
import { View } from "react-native";
import { boardChatRpc, boardDiscussionRpc, type BoardItem } from "../shared/board";
import { errorText, refreshBoardLists, updateBoardItem, type Target } from "./data";
import { Button, Copy } from "./ui";

const unconfirmed = "Context delivery could not be confirmed. Check the orchestrator’s chat before sending it yourself.";

export function QuestionDiscussion({ target, item, question, disabled, host, navigation }: {
  target: Target; item: BoardItem; question: BoardItem["questions"][number]; disabled?: boolean;
} & Pick<PluginScreenProps, "host" | "navigation">) {
  const chat = useRpc(boardChatRpc);
  const discuss = useRpc(boardDiscussionRpc);
  const toast = useToast();
  const cache = useQueryClient();
  const opening = useRef(false);
  const receipt = (actionItem: BoardItem) => actionItem.delivery_receipts
    .find(({ kind, question_id }) => kind === "discuss" && question_id === question.id)?.recipients[0];
  const action = useMutation({
    retry: false,
    mutationFn: async () => {
      if (!navigation) return;
      const previous = receipt(item);
      if (previous) {
        navigation.openAgent({ agentId: previous.agentId, serverId: host.id });
        return;
      }
      const { agentId } = await chat({ ...target, destination: { kind: "orchestrator" } });
      const result = discuss({ ...target, revision: item.updated_at, questionId: question.id, agentId }).then(({ item }) => {
        updateBoardItem(cache, host.id, item);
        if (receipt(item)?.status === "unconfirmed") toast.error(unconfirmed);
        return item;
      });
      try {
        navigation.openAgent({ agentId, serverId: host.id });
      } finally {
        await result;
      }
      return result;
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
      disabled={disabled || action.isPending || !navigation} press={() => {
        if (opening.current) return;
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
