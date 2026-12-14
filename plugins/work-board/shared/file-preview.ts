import { defineRpc, type RpcInput } from "@getpaseo/plugin";
import { z } from "zod";
import { boardScope, repositoryKey, slug } from "./board";

const options = { compatibleImages: z.boolean().optional() };
const location = { scope: boardScope, repositoryKey, ...options };
const liveId = z.string().min(1).max(256);
const filePath = z.string().max(4096).refine((path) => path.startsWith("/") && !/[\p{Cc}\\]/u.test(path));
const metadata = { name: z.string(), size: z.number().int().nonnegative() };
export const filePreviewResult = z.discriminatedUnion("kind", [
  z.object({ ...metadata, kind: z.enum(["text", "markdown"]), text: z.string() }),
  z.object({ ...metadata, kind: z.literal("image"), mime: z.enum(["image/png", "image/jpeg", "image/gif", "image/webp"]), data: z.string() }),
  z.object({ ...metadata, kind: z.literal("metadata") }),
  z.object({ ...metadata, kind: z.literal("too-large"), limit: z.number().int().positive() }),
]);

export const boardFileRpc = defineRpc({
  name: "board.file",
  input: z.union([
    z.strictObject({ ...location, deliverable: slug, path: filePath }),
    z.strictObject({ ...location, goalId: slug, path: filePath }),
    z.strictObject({ agentId: liveId, requestId: liveId, path: filePath, ...options }),
  ]),
  output: filePreviewResult,
});

type WithoutViewOptions<T> = T extends { path: string } ? Omit<T, "path" | "compatibleImages"> : never;
export type FileTarget = WithoutViewOptions<RpcInput<typeof boardFileRpc>>;
