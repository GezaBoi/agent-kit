import { useHosts, useRpc, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useToast } from "@getpaseo/plugin/client/ui";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, type ReactNode } from "react";
import { View } from "react-native";
import { boardChatRpc, boardDiscussionRpc, discussionReceipt, standaloneOwnerRequest, type BoardItem, type DiscussionSubject } from "../shared/board";
import { boardKey, boardReadError, errorText, refreshBoardLists, updateBoardItem, type Target } from "./data";
import { useBoardQuery } from "./query";
import { boardRefreshMs } from "./scope";
import { Button, Chip, Copy, styles } from "./ui";

const unconfirmed = "Context delivery could not be confirmed. Check the orchestrator’s chat before sending it yourself.";
const notSent = "The orchestrator changed before the context could be sent. Try again.";
const receiptWarning = {
  accepted: "Paseo accepted the context. The Work Board could not confirm that the delivery receipt was saved.",
  unconfirmed: "The Work Board could not confirm delivery or whether the delivery receipt was saved. Check the orchestrator’s chat for the message.",
  not_sent: "The context was not sent, and the Work Board could not confirm that the delivery receipt was saved.",
};

type DiscussionProps = Pick<PluginScreenProps, "host"> & {
  navigation?: Pick<NonNullable<PluginScreenProps["navigation"]>, "openAgent">;
  target: Target; item: BoardItem; disabled?: boolean;
};

export function QuestionDiscussion({ question, ...props }: DiscussionProps & { question: BoardItem["questions"][number] }) {
  return <BoardDiscussion {...props} subject={{ questionId: question.id }} />;
}

export function OwnerWaitDiscussion({ waitSince, children, ...props }: DiscussionProps & {
  waitSince: string; children: (opening: boolean) => ReactNode;
}) {
  return <BoardDiscussion {...props} subject={{ waitSince }}>{children}</BoardDiscussion>;
}

function BoardDiscussion({ target, item, subject, disabled, host, navigation, children }: DiscussionProps & {
  subject: DiscussionSubject; children?: (opening: boolean) => ReactNode;
}) {
  const discuss = useRpc(boardDiscussionRpc);
  const online = useHosts().some(({ serverId, status }) => serverId === host.id && status === "online");
  const toast = useToast();
  const cache = useQueryClient();
  const opening = useRef(false);
  const receipt = (actionItem: BoardItem) => discussionReceipt(actionItem, subject);
  const wait = "waitSince" in subject;
  const chat = useRpc(boardChatRpc);
  const savedDelivery = receipt(item);
  const orchestrator = useBoardQuery(host.id, {
    queryKey: [...boardKey(host.id), "orchestrator", target],
    enabled: wait && online && !!navigation && (!savedDelivery || savedDelivery.status === "not_sent"),
    queryFn: () => chat({ ...target, destination: { kind: "orchestrator" } }),
    refetchInterval: boardRefreshMs,
    retry: false,
  });
  const action = useMutation({
    retry: false,
    networkMode: "always",
    mutationFn: async () => {
      const result = await discuss({ ...target, revision: item.updated_at, ...subject });
      const { item: updated, agentId, unsavedDeliveryStatus } = result;
      updateBoardItem(cache, host.id, updated);
      if (unsavedDeliveryStatus) toast.show(receiptWarning[unsavedDeliveryStatus], { variant: "warning" });
      else if (!agentId) toast.error("waitSince" in subject && !standaloneOwnerRequest(updated, subject.waitSince)
        ? "This to-do changed before the context could be sent." : notSent);
      else if (receipt(updated)?.status === "unconfirmed") toast.error(unconfirmed);
      if (agentId) {
        try {
          await navigation?.openAgent({ agentId, serverId: host.id });
        } catch {
          toast.show("The orchestrator’s chat could not open.", { variant: "warning" });
        }
      }
      return result;
    },
    onError: (error) => { toast.error(errorText(error)); },
    onSettled: () => {
      opening.current = false;
      refreshBoardLists(cache, host.id);
    },
  });
  const updated = action.data?.item;
  const delivery = receipt(updated && updated.updated_at >= item.updated_at ? updated : item);
  const unsavedStatus = delivery?.status === "pending" ? action.data?.unsavedDeliveryStatus : undefined;
  const canReopen = delivery && delivery.status !== "not_sent";
  const button = (!wait || canReopen || (orchestrator.data && !boardReadError(orchestrator))) && <Button
    label={action.isPending ? "Opening orchestrator chat…"
      : canReopen ? "Open orchestrator chat" : wait ? "Start with orchestrator" : "Iterate with orchestrator"}
    primary={wait} androidTouchTarget={wait} disabled={disabled || action.isPending || !navigation || !online} press={() => {
      if (opening.current || !online) return;
      opening.current = true;
      action.mutate();
    }} />;
  return <>
    {wait && (delivery?.status === "accepted" || unsavedStatus === "accepted") && <Chip tone="success">Started</Chip>}
    {wait ? <View style={styles.row}>{button}{children?.(action.isPending)}</View> : button}
    <View accessibilityLiveRegion="polite">
      {action.isError && <Copy tone="warning">{errorText(action.error)}</Copy>}
      {unsavedStatus ? <Copy tone="warning">{receiptWarning[unsavedStatus]}</Copy>
        : delivery?.status === "pending" && <Copy tone="muted">The delivery receipt is pending. Check the orchestrator’s chat for the message.</Copy>}
      {delivery?.status === "unconfirmed" && <Copy tone="warning">{unconfirmed}</Copy>}
      {delivery?.status === "not_sent" && <Copy tone="warning">{notSent}</Copy>}
    </View>
  </>;
}
