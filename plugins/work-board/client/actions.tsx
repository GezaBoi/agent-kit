import type { RpcInput } from "@getpaseo/plugin";
import type { PluginScreenProps } from "@getpaseo/plugin/client";
import { useRpc } from "@getpaseo/plugin/client";
import { skipToken, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useState } from "react";
import { Text, View } from "react-native";
import { boardActionRpc, boardChatRpc, boardPreviewRpc, type BoardItem } from "../shared/board";
import { boardKey, errorText, recipientName, updateBoardItem, type Delivery, type Target } from "./data";
import { age, Button, Card, Copy, Input, styles, useColors } from "./ui";

export const BoardActions = createContext<Pick<PluginScreenProps, "host" | "navigation"> & {
  refreshBadges: () => void;
} | null>(null);

function useBoardActions() {
  const actions = useContext(BoardActions);
  if (!actions) throw new Error("Missing work board actions.");
  return actions;
}

export function ChatButton({ target, destination, label = "Open chat" }: {
  target: Target | null;
  destination: RpcInput<typeof boardChatRpc>["destination"];
  label?: string;
}) {
  const { host, navigation } = useBoardActions();
  const chat = useRpc(boardChatRpc);
  const lookup = useMutation({
    mutationFn: chat,
    retry: false,
    onSuccess: ({ agentId }) => navigation?.openAgent({ agentId, serverId: host.id }),
  });
  if (!target || !navigation) return null;
  return <View style={styles.stack}>
    <Button label={lookup.isPending ? "Finding chat…" : label} disabled={lookup.isPending}
      press={() => lookup.mutate({ ...target, destination })} />
    {lookup.isError && <Copy tone="warning">{errorText(lookup.error)}</Copy>}
  </View>;
}

type Preview = RpcInput<typeof boardPreviewRpc>;
type Action = RpcInput<typeof boardActionRpc>;

function useDelivery(item: BoardItem, slot: string) {
  const { host, refreshBadges } = useBoardActions();
  const call = useRpc(boardActionRpc);
  const cache = useQueryClient();
  const receiptKey = [...boardKey(host.id), "receipt", item.repository_key, item.deliverable, slot];
  const receipt = useQuery<Delivery[]>({ queryKey: receiptKey, queryFn: skipToken, gcTime: 60 * 60_000 });
  const mutation = useMutation({
    mutationFn: async (action: Action) => {
      await cache.cancelQueries({ queryKey: [...boardKey(host.id), "list"] });
      return call(action);
    },
    networkMode: "always",
    retry: false,
    onSuccess: ({ item: updated, deliveries }) => {
      cache.setQueryData(receiptKey, deliveries);
      updateBoardItem(cache, host.id, updated);
      refreshBadges();
    },
    onSettled: () => {
      void cache.invalidateQueries({ queryKey: [...boardKey(host.id), "list"] });
    },
  });
  return { mutation, deliveries: receipt.data };
}

function DeliveryStatus({ deliveries }: { deliveries?: Delivery[] }) {
  if (!deliveries?.length) return null;
  return <View accessibilityLiveRegion="polite" style={styles.stack}>
    <Copy tone="muted">Saved to the board</Copy>
    {deliveries.map((recipient) => <Copy key={recipient.agentId}
      tone={recipient.status === "unconfirmed" ? "warning" : "success"}>
      {recipientName(recipient)} · {recipient.status === "accepted" ? "Accepted by Paseo" : "Delivery unconfirmed"}
    </Copy>)}
  </View>;
}

function usePreview(input: Preview | null) {
  const { host } = useBoardActions();
  const preview = useRpc(boardPreviewRpc);
  return useQuery({
    queryKey: [...boardKey(host.id), "preview", input],
    queryFn: () => input ? preview(input) : Promise.resolve(null),
    enabled: input !== null,
    retry: false,
    staleTime: 15_000,
  });
}

function Recipients({ preview }: { preview: ReturnType<typeof usePreview> }) {
  if (preview.isError) return <Copy tone="warning">{errorText(preview.error)}</Copy>;
  if (preview.isPending) return <Copy tone="muted">Checking recipients…</Copy>;
  return <View style={styles.stack}>
    {preview.data?.recipients.map((recipient) => <Copy key={recipient.agentId} tone="muted">
      {recipient.kind === "primary" ? "To" : "Also notifies"} · {recipientName(recipient)}
    </Copy>)}
  </View>;
}

export function QuestionCard({ item, question, target, showItem }: {
  item: BoardItem; question: BoardItem["questions"][number]; target: Target | null; showItem?: boolean;
}) {
  const [choice, setChoice] = useState<number | null>(null);
  const [custom, setCustom] = useState(false);
  const [draft, setDraft] = useState("");
  const input = target && !question.answer
    ? { ...target, revision: item.updated_at, kind: "answer" as const, questionId: question.id }
    : null;
  const preview = usePreview(input);
  const { mutation, deliveries } = useDelivery(item, `question/${question.id}`);
  const answer = custom || !question.choices.length ? draft.trim()
    : choice === null ? "" : question.choices[choice] ?? "";
  const disabled = mutation.isPending || !input || !preview.isSuccess || !preview.data?.recipients.length;
  const askMeta = showItem ? `${item.project} · ${item.title} · ` : "";

  return <Card muted={Boolean(question.answer)}>
    <Copy tone="muted">{askMeta}Asked {age(question.asked_at)}</Copy>
    <Copy heading="item">{question.text}</Copy>
    {question.answer ? <Copy tone="muted">{question.answer.by} · {question.answer.text} · {age(question.answer.at)}</Copy>
      : <>
        {target ? <>
          {question.choices.length > 0 && <View accessibilityRole="radiogroup" style={styles.row}>
            {question.choices.map((label, index) => <Button key={index} label={label} radio
              selected={!custom && choice === index} disabled={mutation.isPending}
              press={() => { setChoice(index); setCustom(false); }} />)}
            {question.free_text_allowed && <Button label="Write an answer" radio selected={custom}
              press={() => setCustom(true)} disabled={mutation.isPending} />}
          </View>}
          {question.free_text_allowed && (custom || !question.choices.length) &&
            <Input label="Your answer" value={draft} change={setDraft} disabled={mutation.isPending} />}
          <Recipients preview={preview} />
          <View style={styles.row}>
            <Button label={mutation.isPending ? "Sending…" : "Send answer"} primary
              disabled={disabled || !answer || answer.length > 4000 || answer.includes("\0")}
              press={() => { if (input) mutation.mutate({ ...input, text: answer }); }} />
          </View>
        </> : <Copy tone="muted">Open this Git project in Paseo to answer.</Copy>}
      </>}
    {mutation.isError && <Copy tone="warning">{errorText(mutation.error)} Check the refreshed board before acting again.</Copy>}
    <DeliveryStatus deliveries={deliveries} />
  </Card>;
}

export function ClaimControl({ item, target, canClaim }: {
  item: BoardItem; target: Target | null; canClaim: boolean;
}) {
  const [mode, setMode] = useState<"claim" | "resume" | null>(null);
  const [note, setNote] = useState("");
  const kind = item.claim ? "resume" : "claim";
  const input: Exclude<Preview, { kind: "answer" }> | null = mode === kind && target
    ? { ...target, revision: item.updated_at, kind }
    : null;
  const preview = usePreview(input);
  const { mutation, deliveries } = useDelivery(item, "claim");
  const disabled = mutation.isPending || !preview.isSuccess || !preview.data?.recipients.length || note.includes("\0");

  function confirm() {
    if (!input || disabled) return;
    mutation.mutate({ ...input, note: note.trim() || undefined }, {
      onSuccess: () => { setMode(null); setNote(""); },
    });
  }

  return <View style={styles.stack}>
    {item.claim && <>
      <Copy tone="warning">{item.claim.by} is on it · {age(item.claim.since)}</Copy>
      {item.claim.note ? <Copy tone="muted">{item.claim.note}</Copy> : null}
    </>}
    {input ? <View style={styles.stack}>
      <Input label="Add a short note (optional)" value={note} change={setNote} disabled={mutation.isPending} />
      <Recipients preview={preview} />
      <View style={styles.row}>
        <Button label="Cancel" disabled={mutation.isPending} press={() => { setMode(null); setNote(""); }} />
        <Button label={mutation.isPending ? "Sending…" : kind === "claim" ? "Confirm — I’m on it" : "Confirm resume"}
          primary disabled={disabled} press={confirm} />
      </View>
    </View> : target && (item.claim || canClaim) && <View style={styles.row}>
      <Button label={item.claim ? "Done, resume" : "I’ll take this"} press={() => setMode(kind)} />
    </View>}
    {mutation.isError && <Copy tone="warning">{errorText(mutation.error)} Check the refreshed board before acting again.</Copy>}
    <DeliveryStatus deliveries={deliveries} />
  </View>;
}

export function Mockups({ item, target }: { item: BoardItem; target: Target | null }) {
  const colors = useColors();
  if (!item.design) return null;
  const { slug, artboards } = item.design;
  return <View style={[styles.stack, { borderTopWidth: 1, borderColor: colors.border, paddingTop: 10 }]}>
    <Copy heading="item">Mockups</Copy>
    <Copy tone="muted">{slug} · {artboards.length} {artboards.length === 1 ? "artboard" : "artboards"}</Copy>
    <View style={styles.row}>{artboards.map((title, index) => <Text key={index} style={{
      color: colors.foreground, backgroundColor: colors.surface2, borderRadius: 5, padding: 6, flexShrink: 1,
    }}>{title}</Text>)}</View>
    <Copy tone="muted">In Designer chat, ask for the “{slug}” canvas.</Copy>
    <View style={styles.row}><ChatButton target={target} destination={{ kind: "designer" }} label="Open Designer chat" /></View>
  </View>;
}
