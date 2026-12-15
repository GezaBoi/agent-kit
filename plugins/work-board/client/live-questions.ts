import type { PluginPaseoApi } from "@getpaseo/plugin/client";
import { z } from "zod";

type AgentHandle = ReturnType<PluginPaseoApi["agents"]["ref"]>;
type AgentSnapshot = NonNullable<ReturnType<AgentHandle["current"]>>;
type Permission = AgentSnapshot["pendingPermissions"][number];
type PermissionInput = Parameters<AgentHandle["respondToPermission"]>[0];

type LiveAgent = Pick<AgentSnapshot, "id" | "provider" | "title" | "labels" | "pendingPermissions" | "internal" | "archivedAt" | "workspaceId">;
export type LiveEntry = { agent: LiveAgent; project?: { projectName: string; projectKey?: string } | null };

const nonBlank = z.string().refine((value) => !!value.trim() && !value.includes("\0"));
const option = z.strictObject({ label: nonBlank, description: z.string().optional() });
const fields = {
  header: nonBlank,
  question: nonBlank,
  options: z.array(option),
  multiSelect: z.boolean().optional(),
};
const claude = z.strictObject({
  questions: z.array(z.strictObject({ ...fields, allowOther: z.boolean().optional() })).min(1),
});
const codex = z.strictObject({
  questions: z.array(z.strictObject({
    ...fields, id: nonBlank, isOther: z.boolean().optional(), isSecret: z.literal(false).optional(),
  })).min(1),
});

export type LiveField = {
  answerKey: string;
  header: string;
  question: string;
  options: (z.infer<typeof option>)[];
  multiSelect: boolean;
  freeText: boolean;
};
type LiveForm = { provider: "claude" | "codex"; fields: LiveField[]; signature: string };
export type LiveCard = {
  kind: "live";
  hostId: string;
  agentId: string;
  requestId: string;
  requestKind: Permission["kind"];
  key: string;
  project?: string;
  projectKey?: string;
  workspaceId?: string;
  agent: string;
  role?: string;
  title: string;
  form: LiveForm | null;
};

function unique(values: readonly string[]) {
  return new Set(values).size === values.length;
}

function safeKey(key: string) {
  return !Object.prototype.hasOwnProperty.call(Object.prototype, key) && key !== "prototype";
}

function signature(payload: unknown) {
  // SDK snapshots carry JSON. Object property order is immaterial, but every field and array order must match.
  return JSON.stringify(payload, (_key, value: unknown) =>
    value && typeof value === "object" && !Array.isArray(value)
      ? Object.fromEntries(Object.entries(value).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)) : value);
}

function parseForm(agentProvider: string, request: Permission): LiveForm | null {
  if (request.kind !== "question" || request.provider !== agentProvider || request.actions?.length) return null;
  let provider: LiveForm["provider"];
  let parsed: LiveField[];

  if (agentProvider === "claude" && request.name === "AskUserQuestion") {
    const input = claude.safeParse(request.input);
    if (!input.success) return null;
    provider = "claude";
    parsed = input.data.questions.map(({ allowOther, multiSelect, ...field }) => ({
      ...field, answerKey: field.question, multiSelect: multiSelect === true,
      freeText: allowOther === true || field.options.length === 0,
    }));
  } else if (agentProvider === "codex" && request.name === "request_user_input") {
    const input = codex.safeParse(request.input);
    const retained = codex.safeParse({ questions: request.metadata?.questions });
    if (!input.success || !retained.success || signature(input.data) !== signature(retained.data)) return null;
    const ids = input.data.questions.map(({ id }) => id);
    if (!unique(ids) || !ids.every(safeKey)) return null;
    provider = "codex";
    parsed = input.data.questions.map(({ id: _id, isSecret: _isSecret, isOther, multiSelect, ...field }) => ({
      ...field, answerKey: field.header, multiSelect: multiSelect === true,
      freeText: isOther === true || field.options.length === 0,
    }));
  } else {
    return null;
  }

  if (!unique(parsed.map(({ header }) => header)) || !unique(parsed.map(({ answerKey }) => answerKey))) return null;
  for (const { answerKey, options, multiSelect } of parsed) {
    const labels = options.map(({ label }) => label);
    if (!safeKey(answerKey) || !unique(labels) || labels.some((label) =>
      (provider === "codex" && label !== label.trim()) || (multiSelect && label.includes(",")))) return null;
  }
  return { provider, fields: parsed, signature: signature(request) };
}

export function liveCards(hostId: string, { agent, project }: LiveEntry): LiveCard[] {
  if (agent.archivedAt || agent.internal) return [];
  const counts = new Map<string, number>();
  for (const { id } of agent.pendingPermissions) counts.set(id, (counts.get(id) ?? 0) + 1);
  const seen = new Set<string>();
  return agent.pendingPermissions.flatMap((request) => {
    if (seen.has(request.id)) return [];
    seen.add(request.id);
    return [{
      kind: "live",
      hostId, agentId: agent.id, requestId: request.id, requestKind: request.kind,
      key: JSON.stringify(["live", hostId, agent.id, request.id]),
      project: project?.projectName, projectKey: project?.projectKey,
      workspaceId: agent.workspaceId,
      agent: agent.title || agent.id, role: agent.labels.role,
      title: request.title?.trim() || (request.kind === "question" ? "Agent question" : "Agent approval"),
      form: request.id.trim() && counts.get(request.id) === 1 ? parseForm(agent.provider, request) : null,
    }];
  });
}

export type LiveAnswer = { choices: readonly number[]; text: string };

export function liveResponse(card: LiveCard, answers: readonly LiveAnswer[]): PermissionInput | null {
  if (!card.form || card.form.fields.length !== answers.length) return null;
  const { fields } = card.form;
  const entries: [string, string][] = [];
  for (const [index, field] of fields.entries()) {
    const { choices, text } = answers[index];
    const custom = text.trim();
    if (!unique(choices.map(String)) || (!field.multiSelect && choices.length + Number(!!custom) > 1)) return null;
    const values: string[] = [];
    for (const choice of choices) {
      const selected = field.options[choice];
      if (!Number.isInteger(choice) || !selected) return null;
      values.push(selected.label);
    }
    if (custom) {
      if (!field.freeText || custom.includes("\0") || (field.multiSelect && custom.includes(","))) return null;
      values.push(custom);
    }
    if (!values.length) return null;
    entries.push([field.answerKey, values.join(", ")]);
  }
  return {
    requestId: card.requestId,
    response: { behavior: "allow", updatedInput: { answers: Object.fromEntries(entries) } },
  };
}

export type LiveSubmitResult = "invalid" | "changed" | "waiting" | "unconfirmed";
type AgentLookup = Pick<PluginPaseoApi["agents"], "ref">;

function liveHandle(agents: AgentLookup, card: LiveCard) {
  const handle = agents.ref(card.agentId);
  return handle.address.serverId === card.hostId && handle.address.agentId === card.agentId ? handle : null;
}

export async function submitLiveQuestion(
  agents: AgentLookup,
  card: LiveCard,
  answers: readonly LiveAnswer[],
  stillVisible: () => boolean,
  beforeDispatch: () => boolean = () => true,
): Promise<LiveSubmitResult> {
  const response = liveResponse(card, answers);
  const fingerprint = card.form?.signature;
  if (!response || !fingerprint) return "invalid";
  if (!stillVisible()) return "changed";
  const handle = liveHandle(agents, card);
  if (!handle) return "changed";
  const snapshot = await handle.refresh();
  if (!snapshot || snapshot.agent.id !== card.agentId) return "changed";
  const current = liveCards(card.hostId, snapshot).find(({ requestId }) => requestId === card.requestId);
  if (current?.form?.signature !== fingerprint || !stillVisible()) return "changed";
  if (!beforeDispatch()) return "invalid";
  try {
    await handle.respondToPermission(response);
  } catch {
    return "unconfirmed";
  }
  // The SDK dispatches this response without a delivery acknowledgment.
  return "waiting";
}

export async function checkLiveDispatch(agents: AgentLookup, card: LiveCard): Promise<"gone" | "unconfirmed"> {
  try {
    const handle = liveHandle(agents, card);
    const snapshot = await handle?.refresh();
    if (snapshot?.agent.id === card.agentId && !snapshot.agent.pendingPermissions.some(({ id }) => id === card.requestId)) {
      return "gone";
    }
  } catch {
    // A read error leaves the transport outcome unknown.
  }
  return "unconfirmed";
}

export function openLiveChat(navigation: { openAgent: (ref: { agentId: string; serverId: string }) => void }, card: LiveCard) {
  navigation.openAgent({ agentId: card.agentId, serverId: card.hostId });
}
