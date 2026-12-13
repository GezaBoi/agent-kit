import type { PluginHandlerContext } from '@getpaseo/plugin/server';
import { execFile } from 'node:child_process';
import { open, realpath, stat } from 'node:fs/promises';
import { homedir } from 'node:os';
import { isAbsolute, join } from 'node:path';
import { z } from 'zod';
import { type Fleet, type ProjectsResult, type PullRequests } from '../shared/projects.ts';
import { groupProjects, id, live, repositoryName, sortProjects, sourceAgentSchema, summarizePullRequests, timestamp,
    type Repository, type SourceAgent, type SourceProject, type SourceWorkspace } from './project-model.ts';

export const LOCAL_TTL = 30000, PR_TTL = 600000, FLEET_FRESH = 45 * 60000;
export type LocalData = { agents: SourceAgent[]; projects: SourceProject[]; workspaces: SourceWorkspace[]; warnings: string[] };
type Paseo = PluginHandlerContext['paseo'];
type Command = (file: string, args: string[], cwd: string | undefined, timeout: number) => Promise<string>;
class WorkspaceReadError extends Error { }

export function commandRunner(signal: AbortSignal): Command {
    return (file, args, cwd, timeout) => new Promise((resolve, reject) => {
        execFile(file, args, { cwd, timeout, signal, shell: false, maxBuffer: 4 * 1024 * 1024, encoding: 'utf8' }, (error, stdout) => {
            // stderr and Error.message can contain credentials. Never propagate them.
            if (error) reject(new Error('command-unavailable')); else resolve(stdout);
        });
    });
}
async function deadline<T>(job: Promise<T>, ms = 5000): Promise<T> {
    let timer: ReturnType<typeof setTimeout> | undefined;
    try { return await Promise.race([job, new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new Error('lookup-unavailable')), ms); })]); }
    finally { if (timer) clearTimeout(timer); }
}
// One-shot SDK reads, no subscriptions or provider transcripts. All pages are read
// before publishing a snapshot; a failed/over-limit page retains last-good data.
export async function loadLocal(paseo: Paseo, run: Command): Promise<LocalData> {
    const warnings: string[] = [];
    const agents: SourceAgent[] = [];
    let serverId: string | undefined;
    try { serverId = (await deadline(paseo.hosts.list())).self.serverId; }
    catch { warnings.push('Host identity unavailable; cross-host parent links are ignored.'); }
    let cursor: string | undefined;
    let background = true;
    for (let page = 0; ; page++) {
        if (page >= 25) throw new Error('directory-limit');
        const options = { includeBackground: background, filter: { includeArchived: true },
            sort: [{ key: 'created_at' as const, direction: 'desc' as const }], page: { limit: 200, cursor }, timeout: 5000 };
        let response;
        try { response = await deadline(paseo.agents.list(options)); }
        catch {
            // Older daemons may not support backgroundWorkspaces. Explicitly mark
            // the reduced coverage; never claim this fallback is the whole fleet.
            if (page || !background) throw new Error('agents-unavailable');
            background = false;
            warnings.push('Background agent coverage unavailable; foreground agents only.');
            response = await deadline(paseo.agents.list({ ...options, includeBackground: false }));
        }
        for (const entry of response.entries) {
            const a = sourceAgentSchema.parse(entry.agent);
            if (a.labels['paseo.parent-server-id'] && a.labels['paseo.parent-server-id'] !== serverId) {
                a.labels = { ...a.labels };
                delete a.labels['paseo.parent-agent-id'];
            }
            agents.push(a);
        }
        const next = response.pageInfo.nextCursor ?? undefined;
        if (!response.pageInfo.hasMore) break;
        if (!next || next === cursor) throw new Error('directory-pagination');
        cursor = next;
    }
    // The 0.15.3 snapshot normally contains pendingPermissions. The CLI is only
    // used when that field is absent, and its request payloads are discarded.
    if (agents.some(a => a.pendingPermissions === undefined)) {
        try {
            const pending = z.array(z.object({ agentId: z.string() })).parse(JSON.parse(await run('paseo', ['permit', 'ls', '--json'], undefined, 5000)));
            for (const a of agents) if (!a.pendingPermissions) a.pendingPermissions = pending.filter(p => p.agentId === a.id).map(() => null);
        } catch { warnings.push('Pending permission counts unavailable for some agents.'); }
    }
    const projects: SourceProject[] = [];
    const workspaces: SourceWorkspace[] = [];
    try {
        const response = await deadline(paseo.projects.list());
        for (const p of response.projects) projects.push({ cwd: p.projectRootPath, name: p.projectCustomName ?? p.projectDisplayName });
    } catch { warnings.push('Project registry unavailable; showing projects found from agents and workspaces.'); }
    const workspaceProjects: SourceProject[] = [];
    try {
        cursor = undefined;
        for (let page = 0; ; page++) {
            if (page >= 25) throw new Error('workspace-limit');
            const response: Awaited<ReturnType<Paseo['workspaces']['list']>> = await deadline(paseo.workspaces.list({ includeBackground: background, page: { limit: 200, cursor } }));
            for (const w of response.entries) if (!w.internal && !w.archivingAt) {
                workspaces.push({ id: w.id, cwd: w.workspaceDirectory ?? w.projectRootPath, name: w.title ?? w.name });
                workspaceProjects.push({ cwd: w.projectRootPath, name: w.projectCustomName ?? w.projectDisplayName });
            }
            const next: string | undefined = response.pageInfo.nextCursor ?? undefined;
            if (!response.pageInfo.hasMore) break;
            if (!next || next === cursor) throw new Error('workspace-pagination');
            cursor = next;
        }
    } catch {
        // No partial workspace/project coverage may be published as a successful
        // local refresh. The service retains the previous complete snapshot.
        throw new WorkspaceReadError('workspace-unavailable');
    }
    projects.push(...workspaceProjects);
    return { agents, projects, workspaces, warnings };
}

const blankFleet = (): Fleet => ({ available: false, observedAt: null, stale: true, findings: [] });
// Bounded reads: state keys can embed raw lastError, logs are append-only.
async function readBounded(path: string, limit: number, tail = false): Promise<string> {
    const file = await open(path, 'r');
    try {
        const { size } = await file.stat();
        if (!tail && size > limit) throw new Error('file-limit');
        const start = tail ? Math.max(0, size - limit) : 0;
        const buffer = Buffer.alloc(Math.min(size, limit));
        const { bytesRead } = await file.read(buffer, 0, buffer.length, start);
        const text = buffer.toString('utf8', 0, bytesRead);
        return start ? text.slice(text.indexOf('\n') + 1) : text;
    } finally { await file.close(); }
}
export function parseFleet(state: unknown, alerts: string, observed: unknown, now = Date.now()): Fleet {
    const at = timestamp(observed);
    const parsed = z.object({ alerted: z.record(z.string(), z.unknown()) }).safeParse(state);
    if (!parsed.success || !at) return blankFleet();
    const sent = new Map<string, { target: string | null; at: string }>();
    for (const line of alerts.split('\n')) {
        try {
            const row = z.object({ key: z.string(), target: z.string(), at: z.string(), sent: z.boolean() }).parse(JSON.parse(line));
            const when = timestamp(row.at);
            if (row.sent && when && when <= at && when > (sent.get(row.key)?.at ?? '')) sent.set(row.key, { target: id(row.target), at: when });
        } catch { /* Corrupt/partial JSONL never reaches output. */ }
    }
    const findings: Fleet['findings'] = [];
    for (const [key, last] of Object.entries(parsed.data.alerted)) {
        // Never expose a key or key tail: error:<id>:<lastError> is sensitive.
        const parts = key.split(':', 3), category = parts[0];
        if (!['permission', 'error', 'orphan', 'context', 'schedule-dead', 'schedule-repeat'].includes(category) || !id(parts[1])) continue;
        const schedule = category.startsWith('schedule-');
        const record = sent.get(key);
        findings.push({ category: category as Fleet['findings'][number]['category'], agentId: schedule ? null : id(parts[1]),
            targetId: record?.target ?? null, lastSentAt: timestamp(last) ?? record?.at ?? null });
    }
    return { available: true, observedAt: at, stale: now - Date.parse(at) > FLEET_FRESH || Date.parse(at) > now + 60000, findings };
}
export async function readFleet(now = Date.now(), home = homedir()): Promise<Fleet> {
    const configured = process.env.XDG_STATE_HOME;
    const stateRoot = configured && isAbsolute(configured) ? configured : join(home, '.local/state');
    const statePath = join(stateRoot, 'fleet-watch/state.json');
    try {
        const state = JSON.parse(await readBounded(statePath, 2 * 1024 * 1024));
        const observedAt = (await stat(statePath)).mtime.toISOString();
        let alerts = '';
        try { alerts = await readBounded(join(stateRoot, 'fleet-watch/alerts.jsonl'), 600000, true); } catch { }
        return parseFleet(state, alerts, observedAt, now);
    } catch { return blankFleet(); }
}

type Dependencies = {
    load: () => Promise<LocalData>; repository: (cwd: string) => Promise<Repository>;
    prs: (repo: Repository) => Promise<unknown>; fleet: () => Promise<Fleet>; now?: () => number;
};
export function createProjectsService(deps: Dependencies) {
    const now = deps.now ?? Date.now;
    const prCache = new Map<string, PullRequests & { at: number }>();
    let snapshot: ProjectsResult = { projects: [], fetchedAt: null, refreshing: false, error: null, warnings: [], fleet: blankFleet() };
    let repos = new Map<string, Repository>();
    let localAt = -Infinity, retryAt = -Infinity, localFlight: Promise<void> | undefined, prFlight: Promise<void> | undefined;
    let closed = false;
    const applyPr = () => {
        for (const card of snapshot.projects) card.prs = prCache.get(card.id) ?? card.prs;
        sortProjects(snapshot.projects);
    };
    function enrich() {
        if (closed || prFlight || localFlight) return;
        const jobs = [...repos].filter(([key]) => !prCache.has(key) || now() - prCache.get(key)!.at >= PR_TTL);
        if (!jobs.length) return;
        prFlight = Promise.resolve().then(async () => {
            // One child at a time, at most 32 repositories / 90 seconds per pass.
            const started = Date.now();
            for (const [key, repo] of jobs.slice(0, 32)) {
                if (closed || Date.now() - started >= 90000) break;
                const previous = prCache.get(key);
                try {
                    if (!repo.git) throw new Error('not-git');
                    const items = summarizePullRequests(await deps.prs(repo));
                    if (closed) break;
                    const at = now();
                    prCache.set(key, { state: 'ready', fetchedAt: new Date(at).toISOString(), error: null, items, at });
                } catch {
                    if (closed) break;
                    prCache.set(key, { state: previous?.fetchedAt ? 'stale' : 'unavailable', fetchedAt: previous?.fetchedAt ?? null,
                        items: previous?.items ?? [], error: 'PR data unavailable for this repository. Refresh to retry.', at: now() });
                }
                applyPr();
            }
        }).finally(() => { prFlight = undefined; });
    }
    function refreshLocal() {
        if (closed || localFlight) return;
        localFlight = Promise.resolve().then(async () => {
            try {
                const data = await deps.load();
                // Archived records are useful as parent-chain intermediates, but
                // their old worktrees must not consume the live lookup budget.
                const directories = [...new Set([...data.agents.filter(live).map(a => a.cwd), ...data.projects.map(p => p.cwd), ...data.workspaces.map(w => w.cwd)])];
                if (directories.length > 256) throw new Error('repository-limit');
                const repositoryMap = new Map<string, Repository>();
                for (const cwd of directories) { if (closed) return; repositoryMap.set(cwd, await deps.repository(cwd)); }
                const fleet = await deps.fleet();
                if (closed) return;
                const grouped = groupProjects(data.agents, repositoryMap, data.projects, data.workspaces, fleet.findings, now());
                repos = grouped.repositories;
                // Bound retained cache to the currently represented projects.
                for (const key of prCache.keys()) if (!repos.has(key)) prCache.delete(key);
                localAt = now(); retryAt = localAt;
                snapshot = { projects: grouped.cards, fleet, fetchedAt: new Date(localAt).toISOString(), refreshing: false, error: null, warnings: data.warnings };
                applyPr();
            } catch (error) {
                retryAt = now();
                snapshot = { ...snapshot, error: error instanceof WorkspaceReadError
                    ? 'Workspace status unavailable or incomplete. Last successful project data is shown when available.'
                    : 'Project status refresh unavailable. Last successful data is shown when available.' };
            }
        }).finally(() => { localFlight = undefined; enrich(); });
    }
    return {
        get(input: { refresh?: boolean } = {}): ProjectsResult {
            if (input.refresh) { for (const value of prCache.values()) value.at = -Infinity; refreshLocal(); }
            else if (now() - localAt >= LOCAL_TTL && now() - retryAt >= LOCAL_TTL) refreshLocal();
            else enrich();
            // Construct an immutable public view. Cache clocks stay daemon-side.
            return { ...snapshot, projects: snapshot.projects.map(card => ({ ...card, prs: { state: card.prs.state,
                fetchedAt: card.prs.fetchedAt, error: card.prs.error, items: card.prs.items } })), refreshing: !!localFlight || !!prFlight };
        },
        async idle() { while (localFlight || prFlight) await Promise.all([localFlight, prFlight]); },
        close() { closed = true; },
    };
}
export function projectDependencies(paseo: Paseo, signal: AbortSignal): Dependencies {
    const run = commandRunner(signal);
    const repositoryCache = new Map<string, { at: number; repo: Repository }>();
    return {
        load: () => loadLocal(paseo, run), fleet: () => readFleet(),
        async repository(cwd) {
            const cached = repositoryCache.get(cwd);
            if (cached && Date.now() - cached.at < PR_TTL) return cached.repo;
            let canonical = cwd;
            try { canonical = await realpath(cwd); } catch { }
            let repo: Repository = { key: canonical, cwd, name: repositoryName('', cwd), git: false };
            try {
                const common = (await run('git', ['rev-parse', '--path-format=absolute', '--git-common-dir'], cwd, 2000)).trim();
                const key = await realpath(common);
                repo = { key, cwd, name: repositoryName(key, cwd), git: true };
            } catch { }
            repositoryCache.set(cwd, { at: Date.now(), repo });
            while (repositoryCache.size > 512) repositoryCache.delete(repositoryCache.keys().next().value!);
            return repo;
        },
        async prs(repo) {
            return JSON.parse(await run('gh', ['pr', 'list', '--state', 'open', '--limit', '100', '--json',
                'number,title,headRefName,isDraft,reviewDecision,statusCheckRollup,url,updatedAt'], repo.cwd, 12000));
        },
    };
}
