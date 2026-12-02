import { execFile } from "node:child_process";
import { constants } from "node:fs";
import { access, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { delimiter, isAbsolute, join } from "node:path";
import { promisify } from "node:util";
import { z } from "zod";
import type { RpcInput } from "@getpaseo/plugin";
import { boardClaim, boardItem, boardQuestion, boardRepository, type boardActionRpc } from "../shared/board";

const exec = promisify(execFile);
const itemResult = z.object({ item: boardItem });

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
  ): Promise<z.output<Schema>> {
    if (!isAbsolute(cwd)) throw new Error("Paseo did not provide an absolute repository directory.");
    try {
      const { stdout } = await exec(this.executable, ["board", ...args, "--json"], {
        cwd,
        env: { ...process.env, PATH: this.path, PYTHONDONTWRITEBYTECODE: "1" },
        shell: false,
        timeout: 12_000,
        killSignal: "SIGKILL",
        maxBuffer: 8 * 1024 * 1024,
      });
      return schema.parse(JSON.parse(stdout));
    } catch {
      // CLI errors can contain private paths or input. Return a fixed error to the client.
      throw new Error(failure);
    }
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

  async mutate(cwd: string, action: RpcInput<typeof boardActionRpc>) {
    const guard = [
      "--repository-key", action.repositoryKey, "--if-updated-at", action.revision, "--by", "Casey",
    ];
    const failure = "The board action could not be confirmed. Refresh the deliverable to check its state. No messages were sent.";
    const { kind } = action;
    if (kind === "answer") {
      const result = await this.run(
        cwd, [kind, action.deliverable, action.questionId, ...guard, "--text=" + action.text],
        itemResult.extend({ question: boardQuestion }), failure,
      );
      return { kind, ...result };
    }
    const args = [kind, action.deliverable, ...guard];
    if (action.note) args.push("--note=" + action.note);
    if (kind === "resume") {
      const result = await this.run(cwd, args, itemResult.extend({
        previous_claim: boardClaim,
        resume_note: z.string().optional(),
      }), failure);
      return { kind, ...result };
    }
    return { kind, ...await this.run(cwd, args, itemResult, failure) };
  }
}

function deliverableFilter(deliverable?: string) {
  return deliverable ? ["--deliverable", deliverable] : [];
}
