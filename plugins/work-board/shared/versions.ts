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
    })),
    paseo: z.array(z.object({
      component: z.enum(["cli", "desktop"]),
      version: z.string().nullable(),
      minimum: z.string().nullable(),
      status: z.enum(["older", "equal", "newer", "unknown"]),
    })),
  }),
});

export type WorkBoardVersions = z.output<typeof boardVersionsRpc.output>;
