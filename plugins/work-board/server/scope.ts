import type { PluginHandlerContext } from "@getpaseo/plugin/server";
import type { BoardScope } from "../shared/board";
import { collectPages } from "../shared/pages";
import type { BoardCli } from "./cli";

export type Daemon = Pick<PluginHandlerContext["paseo"], "agents" | "workspaces" | "projects">;

export type Location = { projectId: string; cwd: string };

export async function projects(paseo: Daemon) {
  try {
    return (await paseo.projects.list()).projects.filter((project) => project.projectKind === "git");
  } catch {
    throw new Error("Could not read the Paseo project catalog.");
  }
}

export async function workspace(paseo: Daemon, id: string) {
  try {
    const row = await paseo.workspaces.ref(id).refresh();
    return row?.id === id && row.projectKind === "git" && !row.archivingAt ? row : null;
  } catch {
    throw new Error("Could not verify the Paseo workspace.");
  }
}

async function gitWorkspaceCheckouts(paseo: Daemon) {
  const workspaces = await collectPages((cursor) => paseo.workspaces.list({ page: { limit: 100, cursor } }));
  return workspaces.flatMap((row) => row.projectKind === "git" && !row.archivingAt && row.workspaceDirectory
    ? [{ workspaceId: row.id, projectId: row.projectId, cwd: row.workspaceDirectory }]
    : []);
}

export async function verifiedWorkspaceRepositories(paseo: Daemon, cli: BoardCli) {
  const workspaces = await gitWorkspaceCheckouts(paseo);
  const paths = [...new Set(workspaces.map(({ cwd }) => cwd))];
  return workspaceRepositories(workspaces, await cli.checkoutIdentities(paths));
}

function workspaceRepositories(
  workspaces: Awaited<ReturnType<typeof gitWorkspaceCheckouts>>,
  checked: Awaited<ReturnType<BoardCli["checkoutIdentities"]>>,
) {
  return workspaces.flatMap(({ workspaceId, cwd }) => {
    const identity = checked.get(cwd);
    return identity?.checkoutRoot ? [{ workspaceId, repositoryKey: identity.repositoryKey, cwd: identity.checkoutRoot }] : [];
  });
}

export async function verifiedLocations(paseo: Daemon, cli: BoardCli, keys: Set<string>) {
  return (await verifiedBoardDirectory(paseo, cli, keys)).locations;
}

export async function verifiedBoardDirectory(paseo: Daemon, cli: BoardCli, keys: Set<string>, includeWorkspaces = false) {
  const locations = new Map<string, Map<string, Location>>();
  if (!keys.size) return { locations, workspaces: [] };
  const [directory, workspaces] = await Promise.all([
    projects(paseo),
    gitWorkspaceCheckouts(paseo),
  ]);
  const candidates = new Map<string, Set<string>>();
  for (const project of directory) {
    candidates.set(project.projectId, new Set([project.projectRootPath]));
  }
  for (const { projectId, cwd } of workspaces) {
    candidates.get(projectId)?.add(cwd);
  }
  const checkouts = new Set(includeWorkspaces ? workspaces.map(({ cwd }) => cwd) : []);
  for (const paths of candidates.values()) {
    for (const cwd of paths) checkouts.add(cwd);
  }
  const checked = await cli.checkoutIdentities([...checkouts]);
  for (const [projectId, paths] of candidates) {
    for (const cwd of paths) {
      const key = checked.get(cwd)?.repositoryKey;
      if (!key || !keys.has(key)) continue;
      const matches = locations.get(key) ?? new Map<string, Location>();
      if (!matches.has(projectId)) matches.set(projectId, { cwd, projectId });
      locations.set(key, matches);
    }
  }
  return { locations, workspaces: includeWorkspaces ? workspaceRepositories(workspaces, checked) : [] };
}

export async function resolveScope(paseo: Daemon, scope: Exclude<BoardScope, { kind: "global" }>): Promise<Location> {
  if (scope.kind === "workspace") {
    const row = await workspace(paseo, scope.workspaceId);
    if (!row?.workspaceDirectory) throw new Error("A registered Git workspace is required.");
    return { projectId: row.projectId, cwd: row.workspaceDirectory };
  }
  const row = (await projects(paseo)).find((candidate) => candidate.projectId === scope.projectId);
  if (!row) throw new Error("A registered Git project is required.");
  return { projectId: row.projectId, cwd: row.projectRootPath };
}
