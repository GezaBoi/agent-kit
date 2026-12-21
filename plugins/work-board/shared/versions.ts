import { defineRpc } from "@getpaseo/plugin";
import { z } from "zod";

export const boardVersionsRpc = defineRpc({
  name: "board.versions",
  input: z.strictObject({}),
  output: z.object({
    machine_version: z.string(),
    projects: z.array(z.object({
      project: z.string(),
      mode: z.enum(["private", "shared"]),
      version: z.string().nullable(),
      comparison: z.enum(["older", "equal", "newer", "unknown"]),
      rollout: z.object({
        status: z.enum(["checking", "repair", "verified", "adoption_due", "adopted", "unknown"]),
        check: z.enum(["sync", "doctor"]).optional(),
        worktree: z.string().optional(),
        responsible_role: z.string(),
      }).optional(),
    })),
    paseo: z.array(z.object({
      component: z.enum(["cli", "desktop"]),
      version: z.string().nullable(),
      minimum: z.string().nullable(),
      status: z.enum(["older", "equal", "newer", "unknown"]),
    })),
    release: z.object({
      tag: z.string(),
      approved: z.boolean(),
      published: z.boolean(),
      complete: z.boolean().nullable(),
      checkout: z.string().nullish(),
      resume_command: z.string().nullable(),
    }).nullish(),
    reminder_worker: z.object({
      status: z.enum(["running", "selected", "off"]),
      version: z.string().nullable(),
    }).nullish(),
  }),
});

export type WorkBoardVersions = z.output<typeof boardVersionsRpc.output>;
