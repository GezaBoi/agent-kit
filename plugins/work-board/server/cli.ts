import { execFile } from "node:child_process";
import { constants } from "node:fs";
import { access, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { delimiter, isAbsolute, join } from "node:path";
import { promisify } from "node:util";
import { z } from "zod";
import type { RpcInput, RpcOutput } from "@getpaseo/plugin";
import { boardItem, boardRepository, repositoryKey, slug, type boardActionRpc, type boardPreviewRpc } from "../shared/board";

const exec = promisify(execFile);
const itemResult = z.object({ item: boardItem });
const plannedResult = itemResult.extend({ receipt_id: slug });
type Plan = (RpcOutput<typeof boardPreviewRpc>["recipients"][number] & { message: string })[];

const maxRunning = 4;
const maxQueued = 32;
const queueTimeout = 5_000;
const stdinLimit = 64 * 1024;
let running = 0;
const queue: (() => void)[] = [];

function busy() {
  return new Error("The work board is busy. Try again shortly.");
}

export async function runBoardProcess<T>(operation: () => Promise<T>): Promise<T> {
  if (running < maxRunning) {
    running++;
  } else {
    if (queue.length >= maxQueued) throw busy();
    await new Promise<void>((resolve, reject) => {
      const ready = () => {
        clearTimeout(timeout);
        resolve();
      };
      const timeout = setTimeout(() => {
        queue.splice(queue.indexOf(ready), 1);
        reject(busy());
      }, queueTimeout);
      queue.push(ready);
    });
  }
  try {
    return await operation();
  } finally {
    const next = queue.shift();
    if (next) next();
    else running--;
  }
}

export class BoardCli {
  constructor(private readonly executable: string, private readonly path: string) {}

  static async fromDaemonPath() {
    // Resolve before changing directories. Ignore relative PATH entries, even for nested CLI tools.
    const directories = (process.env.PATH ?? "").split(delimiter).filter(isAbsolute);
    for (const directory of directories) {
      const executable = join(directory, "agent-kit");
      try {
        if (!(await stat(executable)).isFile()) continue;
        await access(executable, constants.X_OK);
        return new BoardCli(executable, directories.join(delimiter));
      } catch {
        // Continue through the daemon's PATH.
      }
    }
    throw new Error("The agent-kit executable is required on the Paseo daemon's PATH.");
  }

  private async run<Schema extends z.ZodType>(
    cwd: string,
    args: string[],
    schema: Schema,
    failure: string,
    payload?: object,
  ): Promise<z.output<Schema>> {
    if (!isAbsolute(cwd)) throw new Error("Paseo did not provide an absolute repository directory.");
    return runBoardProcess(async () => {
      try {
        const input = payload ? JSON.stringify(payload) : undefined;
        if (input !== undefined && Buffer.byteLength(input, "utf8") > stdinLimit) throw new Error(failure);
        const result = exec(this.executable, ["board", ...args, "--json"], {
          cwd,
          env: { ...process.env, PATH: this.path, PYTHONDONTWRITEBYTECODE: "1" },
          shell: false,
          timeout: 12_000,
          killSignal: "SIGKILL",
          maxBuffer: 8 * 1024 * 1024,
        });
        // A rejecting CLI may close its pipe early. Use its exit status and schema-validated output.
        result.child.stdin?.on("error", () => {});
        result.child.stdin?.end(input);
        const { stdout } = await result;
        return schema.parse(JSON.parse(stdout));
      } catch {
        // CLI errors can contain private paths or input.
        throw new Error(failure);
      }
    });
  }

  listAll(deliverable?: string) {
    return this.run(homedir(), ["list", "--all", ...deliverableFilter(deliverable)],
      z.object({ repositories: z.array(boardRepository) }), "Could not read the work board.");
  }

  list(cwd: string, deliverable?: string) {
    return this.run(cwd, ["list", ...deliverableFilter(deliverable)], boardRepository,
      "Could not read the work board for this repository.");
  }

  show(cwd: string, deliverable: string) {
    return this.run(cwd, ["show", deliverable], itemResult, "Could not read this deliverable.");
  }

  async identity(cwd: string) {
    if (!isAbsolute(cwd)) return null;
    const inaccessible = "Could not verify the Git repository.";
    try {
      const result = await this.run(cwd, ["identity"], z.object({ repository_key: repositoryKey }), inaccessible);
      return result.repository_key;
    } catch (error) {
      if (error instanceof Error && error.message === inaccessible) return null;
      throw error;
    }
  }

  mutate(cwd: string, action: RpcInput<typeof boardActionRpc>, plan: Plan) {
    const guard = [
      "--repository-key", action.repositoryKey, "--if-updated-at", action.revision, "--by", "Casey",
      "--payload-stdin",
    ];
    const failure = "The board action could not be confirmed. Refresh the deliverable to check its state. No messages were sent.";
    const { kind } = action;
    if (kind === "answer") {
      return this.run(
        cwd, [kind, action.deliverable, action.questionId, ...guard],
        plannedResult, failure, { text: action.text, delivery_plan: plan },
      );
    }
    const args = [kind, action.deliverable, ...guard];
    return this.run(cwd, args, plannedResult, failure, { note: action.note, delivery_plan: plan });
  }

  recordDelivery(cwd: string, action: RpcInput<typeof boardActionRpc>, receipt: string, agentId: string,
    status: "accepted" | "unconfirmed") {
    return this.run(cwd, ["delivery", action.deliverable, receipt, "--payload-stdin",
      "--repository-key", action.repositoryKey], itemResult,
    "The board action was saved. Check the refreshed board for unconfirmed deliveries.",
    { agent_id: agentId, outcome: status });
  }
}

function deliverableFilter(deliverable?: string) {
  return deliverable ? ["--deliverable", deliverable] : [];
}
