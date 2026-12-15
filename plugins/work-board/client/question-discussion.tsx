import { useRpc, type PluginClientContext, type PluginScreenProps } from "@getpaseo/plugin/client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext } from "react";
import type { BoardItem } from "../shared/board";
import { boardChatRpc, boardDiscussionRpc } from "../shared/board";
import { discussionContext } from "../shared/question-copy";
import { errorText, refreshBoardLists, updateBoardItem, type Target } from "./data";
import { Button, Copy } from "./ui";

export const BoardComposerLookup = createContext<PluginClientContext["composers"] | undefined>(undefined);

export function QuestionDiscussion({ target, item, question, disabled, host, navigation }: {
  target: Target; item: BoardItem; question: BoardItem["questions"][number]; disabled?: boolean;
} & Pick<PluginScreenProps, "host" | "navigation">) {
  const composers = useContext(BoardComposerLookup);
  const chat = useRpc(boardChatRpc);
  const discuss = useRpc(boardDiscussionRpc);
  const cache = useQueryClient();
  const action = useMutation({
    retry: false,
    mutationFn: async () => {
      const { agentId } = await chat({ ...target, destination: { kind: "orchestrator" } });
      const composer = composers?.({ agentId })[0];
      if (!composer && !navigation) throw new Error("The project orchestrator’s chat is unavailable on this client.");
      const result = await discuss({
        ...target, revision: item.updated_at, questionId: question.id, agentId,
        sendContext: composer ? undefined : true,
      });
      updateBoardItem(cache, host.id, result.item);
      if (composer) {
        const context = discussionContext(item, question);
        const draft = composer.prompt;
        if (!draft.includes(context)) composer.setPrompt(draft ? `${draft}\n\n${context}` : context);
        try {
          await composer.focus();
          return result;
        } catch (error) {
          if (!navigation) throw error;
        }
      }
      navigation?.openAgent({ agentId, serverId: host.id });
      return result;
    },
    onSettled: () => refreshBoardLists(cache, host.id),
  });
  return <>
    <Button label={action.isPending ? "Opening orchestrator chat…" : "Iterate with orchestrator"}
      disabled={disabled || action.isPending} press={() => action.mutate()} />
    {action.isError && <Copy tone="warning">{errorText(action.error)}</Copy>}
    {action.data?.contextUnconfirmed && <Copy tone="warning">The discussion is recorded. Check the chat for the context before sending it again.</Copy>}
  </>;
}
