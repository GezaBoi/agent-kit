import { test } from 'node:test';
import assert from 'node:assert/strict';
import { groupProjects, display, summarizePullRequests, sourceAgentSchema, projectId } from './project-model.ts';
import { createProjectsService, loadLocal, parseFleet, PR_TTL, LOCAL_TTL } from './projects.ts';
import { projectsResultSchema } from '../shared/projects.ts';
import { agent, agents, repositories, fixtureNow, pr } from './projects.fixture.ts';

const fleet = () => ({ available: true, stale: false, observedAt: '2026-11-10T12:00:00Z', findings: [] });
const projectData = (rows = agents) => ({ agents: rows, projects: [], workspaces: [], warnings: [] });
const makeService = (extra = {}) => createProjectsService({ load: async () => projectData(),
    repository: async cwd => repositories.get(cwd), prs: async () => [pr], fleet: async () => fleet(), now: () => fixtureNow, ...extra });
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };

test('groups nearest orchestrator chains, canonical worktrees and main separately; keeps unowned projects', () => {
    const { cards } = groupProjects(agents, repositories, [], [], [], fixtureNow);
    assert.deepEqual(cards.map(c => c.name), ['Alpha', 'Beta', 'Main Orchestrator']);
    const alpha = cards[0], beta = cards[1], dev = cards[2];
    assert.equal(alpha.liveAgents, 5); assert.equal(alpha.orchestrators.length, 1);
    assert.equal(alpha.mainOrchestrators.length, 0); assert.equal(dev.mainOrchestrators.length, 1);
    assert.equal(alpha.work.find(w => w.name === 'Delivery A').agents.length, 3);
    assert.equal(alpha.work.find(w => w.name === 'Delivery A').status, 'error');
    assert.deepEqual(alpha.work.find(w => w.name === 'Delivery A').statusCounts,
        [{ status: 'error', count: 1 }, { status: 'running', count: 1 }, { status: 'idle', count: 1 }]);
    assert.deepEqual(alpha.work.find(w => w.name === 'Delivery A').roles, [
        { role: 'Code Reviewer', count: 1 }, { role: 'Implementer', count: 1 }, { role: 'Lead', count: 1 }]);
    assert.equal(beta.work[0].name, 'Unlabelled task'); assert.equal(beta.orchestrators.length, 0);
    assert.deepEqual(alpha.problems.map(p => p.category).sort(), ['error', 'permission']);
    assert.equal(alpha.orchestrators[0].attention, true);
    assert.ok(!JSON.stringify(cards).includes('archived')); assert.ok(!JSON.stringify(cards).includes('closed'));
});
test('handles cycles, missing parents, archived intermediates, title orchestrators and same repo fallback', () => {
    const rows = [agent('owner', { title: 'Orchestrator · Alpha' }),
        agent('dead-link', { archivedAt: '2026-11-01T00:00:00Z', labels: { 'paseo.parent-agent-id': 'owner' } }),
        agent('child', { cwd: '/example/beta', labels: { 'paseo.parent-agent-id': 'dead-link' } }),
        agent('cycle-a', { labels: { 'paseo.parent-agent-id': 'cycle-b' } }),
        agent('cycle-b', { labels: { 'paseo.parent-agent-id': 'cycle-a' } }),
        agent('missing', { cwd: '/example/alpha-task', labels: { 'paseo.parent-agent-id': 'missing-parent' } })];
    const { cards } = groupProjects(rows, repositories, [], [], [], fixtureNow);
    assert.equal(cards.length, 1); assert.equal(cards[0].liveAgents, 5);
    assert.equal(cards[0].orchestrators[0].role, 'Orchestrator');
});
test('keeps different deliverables separate within projects, same label across projects separate, no label by agent title', () => {
    const rows = [agent('one', { labels: { deliverable: 'Widget' } }), agent('two', { cwd: '/example/beta', labels: { deliverable: 'Widget' } }),
        agent('three', { title: 'Loose task' }), agent('four', { title: 'Loose task' })];
    const { cards } = groupProjects(rows, repositories);
    assert.equal(cards[0].work.length, 3); assert.equal(cards[1].work.length, 1);
    assert.equal(cards[0].work.find(w => w.name === 'Widget').agents.length, 1);
});
test('includes registry projects with no live agents and workspace navigation, uses newest same-repo orchestrator', () => {
    const rows = [agent('old', { labels: { role: 'Orchestrator' }, updatedAt: '2026-11-01T00:00:00Z' }),
        agent('new', { cwd: '/example/alpha-task', labels: { role: 'Orchestrator' } }), agent('task', { workspaceId: 'workspace-a' })];
    const { cards } = groupProjects(rows, repositories, [{ cwd: '/example/beta', name: 'Beta registered' }],
        [{ id: 'workspace-a', cwd: '/example/alpha-task', name: 'Task workspace' }]);
    assert.equal(cards.length, 2); assert.equal(cards[0].orchestrators.length, 2);
    assert.deepEqual(cards[0].workspaces, [{ id: 'workspace-a', name: 'Task workspace' }]);
    assert.equal(cards[1].liveAgents, 0); assert.equal(cards[1].name, 'Beta registered');
});
test('recent error problems use three-day window, omit archived and closed; preserve pending permissions count', () => {
    const rows = [agent('recent', { status: 'error' }), agent('old', { status: 'error', updatedAt: '2026-11-01T00:00:00Z' }),
        agent('closed', { status: 'closed', pendingPermissions: [null] }), agent('unknown-permissions', { pendingPermissions: undefined })];
    const { cards } = groupProjects(rows, repositories, [], [], [], fixtureNow);
    assert.deepEqual(cards[0].problems.map(p => p.agent.id), ['recent']);
    assert.equal(cards[0].work.find(w => w.agents[0].id === 'unknown-permissions').agents[0].permissions, null);
});
test('summarizes PR draft/review/CI rollups conservatively', () => {
    const ci = checks => summarizePullRequests([{ ...pr, statusCheckRollup: checks }])[0].ci;
    assert.equal(ci([]), 'no checks'); assert.equal(ci(null), 'no checks');
    assert.equal(ci([{ state: 'SUCCESS' }]), 'passed');
    assert.equal(ci([{ conclusion: 'NEUTRAL', status: 'COMPLETED' }, { conclusion: 'SKIPPED' }]), 'passed');
    assert.equal(ci([{ conclusion: 'SUCCESS', status: 'COMPLETED' }, { status: 'QUEUED' }]), 'pending');
    assert.equal(ci([{ state: 'PENDING' }, { conclusion: 'FAILURE' }]), 'failed');
    assert.equal(ci([{ status: 'COMPLETED', conclusion: null }]), 'unknown');
    assert.equal(ci([{ state: 'UNRECOGNIZED' }]), 'unknown');
    const p = summarizePullRequests([{ ...pr, isDraft: true, reviewDecision: 'CHANGES_REQUESTED' }])[0];
    assert.equal(p.draft, true); assert.equal(p.review, 'changes requested'); assert.equal(p.url, pr.url);
    assert.throws(() => summarizePullRequests([{ ...pr, number: String(pr.number) }]));
});
test('instant initial/cached reads, local data appears before gh, serialized coalesced PR requests', async () => {
    const hold = deferred(); let active = 0, maximum = 0, calls = 0;
    const service = makeService({ prs: async () => { active++; maximum = Math.max(maximum, active); calls++; await hold.promise; active--; return [pr]; } });
    const initial = service.get(); assert.equal(initial.refreshing, true); assert.equal(initial.fetchedAt, null);
    await new Promise(r => setImmediate(r));
    const local = service.get(); assert.ok(local.fetchedAt); assert.equal(local.projects[0].prs.state, 'loading');
    for (let i = 0; i < 10; i++) service.get();
    assert.equal(calls, 1); hold.resolve(); await service.idle();
    const ready = service.get(); assert.equal(ready.refreshing, false); assert.equal(calls, 3); assert.equal(maximum, 1);
    assert.equal(ready.projects[0].prs.state, 'ready'); assert.ok(projectsResultSchema.safeParse(ready).success);
    assert.ok(!JSON.stringify(ready).includes('"at":'));
});
test('10-minute PR cache, force refresh and failures retain per-repo last-good timestamps without raw errors', async () => {
    let now = fixtureNow, calls = 0, fail = false;
    const service = makeService({ now: () => now, prs: async () => { calls++; if (fail) throw Error('TOKEN=never-forward'); return [pr]; } });
    service.get(); await service.idle(); const first = service.get(); assert.equal(calls, 3);
    now += LOCAL_TTL + 1; service.get(); await service.idle(); assert.equal(calls, 3);
    now += PR_TTL; service.get(); await service.idle(); assert.equal(calls, 6);
    const lastGood = service.get().projects[0].prs.fetchedAt;
    fail = true; service.get({ refresh: true }); await service.idle();
    const failed = service.get(); assert.equal(calls, 9); assert.equal(failed.projects[0].prs.state, 'stale');
    assert.equal(failed.projects[0].prs.fetchedAt, lastGood); assert.equal(failed.projects[0].prs.items.length, 1);
    assert.notEqual(lastGood, first.projects[0].prs.fetchedAt); assert.ok(!JSON.stringify(failed).includes('never-forward'));
    service.get(); await service.idle(); assert.equal(calls, 9);
});
test('one repository unavailable does not hide other projects; non-git makes no gh request', async () => {
    const service = makeService({ prs: async repo => { if (repo.name === 'Alpha') throw Error('gh auth secret'); return [pr]; } });
    service.get(); await service.idle(); const result = service.get();
    assert.equal(result.projects[0].prs.state, 'unavailable'); assert.equal(result.projects[1].prs.state, 'ready');
    let calls = 0;
    const nonGit = makeService({ load: async () => projectData([agent('loose')]), repository: async cwd => ({ key: cwd, cwd, name: 'Loose', git: false }), prs: async () => { calls++; return []; } });
    nonGit.get(); await nonGit.idle(); assert.equal(calls, 0); assert.equal(nonGit.get().projects[0].prs.state, 'unavailable');
});
test('local failures preserve last successful snapshot and back off; close prevents publishing', async () => {
    let fail = false, loads = 0;
    const service = makeService({ load: async () => { loads++; if (fail) throw Error('password=never-forward'); return projectData(); } });
    service.get(); await service.idle(); const first = service.get(); fail = true;
    service.get({ refresh: true }); await service.idle(); const bad = service.get();
    assert.equal(bad.projects.length, first.projects.length); assert.equal(bad.fetchedAt, first.fetchedAt); assert.ok(bad.error);
    service.get(); await service.idle(); assert.equal(loads, 2); assert.ok(!JSON.stringify(bad).includes('never-forward'));
    const hold = deferred(), closed = makeService({ load: async () => { await hold.promise; return projectData(); } });
    closed.get(); closed.close(); hold.resolve(); await closed.idle(); assert.equal(closed.get().projects.length, 0);
});
test('fleet parser uses only state-retained findings, never forwards error key tails or log contents, marks age', () => {
    const key = 'error:reviewer:password=never-forward';
    const log = [JSON.stringify({ key, target: 'alpha-owner', at: '2026-11-10T11:00:00Z', sent: true }),
        JSON.stringify({ key: 'context:resolved-agent', target: 'main', at: '2026-11-10T11:00:00Z', sent: true }),
        '{broken json', JSON.stringify({ key: 'context:worker', target: 'main', at: '2026-11-10T11:30:00Z', sent: false })].join('\n');
    const parsed = parseFleet({ alerted: { [key]: '2026-11-10T11:00:00Z', 'context:worker': '2026-11-09T00:00:00Z', 'unknown:agent': 'bad', 'schedule-dead:schedule-a': '2026-11-10T11:00:00Z' } }, log, '2026-11-10T11:50:00Z', fixtureNow);
    assert.equal(parsed.stale, false); assert.equal(parsed.findings.length, 3);
    assert.equal(parsed.findings[0].targetId, 'alpha-owner');
    assert.ok(!JSON.stringify(parsed).includes('never-forward')); assert.ok(!JSON.stringify(parsed).includes('resolved-agent'));
    const { cards } = groupProjects(agents, repositories, [], [], parsed.findings, fixtureNow);
    assert.equal(cards[0].fleet.length, 2);
    assert.equal(parseFleet({ alerted: {} }, '', '2026-11-09T00:00:00Z', fixtureNow).stale, true);
    assert.equal(parseFleet({}, '', null, fixtureNow).available, false);
});
test('secret output boundary strips raw fields and sanitizes display metadata and PR links', async () => {
    const secret = 'never-forward';
    const malicious = sourceAgentSchema.parse({ ...agent('unsafe', { title: 'Task https://user:never-forward@example.test/x TOKEN=never-forward ghp_never-forward',
        labels: { role: 'password=never-forward', deliverable: 'Widget api_key=never-forward', 'random-token': secret } }),
        lastError: secret, prompt: secret, env: { TOKEN: secret }, persistence: { sessionId: secret },
        pendingPermissions: [{ prompt: secret, description: secret, input: { TOKEN: secret } }] });
    const service = makeService({ load: async () => projectData([malicious]), prs: async () => [{ ...pr,
        title: 'Fix Bearer never-forward', headRefName: 'TOKEN=never-forward', url: `https://user:never-forward@github.com/example/alpha/pull/${pr.number}` }] });
    service.get(); await service.idle(); const result = service.get(), serialized = JSON.stringify(result);
    assert.ok(!serialized.includes(secret)); assert.ok(!serialized.includes('/example/')); assert.ok(!serialized.includes('lastError'));
    assert.equal(result.projects[0].prs.items[0].url, null); assert.equal(result.projects[0].work[0].roles[0].role, 'unknown');
    for (const url of [`${pr.url}?token=never-forward`, pr.url.replace('github.com', 'evil.test'), pr.url.replace('https:', 'http:')])
        assert.equal(summarizePullRequests([{ ...pr, url }])[0].url, null);
    assert.equal(display('TOKEN=never-forward'), '[redacted]');
});

function sdk(rows, extra = {}) {
    return { hosts: { list: async () => ({ self: { serverId: 'this-host' } }) },
        projects: { list: async () => ({ projects: [] }) },
        workspaces: { list: async () => ({ entries: [], pageInfo: { hasMore: false } }) },
        agents: { list: async options => {
            const start = Number(options.page.cursor ?? 0), end = start + options.page.limit;
            return { entries: rows.slice(start, end).map(a => ({ agent: a })), pageInfo: { hasMore: end < rows.length, nextCursor: end < rows.length ? String(end) : null } };
        } }, ...extra };
}
test('SDK paginates over 200 agents and workspaces; excludes foreign host parent IDs', async () => {
    const rows = Array.from({ length: 451 }, (_, n) => agent('agent-' + n));
    rows[0].labels = { 'paseo.parent-agent-id': 'agent-1', 'paseo.parent-server-id': 'other-host' };
    rows[1].labels = { 'paseo.parent-agent-id': 'agent-2', 'paseo.parent-server-id': 'this-host' };
    let pages = 0, wsPages = 0;
    const api = sdk(rows);
    const list = api.agents.list;
    api.agents.list = async options => { pages++; assert.equal(options.page.limit, 200); assert.equal(options.includeBackground, true); return list(options); };
    api.workspaces.list = async options => { wsPages++; const page = Number(options.page.cursor ?? 0);
        return { entries: [{ id: 'workspace-' + page, projectRootPath: '/example/alpha', projectDisplayName: 'Alpha', name: 'Task' }], pageInfo: { hasMore: page < 2, nextCursor: String(page + 1) } }; };
    const result = await loadLocal(api, async () => { throw Error('CLI should not be used'); });
    assert.equal(result.agents.length, 451); assert.equal(pages, 3); assert.equal(wsPages, 3);
    assert.equal(result.agents[0].labels['paseo.parent-agent-id'], undefined);
    assert.equal(result.agents[1].labels['paseo.parent-agent-id'], 'agent-2');
    assert.equal(rows[0].labels['paseo.parent-agent-id'], 'agent-1');
});
test('SDK reports background fallback explicitly and uses permission CLI only when snapshot field absent', async () => {
    const api = sdk([agent('one', { pendingPermissions: undefined }), agent('two')]);
    const list = api.agents.list; let calls = 0;
    api.agents.list = async options => { if (options.includeBackground) throw Error('unsupported'); return list(options); };
    const result = await loadLocal(api, async (file, args) => { calls++; assert.equal(file, 'paseo'); assert.deepEqual(args, ['permit', 'ls', '--json']); return JSON.stringify([{ agentId: 'one', prompt: 'never-forward' }]); });
    assert.equal(calls, 1); assert.equal(result.agents[0].pendingPermissions.length, 1); assert.equal(result.agents[1].pendingPermissions.length, 0);
    assert.ok(result.warnings.some(w => w.includes('Background')));
    assert.ok(!JSON.stringify(result).includes('never-forward'));
});
test('rejects broken pagination instead of quietly truncating agents', async () => {
    const api = sdk([]); api.agents.list = async () => ({ entries: [], pageInfo: { hasMore: true, nextCursor: 'same' } });
    await assert.rejects(loadLocal(api, async () => '[]'));
});
test('archived cwd history does not consume the live repository lookup budget', async () => {
    const historical = Array.from({ length: 300 }, (_, n) => agent('archived-' + n, { cwd: '/example/historical-' + n, archivedAt: '2026-11-01T00:00:00Z' }));
    let lookups = 0;
    const service = makeService({ load: async () => projectData([...historical, agent('active')]),
        repository: async cwd => { lookups++; return repositories.get(cwd); } });
    service.get(); await service.idle();
    assert.equal(service.get().error, null); assert.equal(service.get().projects.length, 1); assert.equal(lookups, 1);
});
test('orders needs-owner, recent errors, active and quiet projects with alphabetical ties', () => {
    const names = ['Zulu owner', 'Yankee permissions', 'Xray error', 'Whiskey active', 'Alpha quiet', 'Beta quiet'];
    const repos = new Map(names.map(name => [name, { key: name, cwd: name, name, git: true }]));
    const rows = names.map((name, n) => agent('priority-' + n, { cwd: name,
        requiresAttention: n === 0, pendingPermissions: n === 1 ? [null] : [],
        status: n === 2 ? 'error' : n === 3 ? 'running' : 'idle' }));
    assert.deepEqual(groupProjects(rows, repos, [], [], [], fixtureNow).cards.map(p => p.name),
        ['Yankee permissions', 'Zulu owner', 'Xray error', 'Whiskey active', 'Alpha quiet', 'Beta quiet']);
});
test('PR enrichment reorders passing-to-failing CI below needs-owner and reapplies cached urgency after local refresh', async () => {
    let now = fixtureNow, failing = false, calls = 0;
    const rows = [agent('alpha'), agent('beta', { cwd: '/example/beta' }), agent('owner', { cwd: '/example/operations', requiresAttention: true })];
    const service = makeService({ load: async () => projectData(rows), now: () => now,
        prs: async repo => { calls++; return [{ ...pr, statusCheckRollup: [{ status: 'COMPLETED', conclusion: failing && repo.name === 'Beta' ? 'FAILURE' : 'SUCCESS' }] }]; } });
    service.get(); await service.idle();
    assert.deepEqual(service.get().projects.map(p => p.name), ['Main Orchestrator', 'Alpha', 'Beta']);
    failing = true;
    service.get({ refresh: true }); await service.idle();
    assert.deepEqual(service.get().projects.map(p => p.name), ['Main Orchestrator', 'Beta', 'Alpha']);
    const afterPr = calls;
    now += LOCAL_TTL + 1;
    service.get(); await service.idle();
    assert.equal(calls, afterPr);
    assert.deepEqual(service.get().projects.map(p => p.name), ['Main Orchestrator', 'Beta', 'Alpha']);
    failing = false;
    service.get({ refresh: true }); await service.idle();
    assert.deepEqual(service.get().projects.map(p => p.name), ['Main Orchestrator', 'Alpha', 'Beta']);
});
test('mixed work groups retain all lifecycle status counts independently of priority and role counts', () => {
    const labels = { role: 'Implementer', deliverable: 'Mixed delivery' };
    const rows = [...Array.from({ length: 10 }, (_, n) => agent('running-' + n, { status: 'running', labels })),
        agent('error', { status: 'error', labels }), agent('idle', { status: 'idle', labels })];
    rows[0].pendingPermissions = [null];
    const group = groupProjects(rows, repositories, [], [], [], fixtureNow).cards[0].work[0];
    assert.equal(group.status, 'permission');
    assert.deepEqual(group.statusCounts, [{ status: 'error', count: 1 }, { status: 'running', count: 10 }, { status: 'idle', count: 1 }]);
    assert.deepEqual(group.roles, [{ role: 'Implementer', count: 12 }]);
    assert.equal(group.statusCounts.reduce((sum, s) => sum + s.count, 0), group.agents.length);
});
for (const failure of ['page2', 'over-limit']) {
    test(`workspace ${failure} failure retains complete snapshot, coverage and timestamp without partial projects`, async () => {
        const api = sdk([agent('complete-agent')]);
        let broken = false, workspaceCalls = 0, now = fixtureNow;
        api.workspaces.list = async options => {
            workspaceCalls++;
            const page = Number(options.page.cursor ?? 0);
            if (!broken) return { entries: [{ id: 'complete-workspace', projectRootPath: '/example/alpha', projectDisplayName: 'Alpha complete', name: 'Complete workspace' }], pageInfo: { hasMore: false } };
            if (failure === 'page2' && page === 1) throw Error('TOKEN=never-forward');
            return { entries: [{ id: 'partial-' + page, projectRootPath: '/example/partial-' + page, projectDisplayName: 'Partial project ' + page, name: 'Partial workspace' }],
                pageInfo: { hasMore: true, nextCursor: String(page + 1) } };
        };
        const service = makeService({ load: () => loadLocal(api, async () => '[]'), now: () => now });
        service.get(); await service.idle(); const complete = service.get();
        assert.equal(complete.error, null); assert.equal(complete.projects.length, 1);
        assert.equal(complete.projects[0].workspaces[0].id, 'complete-workspace');
        broken = true; now += LOCAL_TTL + 1; workspaceCalls = 0;
        service.get(); await service.idle(); const failed = service.get();
        assert.ok(failed.error?.includes('Workspace'));
        assert.equal(failed.fetchedAt, complete.fetchedAt);
        assert.deepEqual(failed.projects, complete.projects);
        assert.deepEqual(failed.warnings, complete.warnings);
        assert.equal(workspaceCalls, failure === 'page2' ? 2 : 25);
        assert.ok(!JSON.stringify(failed).includes('Partial')); assert.ok(!JSON.stringify(failed).includes('never-forward'));
    });
}
test('initial workspace read failure publishes a clear error with no partial agent/project coverage', async () => {
    const api = sdk([agent('partial-agent')]);
    api.workspaces.list = async () => { throw Error('TOKEN=never-forward'); };
    const service = makeService({ load: () => loadLocal(api, async () => '[]') });
    service.get(); await service.idle(); const failed = service.get();
    assert.ok(failed.error?.includes('Workspace')); assert.equal(failed.fetchedAt, null);
    assert.deepEqual(failed.projects, []); assert.equal(failed.refreshing, false);
    assert.ok(!JSON.stringify(failed).includes('never-forward'));
});
