import { defineRpc } from "@getpaseo/plugin";
import { z } from "zod";
import { repositoryKey } from "./board";
import { feedbackPinSchema } from "./board.generated";

const fingerprint = z.string().regex(/^[a-f0-9]{64}$/u);
export const mirrorStatus = z.discriminatedUnion("linked", [
  z.object({ linked: z.literal(false) }),
  z.object({ linked: z.literal(true), origin: z.string(), org: z.string(), project: z.string(),
    last_pushed: z.string().nullable(), pending_since: z.string().nullable(),
    reason: z.string().nullable(), disclosure: fingerprint.nullable(), disclosure_entries: z.array(z.string()).optional(),
    disclosure_includes_mockups: z.boolean().optional(), disclosure_includes_people: z.boolean().optional(),
    disclosure_interactive: z.boolean().optional() }),
]);

export const mirrorStatusRpc = defineRpc({
  name: "board.mirror.status",
  input: z.strictObject({ repositoryKey }),
  output: mirrorStatus,
});

export const mirrorApproveRpc = defineRpc({
  name: "board.mirror.approve",
  input: z.strictObject({ repositoryKey, disclosure: fingerprint }),
  output: mirrorStatus,
});

export const mirrorBindings = z.object({
  boards: z.string(), bindings: z.string(),
  links: z.array(z.object({ key: repositoryKey, checkout: z.string(), file: z.string(), origin: z.string(),
    source: z.string(), receives: z.boolean() })),
});
export type MirrorLink = z.output<typeof mirrorBindings>["links"][number];

export const mirrorEvent = z.object({
  sequence: z.number().int().positive(),
  status: z.string(),
  reconcileOnly: z.literal(true).optional(),
  deliverable: z.string().optional(),
  question: z.string().optional(),
  questionVersion: fingerprint.optional(),
  displayedVersion: fingerprint.optional(),
  actor: z.string().optional(),
  routingVersion: z.literal(2).optional(),
  intent: z.literal("decision").optional(),
  authorityPerson: z.string().optional(),
  authorityKind: z.enum(["project_owner", "source_holder"]).optional(),
  sourcePerson: z.string().optional(),
  consentRevision: z.number().int().nonnegative().optional(),
  text: z.string().max(4000).nullable().optional(),
  note: z.string().max(4000).nullable().optional(),
  other: z.boolean().optional(),
  retryOf: z.number().int().positive().optional(),
  feedback: z.object({
    comment: z.string().refine(value => [...value].length >= 1 && [...value].length <= 4000),
    pins: z.array(feedbackPinSchema).max(10),
  }).optional(),
});
export const mirrorEvents = z.object({
  events: z.array(mirrorEvent).max(50),
  cursor: z.number().int().nonnegative().optional(),
  disconnected: z.boolean().optional(),
  server_person: z.string().optional(),
});
export type MirrorEvent = z.output<typeof mirrorEvent>;

export type RemoteDecision = {
  event: string;
  source: string;
  actor: string;
  version: string;
  displayed_version: string;
  source_person: string;
  authority: "project_owner" | "source_holder";
  consent_revision: number;
};

export type MirrorReceiptTarget = {
  deliverable: string;
  question: string;
  remote: RemoteDecision;
  previous?: string;
};
