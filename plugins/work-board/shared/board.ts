import { defineRpc } from "@getpaseo/plugin";
import { z } from "zod";

export const slug = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,99}$/);
export const repositoryKey = z.string().length(64).regex(/^[a-f0-9]+$/);
const id = z.string().min(1).max(256);
const timestamp = z.iso.datetime();
const actionText = z.string().trim().min(1).max(4000).refine((value) => !value.includes("\0"));

export const boardScope = z.discriminatedUnion("kind", [
  z.strictObject({ kind: z.literal("project"), projectId: id }),
  z.strictObject({ kind: z.literal("workspace"), workspaceId: id }),
]);

export const boardQuestion = z.object({
  id: slug,
  text: z.string(),
  choices: z.array(z.string()),
  free_text_allowed: z.boolean(),
  asked_by: z.string(),
  asked_at: timestamp,
  answer: z.object({ text: z.string(), by: z.string(), at: timestamp }).nullable(),
});

export const boardClaim = z.object({ by: z.string(), note: z.string(), since: timestamp });

export const boardItem = z.object({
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
  owner_wait: z.object({ for: z.string(), reason: z.string(), since: timestamp }).nullable(),
  blockers: z.array(z.object({ text: z.string(), severity: z.string(), since: timestamp })),
  checklist: z.array(z.object({
    id: slug,
    kind: z.enum(["acceptance", "slice", "finding"]),
    text: z.string(),
    status: z.enum(["open", "done", "flagged"]),
    assignee: z.string().nullable(),
    completed_by: z.string().optional(),
    flagged_by: z.string().optional(),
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
  design: z.object({
    slug,
    artboards: z.array(z.string()),
    source: z.enum(["detected", "linked"]),
  }).nullable(),
  created_at: timestamp,
  updated_at: timestamp,
  activity: z.array(z.object({ at: timestamp, agent: z.string().nullable(), text: z.string() })),
  derived: z.object({
    stale: z.boolean(),
    overdue: z.boolean(),
    waiting_on_you: z.boolean(),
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

const target = {
  scope: boardScope,
  repositoryKey,
  deliverable: slug,
};

const actionTarget = { ...target, revision: timestamp };
const answer = { kind: z.literal("answer"), questionId: slug };
const claim = { kind: z.literal("claim") };
const resume = { kind: z.literal("resume") };
const recipient = z.object({
  kind: z.enum(["primary", "notice"]),
  agentId: id,
  workspaceId: id,
  title: z.string(),
});

export const boardChatRpc = defineRpc({
  name: "board.chat",
  input: z.strictObject({
    ...target,
    destination: z.discriminatedUnion("kind", [
      z.strictObject({ kind: z.literal("owner") }),
      z.strictObject({ kind: z.literal("designer") }),
      z.strictObject({ kind: z.literal("checklist"), checkId: slug }),
    ]),
  }),
  output: z.object({ agentId: id, title: z.string() }),
});

export const boardListRpc = defineRpc({
  name: "board.list",
  input: z.strictObject({
    scope: z.union([z.strictObject({ kind: z.literal("global") }), boardScope]),
    deliverable: slug.optional(),
  }),
  output: z.object({
    repositories: z.array(boardRepository.extend({ projectId: id.nullable() })),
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
    z.strictObject({ ...actionTarget, ...answer, text: actionText }),
    z.strictObject({ ...actionTarget, ...claim, note: actionText.optional() }),
    z.strictObject({ ...actionTarget, ...resume, note: actionText.optional() }),
  ]),
  output: z.object({
    item: boardItem,
    deliveries: z.array(recipient.extend({ status: z.enum(["accepted", "unconfirmed"]) })),
  }),
});

export type BoardScope = z.infer<typeof boardScope>;
export type BoardItem = z.infer<typeof boardItem>;
