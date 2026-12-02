import type { PluginHandlerContext } from "@getpaseo/plugin/server";
import type { BoardScope } from "../shared/board";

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

export async function resolveScope(paseo: Daemon, scope: BoardScope): Promise<Location> {
  if (scope.kind === "workspace") {
    const row = await workspace(paseo, scope.workspaceId);
    if (!row?.workspaceDirectory) throw new Error("A registered Git workspace is required.");
    return { projectId: row.projectId, cwd: row.workspaceDirectory };
  }
  const row = (await projects(paseo)).find((candidate) => candidate.projectId === scope.projectId);
  if (!row) throw new Error("A registered Git project is required.");
  return { projectId: row.projectId, cwd: row.projectRootPath };
}
