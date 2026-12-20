import { basename } from "node:path";
import type { PluginHandlerContext } from "@getpaseo/plugin/server";
import type { BoardScope } from "../shared/board";
import { collectPages } from "../shared/pages";
import type { BoardCli } from "./cli";

export type Daemon = Pick<PluginHandlerContext["paseo"], "agents" | "workspaces" | "projects">;

export type Location = { projectId: string; cwd: string };
type ProjectMatch = Location & { isMainWorktree: boolean | null };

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
  return workspaces.flatMap((row) => row.projectKind === "git" && row.projectId && !row.archivingAt && row.workspaceDirectory
    ? [{ workspaceId: row.id, projectId: row.projectId, cwd: row.workspaceDirectory }]
    : []);
}

export async function verifiedWorkspaceRepositories(paseo: Daemon, cli: BoardCli) {
  const workspaces = await gitWorkspaceCheckouts(paseo);
  const paths = [...new Set(workspaces.map(({ cwd }) => cwd))];
  return workspaceRepositories(workspaces, await cli.checkoutIdentities(paths));
}

type CheckoutIdentities = Awaited<ReturnType<BoardCli["checkoutIdentities"]>>;

export function verifiedWorkspaceCheckout(checked: CheckoutIdentities, cwd: string) {
  const identity = checked.get(cwd);
  return identity?.checkoutRoot ? { repositoryKey: identity.repositoryKey, cwd: identity.checkoutRoot } : null;
}

function workspaceRepositories(workspaces: Awaited<ReturnType<typeof gitWorkspaceCheckouts>>, checked: CheckoutIdentities) {
  return workspaces.flatMap(({ workspaceId, cwd }) => {
    const checkout = verifiedWorkspaceCheckout(checked, cwd);
    return checkout ? [{ workspaceId, ...checkout }] : [];
  });
}

export async function verifiedLocations(paseo: Daemon, cli: BoardCli, keys: Set<string>) {
  return (await verifiedBoardDirectory(paseo, cli, keys)).locations;
}

export async function verifiedBoardDirectory(paseo: Daemon, cli: BoardCli, keys: Set<string>, includeWorkspaces = false) {
  const locations = new Map<string, Location>();
  const projectNames = new Map<string, string>();
  if (!keys.size) return { locations, projectNames, workspaces: [] };
  const [directory, workspaces] = await Promise.all([
    projects(paseo),
    gitWorkspaceCheckouts(paseo),
  ]);
  const candidates = new Map(directory.map(({ projectId, projectRootPath, projectDisplayName, projectCustomName }) => [
    projectId, { rootPath: projectRootPath, paths: new Set([projectRootPath]),
      name: projectCustomName || projectDisplayName || basename(projectRootPath) },
  ]));
  for (const { projectId, cwd } of workspaces) {
    candidates.get(projectId)?.paths.add(cwd);
  }
  const roots = new Set<string>();
  const checkouts = new Set(includeWorkspaces ? workspaces.map(({ cwd }) => cwd) : []);
  for (const { rootPath, paths } of candidates.values()) {
    roots.add(rootPath);
    for (const cwd of paths) checkouts.add(cwd);
  }
  const checked = await cli.checkoutIdentities([...checkouts], roots);
  const matchesByKey = new Map<string, Map<string, ProjectMatch>>();
  for (const [projectId, { rootPath, paths }] of candidates) {
    const root = checked.get(rootPath);
    for (const cwd of paths) {
      const identity = checked.get(cwd);
      if (!identity || !keys.has(identity.repositoryKey)) continue;
      const { repositoryKey } = identity;
      const matches = matchesByKey.get(repositoryKey) ?? new Map<string, ProjectMatch>();
      if (!matches.has(projectId)) {
        // A verified workspace can match even when the project root is unavailable.
        // In that case the project might still be rooted at the main checkout.
        const isMainWorktree = !root ? null
          : root.repositoryKey === repositoryKey ? root.isMainWorktree : false;
        matches.set(projectId, { cwd, projectId, isMainWorktree });
      }
      matchesByKey.set(repositoryKey, matches);
    }
  }
  for (const [key, matches] of matchesByKey) {
    const matchesForKey = [...matches.values()];
    if (matchesForKey.length > 1 && matchesForKey.some(({ isMainWorktree }) => isMainWorktree === null)) continue;
    const eligible = matchesForKey.length === 1 ? matchesForKey
      : matchesForKey.filter(({ isMainWorktree }) => isMainWorktree === true);
    if (eligible.length !== 1) continue;
    const { cwd, projectId } = eligible[0];
    locations.set(key, { cwd, projectId });
    projectNames.set(key, candidates.get(projectId)?.name ?? basename(cwd));
  }
  return { locations, projectNames, workspaces: includeWorkspaces ? workspaceRepositories(workspaces, checked) : [] };
}

export async function resolveScope(paseo: Daemon, scope: Exclude<BoardScope, { kind: "global" }>): Promise<Location> {
  if (scope.kind === "workspace") {
    const row = await workspace(paseo, scope.workspaceId);
    if (!row?.workspaceDirectory || !row.projectId) throw new Error("A registered Git workspace is required.");
    return { projectId: row.projectId, cwd: row.workspaceDirectory };
  }
  const row = (await projects(paseo)).find((candidate) => candidate.projectId === scope.projectId);
  if (!row) throw new Error("A registered Git project is required.");
  return { projectId: row.projectId, cwd: row.projectRootPath };
}
