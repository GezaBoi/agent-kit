import { existsSync, watch, type FSWatcher } from "node:fs";
import { dirname } from "node:path";
import type { PluginServerContext } from "@getpaseo/plugin/server";
import { mirrorApproveRpc, mirrorStatusRpc, type MirrorLink } from "../shared/mirror";
import { BoardCli } from "./cli";
import { mirrorEventSessions } from "./mirror-events";
import { receiveMirrorAnswer } from "./handlers";
import type { connectLocalDaemon } from "./local-daemon";
import { verifiedLocations } from "./scope";

type Timer = ReturnType<typeof setTimeout>;
type Project = { link: MirrorLink; running: boolean; changed: boolean; retry: number; timer?: Timer };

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
  const projects = new Map<string, Project>();
  const watchers = new Map<string, FSWatcher>();

  function schedule(project: Project, delay = 400) {
    if (stopped) return;
    if (project.running) {
      project.changed = true;
      return;
    }
    clearTimeout(project.timer);
    project.timer = setTimeout(() => { void publish(project); }, delay).unref();
  }

  async function publish(project: Project) {
    project.timer = undefined;
    project.running = true;
    project.changed = false;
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
    if (project.changed) schedule(project);
    else if (retry) {
      const ceiling = Math.min(120_000, 2_000 * 2 ** Math.min(project.retry++, 6));
      schedule(project, ceiling * (0.75 + Math.random() * 0.25));
    } else project.retry = 0;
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
        for (const project of projects.values()) schedule(project);
      } else if (file.endsWith(".json")) {
        const project = projects.get(file.slice(0, -5));
        if (project) schedule(project);
      }
    });
    watcher.on("error", () => {
      watcher.close();
      watchers.delete(key);
      if (type === "boards") {
        for (const project of projects.values()) schedule(project, 1_000);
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
        const previous = projects.get(link.key);
        if (previous && previous.link.checkout === link.checkout && previous.link.origin === link.origin &&
          previous.link.source === link.source) continue;
        if (previous) clearTimeout(previous.timer);
        const project = { link, running: false, changed: false, retry: 0 };
        projects.set(link.key, project);
        schedule(project);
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
    for (const project of projects.values()) clearTimeout(project.timer);
    for (const watcher of watchers.values()) watcher.close();
  };
}

export function registerMirrorSync(server: Pick<PluginServerContext, "handle">,
  connectDaemon?: typeof connectLocalDaemon) {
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
  const events = mirrorEventSessions(() => BoardCli.forRequest(), (link, event, holder, cli) =>
    receiveMirrorAnswer(link, event, holder, cli, connectDaemon));
  const sync = startMirrorSync(
    async () => (await BoardCli.forRequest()).mirrorBindings(),
    async ({ checkout }) => (await BoardCli.forRequest()).mirrorPush(checkout),
    links => events.reconcile(links),
  );
  return () => { sync(); events.close(); };
}
