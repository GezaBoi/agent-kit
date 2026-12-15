import { defineRpc } from "@getpaseo/plugin";
import { z } from "zod";

export const slug = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,99}$/);
export const repositoryKey = z.string().length(64).regex(/^[a-f0-9]+$/);
const id = z.string().min(1).max(256);
const timestamp = z.iso.datetime();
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

const schedule = {
  not_before: timestamp.optional(),
  not_before_input: z.string().optional(),
  derived: z.object({
    scheduled: z.boolean(),
    activation_at: timestamp.optional(),
    activation_input: z.string().optional(),
    linked_question_id: slug.optional(),
  }).optional(),
};

const outsideWait = z.object({
  person: z.string(),
  reason: z.string(),
  since: timestamp,
  interval_seconds: z.number().int().positive(),
  next_check_in_at: timestamp,
  last_check_in: z.object({ at: timestamp, status: z.enum(["queued", "unconfirmed", "no_agent"]) }).optional(),
});
const outsideAnswer = z.object({ person: z.string(), text: z.string(), by: z.string(), at: timestamp });
const questionIdentity = z.object({ kind: z.string(), id: z.string().optional(), name: z.string().optional() });
const ownerWaitEntry = z.object({
  deliverable: slug, question_id: slug.optional(), for: z.string(), reason: z.string(), since: timestamp,
});

export const boardQuestion = z.object({
  ...schedule,
  id: slug,
  text: z.string(),
  headline: z.string().optional(),
  choices: z.array(z.string()),
  choice_details: z.array(z.object({
    recommended: z.boolean().optional(),
    consequence: z.string().optional(),
    requires_note: z.boolean().optional(),
  })).optional(),
  free_text_allowed: z.boolean(),
  asked_by: z.string(),
  asked_at: timestamp,
  global_id: z.string().optional(),
  asker_identity: questionIdentity.optional(),
  recipient_identity: questionIdentity.optional(),
  origin_host: z.string().nullish(),
  blocks: z.string().optional(),
  outside_wait: outsideWait.optional(),
  outside_answers: z.array(outsideAnswer).optional(),
  notes: z.array(z.object({ text: z.string(), by: z.string(), at: timestamp })).optional(),
  withdrawal: z.object({ reason: z.string(), by: z.string(), at: timestamp }).optional(),
  state: z.enum(["open", "seen", "with_owner", "answered", "resolved"]).optional(),
  seen_at: timestamp.optional(),
  with_owner_at: timestamp.optional(),
  discussion_started_at: timestamp.optional(),
  preview: z.object({ local_url: storedPreviewUrl, tailnet_url: storedPreviewUrl.nullable() }).optional(),
  answer: z.object({ text: z.string(), by: z.string(), at: timestamp, other: z.literal(true).optional(),
    note: z.string().optional() }).nullable(),
  follow_up_to: slug.optional(),
  supersedes: slug.optional(),
  resolution: z.object({ note: z.string(), at: timestamp, superseded_by: slug.optional() }).optional(),
  agent_check: z.object({
    state: z.enum(["checking", "confirmed", "unconfirmed", "no_agent"]),
    reference: slug,
    since: timestamp,
    deadline: timestamp,
    note: z.string().optional(),
  }).optional(),
}).transform(({ state, ...question }) => ({
  ...question,
  state: state ?? (question.resolution ? "resolved" : question.answer ? "answered" : "open"),
}));

export const boardClaim = z.object({ by: z.string(), note: z.string(), since: timestamp });

const confirmedRecipient = z.strictObject({
  kind: z.enum(["primary", "notice"]),
  agentId: id,
});
const recipient = confirmedRecipient.extend({ workspaceId: id, title: z.string() });
const deliveryStatus = z.enum(["pending", "accepted", "unconfirmed", "not_sent"]);
const delivery = z.object({ ...recipient.shape, status: deliveryStatus });

const aboutPoint = z.string().trim().min(1).refine(
  (point) => [...point].length <= 240 && !/[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/.test(point),
  "About points must be one line of at most 240 characters",
);
const about = z.array(aboutPoint).max(4).optional();

export const boardItem = z.object({
  about,
  repository_key: repositoryKey,
  project: z.string(),
  deliverable: slug,
  title: z.string(),
  goal: z.string(),
  owner: z.string().nullable(),
  role: z.string().nullable(),
  worktree: z.string(),
  branch: z.string(),
  status: z.enum(["planned", "in_progress", "in_review", "waiting_on_owner", "blocked", "done"]),
  next: z.string().nullable(),
  done_at: timestamp.nullable(),
  owner_wait: z.object({
    pr_number: z.number().int().positive().optional(),
    ...schedule, for: z.string(), reason: z.string(), since: timestamp, question_id: slug.optional(),
    design_url: designReviewUrl.optional(), design_workspace: id.optional(),
    design_preview_status: z.string().optional(),
  }).nullable(),
  owner_waits: z.array(ownerWaitEntry).optional(),
  waiting_on_others: z.array(outsideWait.extend({ deliverable: slug, question_id: slug.optional() })).optional(),
  outside_wait: outsideWait.optional(),
  outside_answers: z.array(outsideAnswer).optional(),
  blockers: z.array(z.object({ text: z.string(), severity: z.string(), since: timestamp })),
  checklist: z.array(z.object({
    id: slug,
    kind: z.enum(["acceptance", "slice", "finding"]),
    text: z.string(),
    status: z.enum(["open", "done", "flagged"]),
    assignee: z.string().nullable(),
    completed_by: z.string().optional(),
    flagged_by: z.string().nullish(),
    note: z.string().optional(),
    since: timestamp.optional(),
  })),
  pr: z.object({
    number: z.number().int(),
    url: z.string(),
    ci: z.string().nullable(),
    review: z.string().nullable(),
  }).nullable(),
  jobs: z.array(z.object({ label: z.string(), kind: z.string(), status: z.string() })),
  questions: z.array(boardQuestion),
  claim: boardClaim.nullable(),
  delivery_receipts: z.array(z.object({
    id: slug,
    kind: z.enum(["answer", "claim", "resume", "discuss"]),
    question_id: slug.nullable(),
    recipients: z.array(delivery),
  })),
  design: z.object({
    slug,
    artboards: z.array(z.string()),
    source: z.enum(["detected", "linked"]),
  }).nullable(),
  created_at: timestamp,
  updated_at: timestamp,
  activity: z.array(z.object({ at: timestamp, agent: z.string().nullable(), text: z.string() })),
  derived: z.object({
    lifecycle: z.object({
      stage: z.enum(["building", "in_review", "approved", "in_release"]),
      at: timestamp, agent: z.string().nullable(), text: z.string(),
    }).optional(),
    stale: z.boolean(),
    overdue: z.boolean(),
    waiting_on_you: z.boolean(),
    scheduled: z.boolean().optional(),
    scheduled_only: z.boolean().optional(),
    scheduled_count: z.number().int().nonnegative().optional(),
    owner_wait_suppressed: z.boolean().optional(),
    outside_only: z.boolean().optional(),
    open_question_count: z.number().int().nonnegative(),
    attention_suppressed: z.boolean(),
    active: z.boolean(),
    recently_done: z.boolean(),
  }),
});

export const boardRepository = z.object({
  repository_key: repositoryKey,
  project: z.string(),
  cwd: z.string(),
  project_owner: z.string(),
  workspace_root: z.string().optional(),
  items: z.array(boardItem),
});

const goalStep = z.object({
  id: slug,
  text: z.string(),
  phase: z.string().optional(),
  deliverable: slug.optional(),
  created_at: timestamp,
  completed_at: timestamp.nullable(),
});
const goalClosure = z.object({
  at: timestamp,
  by: z.string(),
  role: z.enum(["owner", "orchestrator"]),
  approved_by: z.string(),
  approval: z.string().nullable(),
});
const goalStatus = z.enum(["active", "waiting_on_owner", "scheduled", "blocked", "idle", "done"]);
const compareTimestamps = (a: string, b: string) => Date.parse(a) - Date.parse(b);

const boardGoal = z.object({
  about,
  id: slug,
  aliases: z.array(slug).optional(),
  title: z.string(),
  implicit: z.boolean(),
  status: z.union([goalStatus, z.literal("paused")]),
  created_at: timestamp,
  updated_at: timestamp,
  done_at: timestamp.nullable(),
  steps: z.array(goalStep),
  remaining_steps: z.array(goalStep),
  scheduled_only: z.boolean().optional(),
  activation_at: timestamp.nullable().default(null),
  idle_hours: z.number().int().nonnegative().nullable().default(null),
  deliverables: z.array(boardItem),
  owner_waits: z.array(ownerWaitEntry),
  running_status: z.enum(["in_progress", "in_review"]).nullish(),
  live_running_status: z.enum(["in_progress", "in_review"]).nullish(),
  wait_since: timestamp.nullable(),
  closure: goalClosure.nullable(),
  prior_closures: z.array(goalClosure),
  parked: z.object({ reason: z.string(), at: timestamp }).nullable(),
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
export const goalRepository = boardRepository.omit({ items: true }).extend({ goals: z.array(boardGoal) });

export const boardGoalListRpc = defineRpc({
  name: "board.goals",
  input: z.strictObject({
    scope: boardScope, repositoryKey: repositoryKey.optional(), sidebar: z.boolean().optional(), roster: z.boolean().optional(),
  }),
  output: z.object({ repositories: z.array(goalRepository.extend({
    projectId: id.nullable(), workspaceIds: z.array(id).optional(),
  })) }),
});

export const boardGoalLeadRpc = defineRpc({
  name: "board.goal-lead",
  input: z.strictObject({ scope: boardScope, repositoryKey, goalId: slug }),
  output: z.object({ lead: z.object({ agentId: id, title: z.string() }).nullable() }),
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
  }),
});

export const boardAttentionCount = z.object({
  repository_key: repositoryKey,
  count: z.number().int().nonnegative(),
  next_activation: timestamp.optional(),
});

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
  input: z.strictObject(target),
  output: z.object({ item: boardItem }),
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

export const boardDiscussionRpc = defineRpc({
  name: "board.discuss",
  input: z.strictObject({ ...actionTarget, questionId: slug }),
  output: z.object({ item: boardItem, agentId: id.nullable() }),
});

export function discussionReceipt(item: BoardItem, questionId: string) {
  return item.delivery_receipts.filter(({ kind, question_id }) => kind === "discuss" && question_id === questionId)
    .at(-1)?.recipients[0];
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
export type GoalStep = z.infer<typeof goalStep>;
export type GoalRepository = z.output<typeof boardGoalListRpc.output>["repositories"][number];

export function emptyImplicitGoal(goal: BoardGoal) {
  return goal.implicit && !goal.deliverables.length && !goal.steps.length
    && !goal.about?.length && !goal.closure && !goal.prior_closures.length;
}
