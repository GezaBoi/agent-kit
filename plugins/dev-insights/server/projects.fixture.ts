import type { SourceAgent, Repository } from './project-model.ts';

// Entirely synthetic. No host records, prompts or permission payloads.
export const fixtureNow = Date.parse('2026-11-10T12:00:00Z');
export function agent(id: string, extra: Partial<SourceAgent> = {}): SourceAgent {
    return { id, cwd: '/example/alpha', title: 'Worker ' + id, status: 'idle', labels: {},
        updatedAt: '2026-11-10T11:00:00Z', pendingPermissions: [], ...extra };
}
export const repositories = new Map<string, Repository>([
    ['/example/alpha', { key: '/example/alpha/.git', cwd: '/example/alpha', name: 'Alpha', git: true }],
    ['/example/alpha-task', { key: '/example/alpha/.git', cwd: '/example/alpha-task', name: 'Alpha', git: true }],
    ['/example/beta', { key: '/example/beta/.git', cwd: '/example/beta', name: 'Beta', git: true }],
    ['/example/operations', { key: '/example/operations/.git', cwd: '/example/operations', name: 'Main Orchestrator', git: true }],
]);
export const agents = [
    agent('main', { cwd: '/example/operations', title: 'Main Orchestrator', labels: { role: 'main-orchestrator' } }),
    agent('alpha-owner', { title: 'Orchestrator · Alpha', requiresAttention: true, labels: { role: 'Orchestrator', 'paseo.parent-agent-id': 'main' } }),
    agent('lead', { labels: { role: 'Lead', deliverable: 'Delivery A', 'paseo.parent-agent-id': 'alpha-owner' } }),
    agent('worker', { cwd: '/example/alpha-task', status: 'running', labels: { role: 'Implementer', deliverable: 'Delivery A', 'paseo.parent-agent-id': 'lead' } }),
    agent('reviewer', { cwd: '/example/beta', status: 'error', labels: { role: 'Code Reviewer', deliverable: 'Delivery A', 'paseo.parent-agent-id': 'worker' } }),
    agent('beta-worker', { cwd: '/example/beta', title: 'Unlabelled task' }),
    agent('permission', { labels: { role: 'Scout' }, pendingPermissions: [null] }),
    agent('closed', { status: 'closed' }),
    agent('archived', { archivedAt: '2026-11-09T00:00:00Z' }),
];
const syntheticChangeTitle = 'Improve fixture widget';
const syntheticChangeNumber = syntheticChangeTitle.length;
export const pr = { number: syntheticChangeNumber, title: syntheticChangeTitle, headRefName: 'feature/widget', isDraft: false, reviewDecision: 'APPROVED',
    statusCheckRollup: [{ status: 'COMPLETED', conclusion: 'SUCCESS' }], url: `https://github.com/example/alpha/pull/${syntheticChangeNumber}`, updatedAt: '2026-11-10T11:00:00Z' };
