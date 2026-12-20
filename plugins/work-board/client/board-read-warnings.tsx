import type { UnavailableProjects } from "../shared/board";
import { Copy } from "./ui";

export function BoardReadWarnings({ projects }: { projects: UnavailableProjects }) {
  return <>{projects?.map(({ repositoryKey, project }) => (
    <Copy key={repositoryKey} tone="warning">Could not read the work board for {project}.</Copy>
  ))}</>;
}
