import { createHash } from 'node:crypto';
import { basename, dirname } from 'node:path';
import { z } from 'zod';
import { statusSchema, type AgentView, type Fleet, type ProjectCard, type PullRequest } from '../shared/projects.ts';

const roles = ['Orchestrator', 'Main Orchestrator', 'Lead', 'Implementer', 'Focused Worker', 'Code Reviewer', 'Risk Reviewer', 'Scout', 'Watcher'];
// Only selected metadata enters the model. Prompts, errors, permission payloads,
// environment, provider config and arbitrary labels never enter the RPC response.
export const sourceAgentSchema = z.object({
    id: z.string(), cwd: z.string(), title: z.string().nullable().optional(),
    workspaceId: z.string().optional(), status: statusSchema,
    updatedAt: z.string().optional(), lastActivityAt: z.string().optional(),
    archivedAt: z.string().nullable().optional(), internal: z.boolean().optional(),
    labels: z.record(z.string(), z.string()).default({}), requiresAttention: z.boolean().optional(),
    pendingPermissions: z.array(z.unknown()).optional(),
});
export type SourceAgent = z.infer<typeof sourceAgentSchema>;
export type Repository = { key: string; cwd: string; name: string; git: boolean };
export type SourceProject = { cwd: string; name: string };
export type SourceWorkspace = { id: string; cwd: string; name: string };
export const id = (v: unknown): string | null => typeof v === 'string' && /^[a-z0-9][a-z0-9-]{0,79}$/i.test(v) ? v : null;
export function display(value: unknown, fallback = 'Untitled'): string {
    if (typeof value !== 'string' || !value.trim()) return fallback;
    return value
        .replace(/(?:https?:\/\/|ssh:\/\/|git@)[^\s]+/gi, '[link]')
        .replace(/\b(?:Bearer\s+\S+|(?:sk[-_]|gh[pousr]_|github_pat_|xox[baprs]-)[a-z0-9_-]+)\b/gi, '[redacted]')
        .replace(/\b[a-z_][a-z0-9_]*(?:token|secret|password|api_key|credential)[a-z0-9_]*\s*[:=]\s*(?:"[^"]*"|'[^']*'|\S+)/gi, '[redacted]')
        .replace(/\b(?:token|secret|password|api[-_ ]?key|authorization|credential)\s*[:=]\s*(?:"[^"]*"|'[^']*'|\S+)/gi, '[redacted]')
        .replace(/\b[A-Z_][A-Z0-9_]*=[^\s]+/g, '[redacted]')
        .replace(/[\u0000-\u001f\u007f]/g, ' ').slice(0, 180);
}
export const timestamp = (v: unknown): string | null => typeof v === 'string' && /^\d{4}-\d{2}-\d{2}T/.test(v) && Number.isFinite(Date.parse(v)) ? new Date(v).toISOString() : null;
export const projectId = (key: string) => createHash('sha256').update(key).digest('hex').slice(0, 24);
export const live = (a: SourceAgent) => !a.archivedAt && !a.internal && a.status !== 'closed';
export function role(a: SourceAgent): string {
    if (['Main Orchestrator', 'main-orchestrator'].includes(a.labels.role)) return 'Main Orchestrator';
    if (roles.includes(a.labels.role)) return a.labels.role;
    if (a.title === 'Main Orchestrator' || a.title?.startsWith('Main Orchestrator · ')) return 'Main Orchestrator';
    if (a.title?.startsWith('Orchestrator · ')) return 'Orchestrator';
    return 'unknown';
}
export const orchestrator = (a: SourceAgent) => ['Orchestrator', 'Main Orchestrator'].includes(role(a));
function view(a: SourceAgent): AgentView {
    return { id: id(a.id)!, title: display(a.title, 'Agent ' + a.id.slice(0, 8)), role: role(a), status: a.status,
        workspaceId: id(a.workspaceId), updatedAt: timestamp(a.lastActivityAt) ?? timestamp(a.updatedAt),
        attention: a.requiresAttention === true, permissions: a.pendingPermissions?.length ?? null };
}
export const emptyPr = (): ProjectCard['prs'] => ({ state: 'loading', fetchedAt: null, error: null, items: [] });
function urgency(card: ProjectCard): number {
    const agents = [...card.orchestrators, ...card.mainOrchestrators, ...card.work.flatMap(w => w.agents)];
    if (agents.some(a => a.attention || (a.permissions ?? 0) > 0)) return 0;
    if (card.problems.some(p => p.category === 'error') || card.prs.items.some(pr => pr.ci === 'failed')) return 1;
    if (agents.some(a => a.status === 'running' || a.status === 'initializing')) return 2;
    return 3;
}
export function sortProjects(cards: ProjectCard[]): ProjectCard[] {
    return cards.sort((a, b) => urgency(a) - urgency(b) || a.name.localeCompare(b.name) || a.id.localeCompare(b.id));
}
export function groupProjects(agents: SourceAgent[], repositories: Map<string, Repository>, projects: SourceProject[] = [], workspaces: SourceWorkspace[] = [], fleet: Fleet['findings'] = [], now = Date.now()) {
    const byId = new Map(agents.filter(a => id(a.id)).map(a => [a.id, a]));
    const cards = new Map<string, ProjectCard>();
    const repoByCard = new Map<string, Repository>();
    const assignment = new Map<string, string>();
    const ensure = (repo: Repository, name?: string) => {
        const key = projectId(repo.key);
        if (!cards.has(key)) {
            cards.set(key, { id: key, name: display(name ?? repo.name), orchestrators: [], mainOrchestrators: [], liveAgents: 0,
                workspaces: [], work: [], problems: [], fleet: [], prs: emptyPr() });
            repoByCard.set(key, repo);
        }
        return cards.get(key)!;
    };
    const repository = (cwd: string) => repositories.get(cwd) ?? { key: cwd, cwd, name: basename(cwd) || 'Unassigned', git: false };
    for (const p of projects) ensure(repository(p.cwd), p.name);
    function owner(a: SourceAgent): SourceAgent {
        if (orchestrator(a)) return a;
        const seen = new Set([a.id]);
        let parent = a.labels['paseo.parent-agent-id'];
        while (parent && !seen.has(parent)) {
            seen.add(parent);
            const candidate = byId.get(parent);
            if (!candidate) break;
            if (live(candidate) && orchestrator(candidate)) return candidate;
            parent = candidate.labels['paseo.parent-agent-id'];
        }
        const repo = repository(a.cwd).key;
        return [...byId.values()].filter(x => live(x) && orchestrator(x) && repository(x.cwd).key === repo)
            .sort((x, y) => Number(role(x) === 'Main Orchestrator') - Number(role(y) === 'Main Orchestrator') || (y.updatedAt ?? '').localeCompare(x.updatedAt ?? '') || x.id.localeCompare(y.id))[0] ?? a;
    }
    for (const a of byId.values()) {
        if (!live(a)) continue;
        const o = owner(a), repo = repository(o.cwd), card = ensure(repo);
        if (role(o) === 'Main Orchestrator') card.name = 'Main Orchestrator';
        assignment.set(a.id, card.id);
        card.liveAgents++;
        const av = view(a);
        if (role(a) === 'Main Orchestrator') card.mainOrchestrators.push(av);
        else if (role(a) === 'Orchestrator') card.orchestrators.push(av);
        else {
            const deliverable = a.labels.deliverable;
            const key = deliverable ? projectId('deliverable:' + deliverable) : a.id;
            let work = card.work.find(w => w.id === key);
            if (!work) { work = { id: key, name: display(deliverable || a.title, 'Agent ' + a.id.slice(0, 8)), status: '', statusCounts: [], roles: [], agents: [] }; card.work.push(work); }
            work.agents.push(av);
        }
        if ((av.permissions ?? 0) > 0) card.problems.push({ category: 'permission', agent: av });
        const activity = Date.parse(a.lastActivityAt ?? a.updatedAt ?? '');
        if (a.status === 'error' && activity >= now - 3 * 86400000 && activity <= now + 60000) card.problems.push({ category: 'error', agent: av });
    }
    for (const w of workspaces) {
        const wsId = id(w.id);
        if (!wsId) continue;
        const cardIds = new Set([...byId.values()].filter(a => live(a) && a.workspaceId === w.id).map(a => assignment.get(a.id)!));
        if (!cardIds.size) cardIds.add(ensure(repository(w.cwd)).id);
        for (const key of cardIds) cards.get(key)?.workspaces.push({ id: wsId, name: display(w.name, 'Workspace ' + wsId.slice(0, 8)) });
    }
    for (const finding of fleet) {
        const key = assignment.get(finding.agentId ?? '') ?? assignment.get(finding.targetId ?? '');
        if (key) cards.get(key)?.fleet.push(finding);
    }
    for (const card of cards.values()) {
        for (const w of card.work) {
            const states: string[] = w.agents.map(a => (a.permissions ?? 0) > 0 ? 'permission' : a.status === 'error' ? 'error' : a.attention ? 'attention' : a.status);
            w.status = ['permission', 'error', 'attention', 'running', 'initializing', 'idle', 'unknown'].find(s => states.includes(s)) ?? 'unknown';
            // Count actual lifecycle states separately from the priority badge.
            // Permission/attention overlays must not hide running or idle agents.
            w.statusCounts = (['error', 'running', 'initializing', 'idle', 'closed', 'unknown'] as const)
                .map(status => ({ status, count: w.agents.filter(a => a.status === status).length })).filter(s => s.count > 0);
            w.roles = [...new Set(w.agents.map(a => a.role))].sort().map(r => ({ role: r, count: w.agents.filter(a => a.role === r).length }));
        }
        card.work.sort((a, b) => a.name.localeCompare(b.name));
    }
    return { cards: sortProjects([...cards.values()]), repositories: repoByCard };
}

const ghPr = z.object({ number: z.number().int().positive(), title: z.string(), headRefName: z.string(), isDraft: z.boolean(),
    reviewDecision: z.string().nullable(), statusCheckRollup: z.array(z.object({ status: z.string().optional(), conclusion: z.string().nullable().optional(), state: z.string().optional() })).nullable(),
    url: z.string(), updatedAt: z.string() });
export function summarizePullRequests(value: unknown): PullRequest[] {
    return z.array(ghPr).max(100).parse(value).map(p => {
        const checks = p.statusCheckRollup ?? [];
        const ci = !checks.length ? 'no checks' : checks.some(c => ['FAILURE', 'ERROR', 'TIMED_OUT', 'CANCELLED', 'ACTION_REQUIRED', 'STARTUP_FAILURE', 'STALE'].includes(c.conclusion ?? c.state ?? '')) ? 'failed'
            : checks.some(c => ['PENDING', 'EXPECTED', 'QUEUED', 'IN_PROGRESS', 'WAITING', 'REQUESTED', 'PENDING_DEPLOYMENT'].includes(c.state ?? c.status ?? '') || (!!c.status && c.status !== 'COMPLETED')) ? 'pending'
            : checks.every(c => ['SUCCESS', 'NEUTRAL', 'SKIPPED'].includes(c.conclusion ?? c.state ?? '')) ? 'passed' : 'unknown';
        let url: string | null = null;
        try { const u = new URL(p.url); if (u.protocol === 'https:' && u.hostname === 'github.com' && !u.username && !u.password && !u.port && !u.search && !u.hash && /^\/[a-z0-9_.-]+\/[a-z0-9_.-]+\/pull\/\d+$/i.test(u.pathname)) url = u.href; } catch { }
        return { number: p.number, title: display(p.title), branch: display(p.headRefName), draft: p.isDraft,
            review: p.reviewDecision === 'APPROVED' ? 'approved' : p.reviewDecision === 'CHANGES_REQUESTED' ? 'changes requested' : p.reviewDecision === 'REVIEW_REQUIRED' ? 'review required' : 'none', ci, url, updatedAt: timestamp(p.updatedAt) };
    });
}

export function repositoryName(commonDir: string, cwd: string) { return basename(commonDir) === '.git' ? basename(dirname(commonDir)) : basename(cwd); }
