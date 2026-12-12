import { execFile } from "node:child_process";
import { constants } from "node:fs";
import { access, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { delimiter, isAbsolute, join } from "node:path";
import { promisify } from "node:util";
import { z } from "zod";
import type { RpcInput, RpcOutput } from "@getpaseo/plugin";
import { boardItem, boardRepository, goalRepository, repositoryKey, slug, type boardActionRpc, type boardPreviewRpc } from "../shared/board";

const exec = promisify(execFile);
const itemResult = z.object({ item: boardItem });
const plannedResult = itemResult.extend({ receipt_id: slug });
type Plan = (RpcOutput<typeof boardPreviewRpc>["recipients"][number] & { message: string })[];

const invalidExecutable = "machine.toml work_board.agent_kit must be an absolute path to an executable file.";
const configResult = z.object({ send: z.boolean().optional(), agent_kit: z.string().optional(), error: z.string().optional() });

// Bootstrap before discovering agent-kit. Use the runner's Python TOML parser and
// mirror config_dir() in tools/machine.py. Return only the two runtime settings.
const readMachineConfig = String.raw`
import json, os, sys
from pathlib import Path
if sys.version_info < (3, 11):
    sys.exit(78)
import tomllib
try:
    override = os.environ.get('AGENT_KIT_CONFIG_HOME')
    root = Path(override).expanduser() if override else Path(os.environ.get('XDG_CONFIG_HOME') or Path.home()/'.config')/'agent-kit'
    try:
        with (root/'machine.toml').open('rb') as stream:
            data = stream.read(262145)
    except FileNotFoundError:
        data = b''
    if len(data) > 262144:
        raise ValueError
    settings = tomllib.loads(data.decode('utf-8')).get('work_board', {})
    if not isinstance(settings, dict):
        result = {'error': 'machine.toml work_board must be a table.'}
    elif 'send' in settings and type(settings['send']) is not bool:
        result = {'error': 'machine.toml work_board.send must be a boolean.'}
    elif 'agent_kit' in settings and not isinstance(settings['agent_kit'], str):
        result = {'error': ${JSON.stringify(invalidExecutable)}}
    else:
        result = {key: settings[key] for key in ('send', 'agent_kit') if key in settings}
except (OSError, RuntimeError, ValueError):
    result = {'error': 'Could not read machine.toml. Check its permissions and TOML syntax.'}
print(json.dumps(result))
`;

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

function machineConfig(directories: string[]) {
  const candidates = new Set([
    process.env.AGENT_KIT_PYTHON ?? "",
    ...directories.map((directory) => join(directory, "python3")),
    "/opt/homebrew/bin/python3", "/usr/local/bin/python3",
  ].filter(isAbsolute));
  return runBoardProcess(async () => {
    for (const python of candidates) {
      try {
        const { stdout } = await exec(python, ["-I", "-B", "-c", readMachineConfig], {
          shell: false, timeout: 3_000, killSignal: "SIGKILL", maxBuffer: 512 * 1024,
        });
        return configResult.parse(JSON.parse(stdout));
      } catch (error) {
        const code = (error as NodeJS.ErrnoException).code as string | number | undefined;
        if (code === "ENOENT" || code === "EACCES" || code === "ENOTDIR" || code === 78) continue;
        throw new Error("Could not read work board settings from machine.toml.");
      }
    }
    throw new Error("Work board settings require Python 3.11+ on the daemon host.");
  });
}

async function executableFile(path: string) {
  if (!isAbsolute(path)) return false;
  try {
    if (!(await stat(path)).isFile()) return false;
    await access(path, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

export class BoardCli {
  constructor(private readonly executable: string, private readonly path: string) {}

  static async forRequest(legacySend?: boolean) {
    // Resolve before changing directories. Ignore relative PATH entries, even for nested CLI tools.
    const directories = (process.env.PATH ?? "").split(delimiter).filter(isAbsolute);
    const config = await machineConfig(directories);
    if (config.error) throw new Error(config.error);
    const path = directories.join(delimiter);
    if (config.agent_kit !== undefined && !await executableFile(config.agent_kit)) {
      throw new Error(invalidExecutable);
    }
    if (legacySend !== undefined && !(config.send ?? legacySend)) {
      throw new Error("Work board sending is disabled by the host operator.");
    }
    if (config.agent_kit !== undefined) return new BoardCli(config.agent_kit, path);
    for (const directory of directories) {
      const executable = join(directory, "agent-kit");
      if (await executableFile(executable)) return new BoardCli(executable, path);
    }
    throw new Error("Set machine.toml work_board.agent_kit or make agent-kit available on the Paseo daemon's PATH.");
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

  goals(cwd: string) {
    return this.run(cwd, ["goal", "list"], goalRepository, "Could not read the goals for this repository.");
  }

  goalsAll() {
    return this.run(homedir(), ["goal", "list", "--all"], z.object({ repositories: z.array(goalRepository) }),
      "Could not read work board goals.");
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

  mutate(cwd: string, action: RpcInput<typeof boardActionRpc>, plan: Plan, ownerName: string) {
    const guard = [
      "--repository-key", action.repositoryKey, "--if-updated-at", action.revision,
      "--payload-stdin",
    ];
    const failure = "The board action could not be confirmed. Refresh the deliverable to check its state. No messages were sent.";
    const { kind } = action;
    if (kind === "answer") {
      return this.run(
        cwd, [kind, action.deliverable, action.questionId, ...guard],
        plannedResult, failure, { text: action.text, by: ownerName, delivery_plan: plan },
      );
    }
    const args = [kind, action.deliverable, ...guard];
    return this.run(cwd, args, plannedResult, failure, { note: action.note, by: ownerName, delivery_plan: plan });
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
