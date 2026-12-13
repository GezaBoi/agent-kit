import type { PluginServerContext } from '@getpaseo/plugin/server';
import { createReportService, runReport } from './server/report';
import { reportRpc } from './shared/report';
import { createProjectsService, projectDependencies } from './server/projects';
import { projectsRpc } from './shared/projects';
export default function contribute(server: PluginServerContext) {
    const lifetime = new AbortController();
    const reports = createReportService(range => runReport(range, lifetime.signal));
    server.handle(reportRpc, input => reports.get(input));
    let projects: ReturnType<typeof createProjectsService> | undefined;
    server.handle(projectsRpc, (input, { paseo }) => {
        projects ??= createProjectsService(projectDependencies(paseo, lifetime.signal));
        return projects.get(input);
    });
    return () => { projects?.close(); lifetime.abort(); };
}
