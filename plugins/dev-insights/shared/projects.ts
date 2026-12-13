import { defineRpc } from '@getpaseo/plugin';
import { z } from 'zod';

const count = z.number().int().nonnegative();
export const statusSchema = z.enum(['initializing', 'running', 'idle', 'error', 'closed', 'unknown']);
export const agentViewSchema = z.object({
    id: z.string(), title: z.string(), role: z.string(), status: statusSchema,
    updatedAt: z.string().nullable(), workspaceId: z.string().nullable(),
    attention: z.boolean(), permissions: count.nullable(),
});
export const prSchema = z.object({
    number: count, title: z.string(), branch: z.string(), draft: z.boolean(),
    review: z.enum(['approved', 'changes requested', 'review required', 'none']),
    ci: z.enum(['failed', 'pending', 'passed', 'no checks', 'unknown']),
    url: z.string().nullable(), updatedAt: z.string().nullable(),
});
export const pullRequestsSchema = z.object({
    state: z.enum(['loading', 'ready', 'stale', 'unavailable']),
    fetchedAt: z.string().nullable(), error: z.string().nullable(), items: z.array(prSchema),
});
export const fleetFindingSchema = z.object({
    category: z.enum(['permission', 'error', 'orphan', 'context', 'schedule-dead', 'schedule-repeat']),
    agentId: z.string().nullable(), targetId: z.string().nullable(), lastSentAt: z.string().nullable(),
});
export const fleetSchema = z.object({
    observedAt: z.string().nullable(), stale: z.boolean(), available: z.boolean(),
    findings: z.array(fleetFindingSchema),
});
export const projectCardSchema = z.object({
    id: z.string(), name: z.string(), orchestrators: z.array(agentViewSchema),
    mainOrchestrators: z.array(agentViewSchema), liveAgents: count,
    workspaces: z.array(z.object({ id: z.string(), name: z.string() })),
    work: z.array(z.object({ id: z.string(), name: z.string(), status: z.string(),
        statusCounts: z.array(z.object({ status: statusSchema, count })),
        roles: z.array(z.object({ role: z.string(), count })), agents: z.array(agentViewSchema) })),
    problems: z.array(z.object({ category: z.enum(['permission', 'error']), agent: agentViewSchema })),
    fleet: z.array(fleetFindingSchema), prs: pullRequestsSchema,
});
export const projectsResultSchema = z.object({
    projects: z.array(projectCardSchema), fetchedAt: z.string().nullable(), refreshing: z.boolean(),
    error: z.string().nullable(), warnings: z.array(z.string()), fleet: fleetSchema,
});
export const projectsRpc = defineRpc({ name: 'projects.status',
    input: z.object({ refresh: z.boolean().default(false) }), output: projectsResultSchema });
export type AgentView = z.infer<typeof agentViewSchema>;
export type ProjectCard = z.infer<typeof projectCardSchema>;
export type ProjectsResult = z.infer<typeof projectsResultSchema>;
export type PullRequests = z.infer<typeof pullRequestsSchema>;
export type PullRequest = z.infer<typeof prSchema>;
export type Fleet = z.infer<typeof fleetSchema>;
