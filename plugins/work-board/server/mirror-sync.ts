import { existsSync, lstatSync, watch, type FSWatcher } from "node:fs";
import { dirname, join } from "node:path";
import type { PluginServerContext } from "@getpaseo/plugin/server";
import { mirrorApproveRpc, mirrorStatusRpc, type MirrorLink } from "../shared/mirror";
import { BoardCli } from "./cli";
import { mirrorEventSessions } from "./mirror-events";
import { receiveMirrorAnswer } from "./handlers";
import { verifiedLocations } from "./scope";

type Timer = ReturnType<typeof setTimeout>;
type Project = {
  link: MirrorLink;
  board: string;
  revision?: string | null;
  running: boolean;
  retry: number;
  timer?: Timer;
};

// A cheap metadata check bounds macOS watch misses without polling the CLI or server.
const revisionCheckMs = 3_000;

function boardRevision(path: string) {
  try {
    const stat = lstatSync(path, { bigint: true, throwIfNoEntry: false });
    // Atomic replacements change the inode even if the file size is unchanged.
    return stat ? `${stat.dev}:${stat.ino}:${stat.size}:${stat.mtimeNs}:${stat.ctimeNs}` : null;
  } catch {
    // Try again after a transient stat failure without treating it as a removal.
    return undefined;
  }
}

function nearestDirectory(directory: string) {
  while (!existsSync(directory) && directory !== dirname(directory)) directory = dirname(directory);
  return directory;
}

export function startMirrorSync(
  scan: () => ReturnType<BoardCli["mirrorBindings"]>,
  upload: (link: MirrorLink) => ReturnType<BoardCli["mirrorPush"]>,
  observeBindings: (links: readonly MirrorLink[]) => void = () => {},
) {
  let stopped = false;
  let scanning = false;
  let scanTimer: Timer | undefined;
  let revisionTimer: ReturnType<typeof setInterval> | undefined;
  const projects = new Map<string, Project>();
  const watchers = new Map<string, FSWatcher>();

  function schedule(project: Project, delay = 400) {
    if (stopped) return;
    clearTimeout(project.timer);
    project.timer = setTimeout(() => { void publish(project); }, delay).unref();
  }

  function checkRevision(project: Project, delay = 400) {
    // A running upload checks for later revisions on completion. An offline
    // retry keeps its deadline and reads the latest revision when it runs.
    if (stopped || project.running || project.retry) return;
    const revision = boardRevision(project.board);
    if (revision === undefined || revision === project.revision) return;
    project.revision = revision;
    schedule(project, delay);
  }

  async function publish(project: Project) {
    project.timer = undefined;
    project.running = true;
    const revision = boardRevision(project.board);
    if (revision !== undefined) project.revision = revision;
    let retry = false;
    try {
      const status = await upload(project.link);
      retry = status.linked && status.reason === "offline";
    } catch {
      retry = true;
    } finally {
      project.running = false;
    }
    if (stopped || projects.get(project.link.key) !== project) return;
    if (retry) {
      const ceiling = Math.min(120_000, 2_000 * 2 ** Math.min(project.retry++, 6));
      schedule(project, ceiling * (0.75 + Math.random() * 0.25));
    } else {
      project.retry = 0;
      // The CLI owns disclosure and pause decisions. Check only for a newer
      // revision here, leaving the revision just attempted alone.
      checkRevision(project);
    }
  }

  function rescan(delay = 250) {
    if (stopped) return;
    clearTimeout(scanTimer);
    scanTimer = setTimeout(() => { void reconcile(); }, delay).unref();
  }

  function listen(directory: string, type: "boards" | "bindings") {
    const target = nearestDirectory(directory);
    if (watchers.has(type + target)) return;
    const key = type + target;
    const watcher = watch(target, { persistent: false }, (_event, file) => {
      if (target !== directory || type === "bindings" || !file) {
        rescan();
        if (type !== "boards" || target !== directory) return;
      }
      if (!file) {
        for (const project of projects.values()) checkRevision(project);
      } else if (file.endsWith(".json")) {
        const project = projects.get(file.slice(0, -5));
        if (project) checkRevision(project);
      }
    });
    watcher.on("error", () => {
      watcher.close();
      watchers.delete(key);
      if (type === "boards") {
        for (const project of projects.values()) checkRevision(project, 1_000);
      }
      rescan(1_000);
    });
    for (const [other, previous] of watchers) {
      if (other.startsWith(type)) {
        previous.close();
        watchers.delete(other);
      }
    }
    watchers.set(key, watcher);
  }

  async function reconcile() {
    if (scanning) {
      rescan();
      return;
    }
    scanning = true;
    try {
      const state = await scan();
      if (stopped) return;
      listen(state.boards, "boards");
      listen(state.bindings, "bindings");
      const active = new Set(state.links.map(({ key }) => key));
      for (const [key, project] of projects) {
        if (active.has(key)) continue;
        clearTimeout(project.timer);
        projects.delete(key);
      }
      for (const link of state.links) {
        const board = join(state.boards, link.file);
        const previous = projects.get(link.key);
        if (previous && previous.board === board && previous.link.checkout === link.checkout &&
          previous.link.origin === link.origin && previous.link.source === link.source) continue;
        if (previous) clearTimeout(previous.timer);
        const project = { link, board, running: false, retry: 0 };
        projects.set(link.key, project);
        schedule(project);
      }
      if (projects.size && !revisionTimer) {
        revisionTimer = setInterval(() => {
          for (const project of projects.values()) checkRevision(project);
        }, revisionCheckMs).unref();
      } else if (!projects.size) {
        clearInterval(revisionTimer);
        revisionTimer = undefined;
      }
      observeBindings(state.links);
    } catch {
      rescan(5_000);
    } finally {
      scanning = false;
    }
  }

  rescan(0);
  return () => {
    stopped = true;
    clearTimeout(scanTimer);
    clearInterval(revisionTimer);
    for (const project of projects.values()) clearTimeout(project.timer);
    for (const watcher of watchers.values()) watcher.close();
  };
}

export function registerMirrorSync(server: Pick<PluginServerContext, "handle">) {
  const legacySend = process.env.AGENT_KIT_WORK_BOARD_SEND === "true";
  server.handle(mirrorStatusRpc, async ({ repositoryKey }, { paseo }) => {
    const cli = await BoardCli.forRequest();
    const location = (await verifiedLocations(paseo, cli, new Set([repositoryKey]))).get(repositoryKey);
    return location ? cli.mirrorStatus(location.cwd) : { linked: false as const };
  });
  server.handle(mirrorApproveRpc, async ({ repositoryKey, disclosure }, { paseo }) => {
    const cli = await BoardCli.forRequest(legacySend);
    const location = (await verifiedLocations(paseo, cli, new Set([repositoryKey]))).get(repositoryKey);
    if (!location) throw new Error("Open the Work Board from the intended repository.");
    return cli.mirrorPush(location.cwd, disclosure);
  });
  const events = mirrorEventSessions(() => BoardCli.forRequest(), receiveMirrorAnswer);
  const sync = startMirrorSync(
    async () => (await BoardCli.forRequest()).mirrorBindings(),
    async ({ checkout }) => (await BoardCli.forRequest()).mirrorPush(checkout),
    links => events.reconcile(links),
  );
  return () => { sync(); events.close(); };
}
