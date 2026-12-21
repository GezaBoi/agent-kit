import { defineRpc } from "@getpaseo/plugin";
import { z } from "zod";

import {
  attentionResultSchema, goalListResultSchema, listResultSchema, showResultSchema,
  boardGoalSchema, boardItemSchema, boardQuestionSchema, deliveryRecipientSchema,
  projectedOwnerWaitSchema, projectedPreviewSchema, repositoryKeySchema, slugSchema, timestampSchema,
  type GoalStep,
} from "./board.generated";

export const slug = slugSchema;
export const repositoryKey = repositoryKeySchema;
const id = z.string().min(1).max(256);
const timestamp = timestampSchema;
const previewUrl = (minLoopbackPort: number) => z.string().superRefine((value, ctx) => {
  if (/[\s\u0000-\u0020\u007f\\]/u.test(value)) {
    ctx.addIssue({ code: "custom", message: "unsafe design URL" });
    return;
  }
  const loopback = /^http:\/\/127\.0\.0\.1:([0-9]+)(?:[/?#].*)?$/u.exec(value);
  // Board CLI validates HTTPS ownership against the local kit share ledger.
  const tailnet = /^https:\/\/(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net(?::([0-9]+))?(?:[/?#].*)?$/u.exec(value);
  const portText = loopback?.[1] ?? tailnet?.[1];
  const port = portText === undefined ? 443 : Number(portText);
  if ((!loopback && !tailnet) || (loopback && port < minLoopbackPort)
    || (portText !== undefined && (String(port) !== portText || port < 1 || port > 65535))
    || (tailnet && portText === "443")) {
    ctx.addIssue({ code: "custom", message: "expected a loopback or registered tailnet preview URL" });
  }
});
const designReviewUrl = previewUrl(8400);
const storedPreviewUrl = previewUrl(1);
const actionText = z.string().trim()
  // Match the CLI's additional edge whitespace before composing the persisted delivery plan.
  .transform((value) => value.replace(/^[\s\u001c-\u001f\u0085]+|[\s\u001c-\u001f\u0085]+$/gu, ""))
  .pipe(z.string().min(1).max(4000).refine((value) => !value.includes("\0")));

export const boardScope = z.discriminatedUnion("kind", [
  z.strictObject({ kind: z.literal("global") }),
  z.strictObject({ kind: z.literal("project"), projectId: id }),
  z.strictObject({ kind: z.literal("workspace"), workspaceId: id }),
]);

const projectedPreview = projectedPreviewSchema.extend({
  local_url: storedPreviewUrl,
  tailnet_url: storedPreviewUrl.nullable(),
});

export const boardQuestion = boardQuestionSchema.extend({
  preview: projectedPreview.optional(),
}).transform(({ state, ...question }) => ({
  ...question,
  state: state ?? (question.resolution ? "resolved" : question.answer ? "answered" : "open"),
}));

const confirmedRecipient = z.strictObject({
  kind: deliveryRecipientSchema.shape.kind,
  agentId: id,
});
const recipient = confirmedRecipient.extend({ workspaceId: id, title: z.string() });
const delivery = deliveryRecipientSchema.extend({ ...recipient.shape });
const about = z.preprocess(
  (value) => Array.isArray(value) ? value.map((point) => typeof point === "string" ? point.trim() : point) : value,
  boardItemSchema.shape.about,
);

export const boardItem = boardItemSchema.extend({
  about,
  owner_wait: projectedOwnerWaitSchema.extend({
    design_url: designReviewUrl.optional(),
    design_workspace: id.optional(),
  }).nullable(),
  questions: z.array(boardQuestion),
  delivery_receipts: z.array(boardItemSchema.shape.delivery_receipts.element.extend({
    recipients: z.array(delivery),
  })),
});

const nextFinding = z.object({
  code: z.enum(["next_stale", "next_question_answered", "next_already_merged", "next_already_released"]),
  next_updated_at: timestamp,
  question_id: slug.optional(),
  tag: z.string().optional(),
  integration_ref: z.string().optional(),
}).nullish();
export const boardShowResult = showResultSchema.extend({ item: boardItem, next_finding: nextFinding });

export const boardRepository = listResultSchema.extend({
  items: z.array(boardItem),
});

const compareTimestamps = (a: string, b: string) => Date.parse(a) - Date.parse(b);

const boardGoal = boardGoalSchema.extend({
  about,
  activation_at: boardGoalSchema.shape.activation_at.default(null),
  idle_hours: boardGoalSchema.shape.idle_hours.default(null),
  deliverables: z.array(boardItem),
}).transform(({ status, ...goal }) => {
  // A scoped CLI read can come from an older project pin.
  if (status !== "paused") return { ...goal, status };
  const { deliverables, steps, remaining_steps } = goal;
  if (goal.scheduled_only) {
    const activations = deliverables.flatMap((item) => [...item.questions, item.owner_wait].flatMap((row) =>
      row?.derived?.scheduled && row.derived.activation_at ? [row.derived.activation_at] : []));
    return { ...goal, status: "scheduled" as const, activation_at: activations.sort(compareTimestamps)[0] ?? null };
  }
  if ((deliverables.length || steps.length) && !remaining_steps.length && deliverables.every((item) => item.status === "done")) {
    const times = [...deliverables.map((item) => item.done_at ?? item.updated_at),
      ...steps.flatMap((step) => step.completed_at ?? [])];
    return { ...goal, status: "done" as const, done_at: times.sort(compareTimestamps).at(-1) ?? goal.updated_at };
  }
  const blocked = deliverables.some((item) => item.status === "blocked" || (item.status !== "done" && item.blockers.length));
  return { ...goal, status: blocked ? "blocked" as const : "idle" as const };
});
export const goalRepository = goalListResultSchema.extend({
  goals: z.array(boardGoal),
});

const unavailableProjects = z.array(z.object({ repositoryKey, project: z.string() })).optional();
export type UnavailableProjects = z.output<typeof unavailableProjects>;

export const boardGoalListRpc = defineRpc({
  name: "board.goals",
  input: z.strictObject({
    scope: boardScope, repositoryKey: repositoryKey.optional(), sidebar: z.boolean().optional(), roster: z.boolean().optional(),
  }),
  output: z.object({ repositories: z.array(goalRepository.extend({
    projectId: id.nullable(), workspaceIds: z.array(id).optional(),
  })), unavailableProjects }),
});

export const boardGoalLeadRpc = defineRpc({
  name: "board.goal-lead",
  input: z.strictObject({ scope: boardScope, repositoryKey, goalId: slug }),
  output: z.object({ lead: z.object({ agentId: id, title: z.string() }).nullable() }),
});

const goalReviewTarget = { scope: boardScope, repositoryKey, goalId: slug, revision: timestamp, stateAt: timestamp };
export const boardGoalReviewRpc = defineRpc({
  name: "board.goal-review",
  input: z.discriminatedUnion("kind", [
    z.strictObject({ ...goalReviewTarget, kind: z.literal("close") }),
    z.strictObject({ ...goalReviewTarget, kind: z.literal("reopen"), reason: z.string().trim().min(1).max(500) }),
  ]),
  output: z.object({ goal: boardGoal }),
});

const target = {
  scope: boardScope,
  repositoryKey,
  deliverable: slug,
};

const actionTarget = { ...target, revision: timestamp };
const answer = { kind: z.literal("answer"), questionId: slug };
const claim = { kind: z.literal("claim") };
const resume = { kind: z.literal("resume") };
const confirmation = { confirmedRecipients: z.array(confirmedRecipient).min(1).max(2) };

export const boardChatRpc = defineRpc({
  name: "board.chat",
  input: z.strictObject({
    ...target,
    destination: z.discriminatedUnion("kind", [
      z.strictObject({ kind: z.literal("owner") }),
      z.strictObject({ kind: z.literal("designer") }),
      z.strictObject({ kind: z.literal("orchestrator") }),
      z.strictObject({ kind: z.literal("checklist"), checkId: slug }),
      z.strictObject({ kind: z.literal("asker"), questionId: slug }),
    ]),
  }),
  output: z.object({ agentId: id, title: z.string() }),
});

export const boardListRpc = defineRpc({
  name: "board.list",
  input: z.strictObject({
    scope: boardScope,
    deliverable: slug.optional(),
    queue: z.boolean().optional(),
  }),
  output: z.object({
    repositories: z.array(boardRepository.extend({ projectId: id.nullable() })),
    workspaces: z.array(z.object({ workspaceId: id, repositoryKey, cwd: z.string() })).optional(),
    ownerTimezone: z.string().nullable().optional(),
    unavailableProjects,
  }),
});

export const boardAttentionCount = attentionResultSchema.shape.repositories.element;

export const boardAttentionRpc = defineRpc({
  name: "board.attention",
  input: z.strictObject({}),
  output: z.object({
    workspaces: z.array(z.object({ workspaceId: id, count: boardAttentionCount.shape.count })),
    next_activation: timestamp.optional(),
  }),
});

export const boardShowRpc = defineRpc({
  name: "board.show",
  input: z.strictObject({ ...target, nextFinding: z.literal(true).optional() }),
  output: z.object({ item: boardItem, next_finding: nextFinding }),
});

export const boardPreviewRpc = defineRpc({
  name: "board.preview",
  input: z.discriminatedUnion("kind", [
    z.strictObject({ ...actionTarget, ...answer }),
    z.strictObject({ ...actionTarget, ...claim }),
    z.strictObject({ ...actionTarget, ...resume }),
  ]),
  output: z.object({ recipients: z.array(recipient) }),
});

export const boardActionRpc = defineRpc({
  name: "board.action",
  input: z.discriminatedUnion("kind", [
    z.strictObject({ ...actionTarget, ...answer, ...confirmation, text: actionText, other: z.literal(true).optional(),
      note: actionText.optional() }),
    z.strictObject({ ...actionTarget, ...claim, ...confirmation, note: actionText.optional() }),
    z.strictObject({ ...actionTarget, ...resume, ...confirmation, note: actionText.optional() }),
  ]),
  output: z.object({
    item: boardItem,
    deliveries: z.array(delivery),
  }),
});

export type DiscussionSubject = { questionId: string } | { waitSince: string };

export const boardDiscussionRpc = defineRpc({
  name: "board.discuss",
  input: z.union([
    z.strictObject({ ...actionTarget, questionId: slug }),
    z.strictObject({ ...actionTarget, waitSince: timestamp }),
  ]),
  output: z.object({
    item: boardItem,
    agentId: id.nullable(),
    unsavedDeliveryStatus: z.enum(["accepted", "unconfirmed", "not_sent"]).optional(),
  }),
});

export function discussionReceipt(item: BoardItem, subject: DiscussionSubject) {
  return item.delivery_receipts.filter((receipt) => receipt.kind === "discuss" &&
    ("questionId" in subject ? receipt.question_id === subject.questionId
      : receipt.question_id === null && receipt.wait_since === subject.waitSince))
    .at(-1)?.recipients[0];
}

export function standaloneOwnerRequest(item: BoardItem, waitSince: string) {
  const wait = item.owner_wait;
  return item.status !== "done" && item.derived.waiting_on_you && !item.derived.owner_wait_suppressed &&
    wait && wait.since === waitSince && !wait.question_id && !wait.pr_number &&
    !wait.derived?.linked_question_id && !wait.derived?.scheduled ? wait : null;
}

export function linkedOwnerRequest(item: BoardItem, questionId: string) {
  const wait = item.owner_wait;
  return item.status !== "done" && !item.claim && item.derived.waiting_on_you && !item.derived.owner_wait_suppressed
    && !wait?.derived?.scheduled && wait?.question_id === questionId ? wait : null;
}

export const boardNotBefore = z.string().regex(/^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?$/);
export const boardQueueActionRpc = defineRpc({
  name: "board.queue-action",
  input: z.discriminatedUnion("kind", [
    z.strictObject({ ...actionTarget, kind: z.literal("defer-question"), questionId: slug, notBefore: boardNotBefore }),
    z.strictObject({ ...actionTarget, kind: z.literal("defer-wait"), waitSince: timestamp, notBefore: boardNotBefore }),
    z.strictObject({ ...actionTarget, kind: z.literal("done"), waitSince: timestamp }),
    z.strictObject({ ...actionTarget, kind: z.literal("outside-check-in"),
      questionId: slug.optional(), checkInAt: timestamp, later: z.boolean() }),
  ]),
  output: z.object({ item: boardItem }),
});

export const githubLogin = z.string().regex(/^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?(?![\s\S])/i);
export const githubRepository = z.string().regex(/^[a-z0-9-]+\/[a-z0-9_.-]+(?![\s\S])/i)
  .refine((value) => !/\/\.{1,2}$/.test(value));
export const githubHead = z.string().length(40).regex(/^[a-f0-9]{40}$/);
const mergeReviewTarget = {
  repository: githubRepository,
  number: z.number().int().positive(),
  head: githubHead,
  approver: githubLogin,
};
const mergeApprovalTarget = {
  ...actionTarget,
  scope: z.strictObject({ kind: z.literal("global") }),
  ...mergeReviewTarget,
};
export function mergeApprovalKey({ repository, number, head }: z.output<z.ZodObject<typeof mergeReviewTarget>>) {
  return `${repository}/${number}/${head}`;
}

export const boardMergeApprovalsRpc = defineRpc({
  name: "board.merge-approvals",
  input: z.strictObject({}),
  output: z.object({
    approvals: z.array(z.object(mergeApprovalTarget)),
    unavailable: z.boolean(),
  }),
});
export const boardMergeApproveRpc = defineRpc({
  name: "board.merge-approve",
  input: z.strictObject({ ...mergeApprovalTarget, confirmed: z.literal(true) }),
  output: z.object({ reviewId: z.number().int().positive() }),
});

export type BoardScope = z.infer<typeof boardScope>;
export type BoardItem = z.infer<typeof boardItem>;
export type BoardGoal = z.infer<typeof boardGoal>;
export type { GoalStep };
export type GoalRepository = z.output<typeof boardGoalListRpc.output>["repositories"][number];

export function emptyImplicitGoal(goal: BoardGoal) {
  return goal.implicit && !goal.deliverables.length && !goal.steps.length
    && !goal.about?.length && !goal.closure && !goal.prior_closures.length;
}
