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
  const checked = await cli.identities(paths, { requireCheckoutRoot: true });
  return workspaces.flatMap(({ workspaceId, cwd }) => {
    const repositoryKey = checked.get(cwd);
    return repositoryKey ? [{ workspaceId, repositoryKey }] : [];
  });
}

export async function verifiedLocations(paseo: Daemon, cli: BoardCli, keys: Set<string>) {
  const locations = new Map<string, Map<string, Location>>();
  if (!keys.size) return locations;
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
  const checkouts = new Set<string>();
  for (const paths of candidates.values()) {
    for (const cwd of paths) checkouts.add(cwd);
  }
  const checked = await cli.identities([...checkouts]);
  for (const [projectId, paths] of candidates) {
    for (const cwd of paths) {
      const key = checked.get(cwd);
      if (!key || !keys.has(key)) continue;
      const matches = locations.get(key) ?? new Map<string, Location>();
      if (!matches.has(projectId)) matches.set(projectId, { cwd, projectId });
      locations.set(key, matches);
    }
  }
  return locations;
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
