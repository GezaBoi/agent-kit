import { execFile, spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { constants } from "node:fs";
import { access, realpath, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { delimiter, isAbsolute, join } from "node:path";
import { createInterface } from "node:readline";
import { promisify } from "node:util";
import { z } from "zod";
import { filePreviewResult } from "../shared/file-preview";
import { readFilePreview } from "./file-preview";
import { boardVersionsRpc } from "../shared/versions";
import { boardBusyMessage } from "../shared/board-diagnostics";
import type { RpcInput, RpcOutput } from "@getpaseo/plugin";
import {
  boardGoalReviewRpc, boardItem, boardRepository, boardShowResult, goalRepository, repositoryKey, slug,
  type boardActionRpc, type boardDiscussionRpc, type boardPreviewRpc, type boardQueueActionRpc,
} from "../shared/board";

import {
  allGoalListResultSchema, allListResultSchema, attentionResultSchema, boardReadErrorSchema, itemResultSchema,
} from "../shared/board.generated";

import { mirrorBindings, mirrorEvents, mirrorStatus, type MirrorEvent, type MirrorLink } from "../shared/mirror";

const exec = promisify(execFile);
function partialReadSchema<Schema extends z.ZodType>(repository: Schema) {
  return z.object({
    repositories: z.array(z.unknown()), repository_errors: z.array(boardReadErrorSchema).optional(),
  }).transform(({ repositories: raw, repository_errors }, ctx) => {
    const repositories: z.output<Schema>[] = [];
    const errors = [...repository_errors ?? []];
    for (const row of raw) {
      const parsed = repository.safeParse(row);
      if (parsed.success) {
        repositories.push(parsed.data);
        continue;
      }
      const identity = boardReadErrorSchema.pick({ repository_key: true }).safeParse(row);
      if (!identity.success) {
        ctx.issues.push({ code: "custom", message: "Invalid repository identity.", input: row });
        return z.NEVER;
      }
      errors.push(identity.data);
    }
    return { repositories, repository_errors: errors.length ? errors : undefined };
  });
}
const itemResult = itemResultSchema.extend({ item: boardItem });
const plannedResult = itemResult.extend({ receipt_id: slug });
type Plan = (RpcOutput<typeof boardPreviewRpc>["recipients"][number] & { message: string })[];
type CheckoutIdentity = {
  repositoryKey: string;
  checkoutRoot: string | null;
  isMainWorktree: boolean | null;
};
class UnsupportedListFlag extends Error {
  constructor(readonly rejected: string[]) { super("Unsupported Work Board list flag."); }
}
export class MirrorFeedbackWithdrawn extends Error {}

const invalidExecutable = "machine.toml work_board.agent_kit must be an absolute path to an executable file.";
const configResult = z.object({
  send: z.boolean().optional(), agent_kit: z.string().optional(), error: z.string().optional(), owner_timezone: z.unknown().optional(),
  merge_train_approver: z.unknown().optional(),
  file_roots: z.record(repositoryKey, z.array(z.string())).optional(),
});

// Bootstrap before discovering agent-kit. Use the runner's Python TOML parser and
// mirror config_dir() in tools/machine.py. Return only Work Board runtime settings.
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
        approver = settings.get('merge_train_approver')
        result['merge_train_approver'] = approver if isinstance(approver, str) else None
        roots = settings.get('file_roots', {})
        result['file_roots'] = {}
        if isinstance(roots, dict):
            for key, values in roots.items():
                if len(key) == 64 and all(char in '0123456789abcdef' for char in key) and isinstance(values, list):
                    result['file_roots'][key] = [value for value in values if isinstance(value, str)
                                                 and len(value) <= 4096 and '\0' not in value]
        zone = settings.get('owner_timezone', 'Europe/Berlin')
        result['owner_timezone'] = zone.strip() if isinstance(zone, str) else None
except (OSError, RuntimeError, ValueError):
    result = {'error': 'Could not read machine.toml. Check its permissions and TOML syntax.'}
print(json.dumps(result))
`;

// Approval policy comes only from the canonical checkout's regular overlay file.
// Read literal local origin config. Git URL rewrites and linked checkout overrides
// must not select a different GitHub repository for an owner review.
const readMergeTrainCheckout = String.raw`
import hashlib, json, os, stat, subprocess, sys
from pathlib import Path
if sys.version_info < (3, 11):
    sys.exit(78)
import tomllib

def git(cwd, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=cwd,
                                   env=env, stderr=subprocess.DEVNULL, timeout=2)

def common_dir(cwd):
    return Path(os.fsdecode(git(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir').removesuffix(b'\n'))).resolve()

def checkout():
    selected = os.getcwd()
    common = common_dir(selected)
    first = git(selected, 'worktree', 'list', '--porcelain', '-z').partition(b'\0')[0]
    if not first.startswith(b'worktree '):
        return None
    cwd = Path(os.fsdecode(first.removeprefix(b'worktree '))).resolve()
    if common_dir(cwd) != common:
        return None
    root = os.fsdecode(git(cwd, 'rev-parse', '--show-toplevel').removesuffix(b'\n'))
    if Path(root).resolve() != cwd:
        return None
    with os.fdopen(os.open(cwd/'agent-kit.toml', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        data = stream.read(262145)
    if len(data) > 262144:
        return None
    settings = tomllib.loads(data.decode('utf-8')).get('merge_train')
    if not isinstance(settings, dict) or settings.get('enabled') is not True:
        return None
    origin = git(cwd, 'config', '--local', '--no-includes', '--null', '--get-all', 'remote.origin.url')
    return {'cwd': str(cwd), 'repositoryKey': hashlib.sha256(os.fsencode(common)).hexdigest(),
            'origin': origin.removesuffix(b'\0').decode('utf-8'),
            'settings': {key: settings.get(key, []) for key in ('branch_prefixes', 'authors', 'approvers')}}

try:
    print(json.dumps(checkout()))
except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
    print('null')
`;

const checkoutResult = z.object({
  cwd: z.string(), repositoryKey, origin: z.string(), settings: z.unknown(),
}).nullable();

const maxQueued = 32;
const queueTimeout = { read: 10_000, write: 5_000 };
const stdinLimit = 64 * 1024;
const relayFrameLimit = 256 * 1024;

function busy() {
  return new Error(boardBusyMessage);
}

function processGate(maxRunning: number, defaultKind: keyof typeof queueTimeout = "write") {
  let running = 0;
  const queue: (() => void)[] = [];

  return async function run<T>(operation: () => Promise<T>, kind = defaultKind): Promise<T> {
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
        }, queueTimeout[kind]);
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
  };
}

export const runBoardProcess = processGate(4);
// Catalog routing should not hold the slots needed by scoped board reads.
const gitConcurrency = 12;
const runGitProcess = processGate(gitConcurrency, "read");

const readCommands = [
  ["versions"],
  ["board", "identity"],
  ["board", "list"],
  ["board", "show"],
  ["board", "goal", "list"],
  ["board", "server", "status"],
  ["board", "server", "internal", "scan"],
  ["board", "server", "internal", "events"],
  ["board", "server", "internal", "receipt"],
];

function readHostPython<Schema extends z.ZodType>(
  directories: string[], script: string, schema: Schema, failure: string, cwd?: string, payload?: object,
) {
  const candidates = new Set([
    process.env.AGENT_KIT_PYTHON ?? "",
    ...directories.map((directory) => join(directory, "python3")),
  ].filter(isAbsolute));
  return runBoardProcess(async () => {
    for (const python of candidates) {
      try {
        const result = exec(python, ["-I", "-B", "-c", script], {
          cwd, env: { ...process.env, PATH: directories.join(delimiter) },
          shell: false, timeout: cwd ? 8_000 : 3_000, killSignal: "SIGKILL", maxBuffer: payload ? 6 * 1024 * 1024 : 512 * 1024,
        });
        if (payload) {
          result.child.stdin?.on("error", () => {});
          result.child.stdin?.end(JSON.stringify(payload));
        }
        const { stdout } = await result;
        return schema.parse(JSON.parse(stdout)) as z.output<Schema>;
      } catch (error) {
        const code = (error as NodeJS.ErrnoException).code as string | number | undefined;
        if (code === "ENOENT" || code === "EACCES" || code === "ENOTDIR" || code === 78) continue;
        throw new Error(failure);
      }
    }
    throw new Error("Work board settings require Python 3.11+ on the daemon host.");
  }, "read");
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

async function gitForCheckoutReads(env: NodeJS.ProcessEnv, path: string) {
  if (process.platform !== "darwin") return "git";
  for (const directory of path.split(delimiter)) {
    const candidate = join(directory, "git");
    if (!await executableFile(candidate)) continue;
    if (candidate === "/usr/bin/git") {
      try {
        // Resolve Apple's launcher once for the batch. Keep any earlier Git on PATH.
        const { stdout } = await runGitProcess(() => exec("/usr/bin/xcrun", ["--find", "git"], {
          env, timeout: 3_000, killSignal: "SIGKILL",
        }));
        const resolved = stdout.trimEnd();
        if (await executableFile(resolved)) return resolved;
      } catch {
        // Let the launcher handle tool selection if xcrun cannot resolve it here.
      }
    }
    break;
  }
  return "git";
}

export class BoardCli {
  constructor(
    private readonly executable: string,
    readonly path: string,
    readonly ownerTimezone: string | null = null,
    readonly mergeTrainApprover: unknown = null,
    readonly fileRoots: Record<string, string[]> = {},
  ) {}

  static async forRequest(legacySend?: boolean) {
    // Resolve before changing directories. Ignore relative PATH entries, even for nested CLI tools.
    const directories = (process.env.PATH ?? "").split(delimiter).filter(isAbsolute);
    const config = await readHostPython(directories, readMachineConfig, configResult, "Could not read work board settings from machine.toml.");
    if (config.error) throw new Error(config.error);
    const path = directories.join(delimiter);
    if (config.agent_kit !== undefined && !await executableFile(config.agent_kit)) {
      throw new Error(invalidExecutable);
    }
    if (legacySend !== undefined && !(config.send ?? legacySend)) {
      throw new Error("Work board sending is disabled by the host operator.");
    }
    let ownerTimezone: string | null = null;
    if (typeof config.owner_timezone === "string" && config.owner_timezone) {
      try {
        new Intl.DateTimeFormat("en", { timeZone: config.owner_timezone });
        ownerTimezone = config.owner_timezone;
      } catch {
        // Keep the board readable if the daily tally cannot use the configured zone.
      }
    }
    if (config.agent_kit !== undefined) return new BoardCli(config.agent_kit, path, ownerTimezone, config.merge_train_approver, config.file_roots);
    for (const directory of directories) {
      const executable = join(directory, "agent-kit");
      if (await executableFile(executable)) return new BoardCli(executable, path, ownerTimezone, config.merge_train_approver, config.file_roots);
    }
    throw new Error("Set machine.toml work_board.agent_kit or make agent-kit available on the Paseo daemon's PATH.");
  }

  private run<Schema extends z.ZodType>(
    cwd: string,
    args: string[],
    schema: Schema,
    failure: string,
    payload?: object,
    fallbackFlags: string[] = [],
  ): Promise<z.output<Schema>> {
    return this.runJson(cwd, ["board", ...args, "--json"], schema, failure, payload, fallbackFlags);
  }

  private async runJson<Schema extends z.ZodType>(
    cwd: string,
    args: string[],
    schema: Schema,
    failure: string,
    payload?: object,
    fallbackFlags: string[] = [],
  ): Promise<z.output<Schema>> {
    if (!isAbsolute(cwd)) throw new Error("Paseo did not provide an absolute repository directory.");
    const read = readCommands.some((command) => command.every((arg, index) => arg === args[index]));
    return runBoardProcess(async () => {
      try {
        const input = payload ? JSON.stringify(payload) : undefined;
        if (input !== undefined && Buffer.byteLength(input, "utf8") > stdinLimit) throw new Error(failure);
        const result = exec(this.executable, args, {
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
      } catch (error) {
        const rejected = error as { code?: unknown; stderr?: unknown };
        if (rejected.code === 3 && args[0] === "board" &&
            (args[1] === "answer" || (args[1] === "server" && args[3] === "resend"))) {
          throw new MirrorFeedbackWithdrawn("The mock-up feedback was withdrawn.");
        }
        if (fallbackFlags.length && rejected.code === 2 && typeof rejected.stderr === "string") {
          const line = rejected.stderr.trimEnd().split("\n").at(-1);
          const prefix = "agent-kit board: error: unrecognized arguments: ";
          const flags = line?.startsWith(prefix) ? line.slice(prefix.length).split(" ") : [];
          const unsupported = fallbackFlags.filter((flag) => flags.includes(flag));
          if (unsupported.length) throw new UnsupportedListFlag(unsupported);
        }
        // CLI errors can contain private paths or input.
        throw new Error(failure);
      }
    }, read ? "read" : "write");
  }

  mirrorBindings() {
    return this.run(homedir(), ["server", "internal", "scan"], mirrorBindings, "Could not read Work Board mirror bindings.");
  }

  mirrorStatus(cwd: string) {
    return this.run(cwd, ["server", "status"], mirrorStatus, "Could not read the Work Board mirror status.");
  }

  mirrorPush(cwd: string, disclosure?: string) {
    const action = disclosure ? ["approve", "--disclosure", disclosure] : ["push"];
    return this.run(cwd, ["server", "internal", ...action], mirrorStatus, "Could not update the Work Board mirror.");
  }

  mirrorEvents(link: MirrorLink) {
    return this.run(link.checkout, ["server", "internal", "events", "--source", link.source,
      "--generation", link.generation], mirrorEvents, "Could not read Work Board answer events.");
  }

  acknowledgeMirrorEvent(link: MirrorLink, event: MirrorEvent) {
    return this.run(link.checkout, ["server", "internal", "ack", "--source", link.source,
      "--generation", link.generation, "--reference", event.reference, "--sequence", String(event.sequence)],
    z.object({ cursor: z.number().int().nonnegative() }), "Could not acknowledge the Work Board answer.");
  }

  async deliverMirrorEvent(link: MirrorLink, event: MirrorEvent,
    request: { durable: boolean; daemon: string; plan: Plan[number] | null; revision: string | null },
    send: (recipient: { agentId: string; workspaceId: string; message: string }, id?: string) =>
      Promise<"accepted" | "unconfirmed" | "not_sent">,
  ) {
    const child = spawn(this.executable, ["board", "server", "internal", "delivery-session", "--source", link.source,
      "--generation", link.generation, "--reference", event.reference, "--sequence", String(event.sequence)], {
      cwd: link.checkout,
      env: { ...process.env, PATH: this.path, PYTHONDONTWRITEBYTECODE: "1" },
      stdio: ["pipe", "pipe", "ignore"],
    });
    const lines = createInterface({ input: child.stdout });
    const frames = lines[Symbol.asyncIterator]();
    const exit = new Promise<number | null>(resolve => {
      child.once("close", resolve);
      child.once("error", () => { lines.close(); resolve(null); });
    });
    child.stdin.on("error", () => lines.close());
    const reserve = z.discriminatedUnion("reserved", [
      z.object({ reserved: z.literal(false) }),
      z.object({ reserved: z.literal(true), attempt: z.string(), messageId: z.string().nullable(),
        recipient: z.object({ agentId: z.string(), workspaceId: z.string(), message: z.string() }) }),
    ]);
    const failure = "Could not write the bound Work Board delivery receipt.";
    async function readFrame<Schema extends z.ZodType>(schema: Schema) {
      const frame = await frames.next();
      if (frame.done || Buffer.byteLength(frame.value) + 1 > relayFrameLimit) throw new Error(failure);
      return schema.parse(JSON.parse(frame.value));
    }
    try {
      const payload = JSON.stringify({ ...request, event }) + "\n";
      if (Buffer.byteLength(payload) > relayFrameLimit) throw new Error(failure);
      child.stdin.write(payload);
      const reservation = await readFrame(reserve);
      if (reservation.reserved) {
        const outcome = await send(reservation.recipient, reservation.messageId ?? undefined);
        child.stdin.end(JSON.stringify({ attempt: reservation.attempt, outcome }) + "\n");
        const result = await readFrame(z.object({ terminal: z.boolean() }));
        if (!result.terminal) throw new Error("The Work Board delivery has no verified terminal receipt.");
      } else child.stdin.end();
      if (await exit !== 0) throw new Error(failure);
    } finally {
      child.stdin.destroy();
      lines.close();
      await exit;
    }
  }

  mirrorTransport(origin: string, links: readonly MirrorLink[], onReady: () => void, wake: (keys: string[]) => void) {
    const args = links.flatMap(({ key }) => ["--repository", key]);
    const child = spawn(this.executable, ["board", "server", "internal", "stream", "--origin", origin, ...args], {
      env: { ...process.env, PATH: this.path, PYTHONDONTWRITEBYTECODE: "1" },
      stdio: ["ignore", "pipe", "ignore"],
    });
    const lines = createInterface({ input: child.stdout });
    const frame = z.union([z.object({ ready: z.literal(true) }), z.object({ wake: z.array(repositoryKey).max(50) })]);
    lines.on("line", line => {
      try {
        const value = frame.parse(JSON.parse(line));
        if ("ready" in value) onReady();
        else wake(value.wake);
      } catch {
        child.kill();
      }
    });
    return {
      close: () => { child.kill(); },
      closed: new Promise<void>(resolve => {
        child.once("close", () => { lines.close(); resolve(); });
        child.once("error", () => { lines.close(); resolve(); });
      }),
    };
  }

  versions() {
    return this.runJson(homedir(), ["versions", "--json"], boardVersionsRpc.output,
      "Could not read the local kit versions.");
  }

  private async globalRead<Schema extends z.ZodType>(
    args: string[], schema: Schema, failure: string, allowPartial: boolean, fallbackFlag?: string,
  ): Promise<z.output<Schema>> {
    const fallbacks = fallbackFlag ? [fallbackFlag] : [];
    if (allowPartial) {
      const partial = "--allow-partial";
      try {
        return await this.run(homedir(), [...args, partial], schema, failure, undefined, [partial, ...fallbacks]);
      } catch (error) {
        if (!(error instanceof UnsupportedListFlag) || !error.rejected.includes(partial)) throw error;
      }
    }
    return this.run(homedir(), args, schema, failure, undefined, fallbacks);
  }

  async listAll(deliverable?: string, queue = false, allowPartial = false) {
    const args = ["list", "--all", ...deliverableFilter(deliverable)];
    const schema = allowPartial ? partialReadSchema(boardRepository)
      : allListResultSchema.extend({ repositories: z.array(boardRepository) });
    const failure = "Could not read the work board.";
    if (queue) {
      try {
        return await this.globalRead([...args, "--queue"], schema, failure, allowPartial, "--queue");
      } catch (error) {
        if (!(error instanceof UnsupportedListFlag)) throw error;
      }
    }
    return this.globalRead(args, schema, failure, allowPartial);
  }

  async attentionCounts() {
    const args = ["list", "--all", "--attention-counts"];
    const checkIns = "--include-outside-check-ins";
    const failure = "Could not read Work Board attention counts.";
    try {
      return await this.globalRead([...args, checkIns], attentionResultSchema, failure, true, checkIns);
    } catch (error) {
      if (!(error instanceof UnsupportedListFlag)) throw error;
    }
    return this.globalRead(args, attentionResultSchema, failure, true);
  }

  list(cwd: string, deliverable?: string) {
    return this.run(cwd, ["list", ...deliverableFilter(deliverable)], boardRepository,
      "Could not read the work board for this repository.");
  }

  goals(cwd: string) {
    return this.run(cwd, ["goal", "list"], goalRepository, "Could not read the goals for this repository.");
  }

  reviewGoal(cwd: string, input: RpcInput<typeof boardGoalReviewRpc>) {
    const args = ["goal", "review-action", input.goalId, "--review-action", input.kind,
      "--repository-key", input.repositoryKey, "--if-revision", input.revision, "--if-state-at", input.stateAt];
    const payload = input.kind === "reopen" ? { reason: input.reason } : undefined;
    if (payload) args.push("--payload-stdin");
    return this.run(cwd, args, boardGoalReviewRpc.output,
      "The goal review could not be recorded. Refresh Work Board and try again.", payload);
  }

  goalsAll(allowPartial = false) {
    return this.globalRead(["goal", "list", "--all"],
      allowPartial ? partialReadSchema(goalRepository)
        : allGoalListResultSchema.extend({ repositories: z.array(goalRepository) }),
      "Could not read work board goals.", allowPartial);
  }

  show(cwd: string, deliverable: string, nextFinding?: true) {
    return this.run(cwd, ["show", deliverable, ...(nextFinding ? ["--next-finding"] : [])],
      boardShowResult, "Could not read this deliverable.");
  }

  async filePreview(cwd: string, input: { repositoryKey: string; path: string; compatibleImages?: boolean }) {
    const failure = "This file is unavailable for Work Board preview.";
    const preview = await readHostPython(this.path.split(delimiter).filter(isAbsolute), readFilePreview,
      filePreviewResult.nullable(), failure, cwd, { repositoryKey: input.repositoryKey, path: input.path, compatibleImages: input.compatibleImages,
        extraRoots: this.fileRoots[input.repositoryKey] ?? [] });
    if (!preview) throw new Error(failure);
    return preview;
  }

  mergeTrainCheckout(cwd: string) {
    return readHostPython(this.path.split(delimiter).filter(isAbsolute), readMergeTrainCheckout, checkoutResult,
      "Could not read merge train policy from the canonical checkout.", cwd);
  }

  async identities(paths: string[], { requireCheckoutRoot = false } = {}) {
    const checked = await this.checkoutIdentities(paths);
    return new Map([...checked].map(([cwd, identity]) => [
      cwd, identity && (!requireCheckoutRoot || identity.checkoutRoot) ? identity.repositoryKey : null,
    ]));
  }

  async checkoutIdentities(paths: string[], projectRoots?: ReadonlySet<string>) {
    const args = ["rev-parse", "--is-inside-work-tree", "--path-format=absolute", "--show-cdup", "--git-common-dir"];
    const checked = new Map<string, CheckoutIdentity | null>();
    const pending = paths.filter(isAbsolute).values();
    if (!paths.length) return checked;
    const env: NodeJS.ProcessEnv = { ...process.env, PATH: this.path };
    for (const name of ["GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES"]) {
      delete env[name];
    }
    const git = await gitForCheckoutReads(env, this.path);

    const read = async () => {
      for (const cwd of pending) {
        const key = await runGitProcess(async () => {
          try {
            const { stdout } = await exec(git, args, { cwd, env, encoding: "buffer", timeout: 3_000, killSignal: "SIGKILL" });
            const separator = stdout.indexOf(10);
            if (separator < 0 || stdout.subarray(0, separator).toString() !== "true") return null;
            const cdupEnd = stdout.indexOf(10, separator + 1);
            if (cdupEnd < 0) return null;
            // Git emits an empty cdup line at the checkout root, including for filesystem aliases.
            const atCheckoutRoot = cdupEnd === separator + 1;
            const checkoutRoot = atCheckoutRoot ? await realpath(cwd).catch(() => null) : null;
            const commonPath = stdout.subarray(cdupEnd + 1, -1);
            // Match the board store's existing key derivation, including its trailing LF trim.
            let end = commonPath.length;
            while (end > 0 && commonPath[end - 1] === 10) end--;
            const common = await realpath(commonPath.subarray(0, end), { encoding: "buffer" });
            const repositoryKey = createHash("sha256").update(common).digest("hex");
            let isMainWorktree: boolean | null = false;
            if (atCheckoutRoot && projectRoots?.has(cwd)) {
              if (!checkoutRoot) return { repositoryKey, checkoutRoot, isMainWorktree: null };
              // Read separately so newlines in either path cannot split the two values.
              isMainWorktree = await exec(git, ["rev-parse", "--absolute-git-dir"], {
                cwd, env, encoding: "buffer", timeout: 3_000, killSignal: "SIGKILL",
              }).then(async ({ stdout }) => {
                const gitDir = await realpath(stdout.subarray(0, -1), { encoding: "buffer" });
                const gitCommonDir = end === commonPath.length ? common : await realpath(commonPath, { encoding: "buffer" });
                return gitDir.equals(gitCommonDir);
              }).catch(() => null);
            }
            return { repositoryKey, checkoutRoot, isMainWorktree };
          } catch {
            return null;
          }
        });
        checked.set(cwd, key);
      }
    };
    await Promise.all(Array.from({ length: Math.min(gitConcurrency, paths.length) }, read));
    return checked;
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

  mutate(cwd: string, action: RpcInput<typeof boardActionRpc>, plan: Plan, ownerName: string,
    remote?: { event: string; source: string; actor: string; version: string;
      source_person: string; authority: "project_owner" | "source_holder"; consent_revision: number },
    feedback?: MirrorEvent["feedback"]) {
    const guard = [
      "--repository-key", action.repositoryKey, "--if-updated-at", action.revision,
      "--payload-stdin",
    ];
    const failure = "The board action could not be confirmed. Refresh the deliverable to check its state. No messages were sent.";
    const { kind } = action;
    if (kind === "answer") {
      return this.run(
        cwd, [kind, action.deliverable, action.questionId, ...guard],
        plannedResult, failure, { text: action.text || undefined, note: action.note, by: ownerName, other: action.other,
          delivery_plan: plan, remote, feedback },
      );
    }
    const args = [kind, action.deliverable, ...guard];
    return this.run(cwd, args, plannedResult, failure, { note: action.note, by: ownerName, delivery_plan: plan });
  }

  discuss(cwd: string, action: RpcInput<typeof boardDiscussionRpc>, plan: Plan, ownerName: string) {
    const subject = "questionId" in action ? [action.questionId] : ["--if-owner-wait-since", action.waitSince];
    return this.run(cwd, ["discuss", action.deliverable, ...subject,
      "--repository-key", action.repositoryKey, "--if-updated-at", action.revision, "--payload-stdin"],
    plannedResult, "Could not record the discussion. Refresh the board and check the request.",
    { by: ownerName, delivery_plan: plan });
  }

  queueAction(cwd: string, action: RpcInput<typeof boardQueueActionRpc>) {
    const guard = ["--repository-key", action.repositoryKey, "--if-updated-at", action.revision];
    if (action.kind === "outside-check-in") {
      return this.run(cwd, ["outside-check-in", action.deliverable, ...guard, "--if-check-in-at", action.checkInAt,
        ...(action.questionId ? ["--question", action.questionId] : []), ...(action.later ? ["--later"] : [])],
      itemResult, "Could not update the outside check-in. Refresh Queue and check the card.");
    }
    const target = action.kind === "defer-question" ? ["--question", action.questionId]
      : ["--if-owner-wait-since", action.waitSince];
    const args = action.kind === "done" ? ["done"] : ["defer", "--not-before", action.notBefore];
    return this.run(cwd, [...args, action.deliverable, ...guard, ...target], itemResult, action.kind === "done"
      ? "Could not mark the wait done. Refresh Queue and check the card."
      : "Could not schedule this card. Check that the time is valid and in the future in the project’s owner time zone, then refresh Queue.");
  }

  recordDelivery(cwd: string, action: Pick<RpcInput<typeof boardActionRpc>, "deliverable" | "repositoryKey">, receipt: string, agentId: string,
    status: "accepted" | "unconfirmed" | "not_sent") {
    return this.run(cwd, ["delivery", action.deliverable, receipt, "--payload-stdin",
      "--repository-key", action.repositoryKey], itemResult,
    "The board action was saved. Check the refreshed board for unconfirmed deliveries.",
    { agent_id: agentId, outcome: status });
  }
}

function deliverableFilter(deliverable?: string) {
  return deliverable ? ["--deliverable", deliverable] : [];
}
