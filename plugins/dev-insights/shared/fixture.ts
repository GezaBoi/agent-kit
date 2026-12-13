// Synthetic aggregate data only. No machine usage or conversation data.
import type { Report } from './report.ts';
export const fixture: Report = { since: '2026-11-03', until: '2026-11-09', totalCost: 16,
    facts: [
        { day: '2026-11-03', project: 'Example Studio', deliverable: 'Example Studio|label:insights', deliverableName: 'insights', role: 'Lead', provider: 'codex', model: 'gpt-6-astra', calls: 1, tokens: 1000, cost: 8 },
        { day: '2026-11-04', project: 'Example Studio', deliverable: 'Example Studio|label:insights', deliverableName: 'insights', role: 'Implementer', provider: 'codex', model: 'gpt-6-luna', calls: 2, tokens: 2000, cost: 4 },
        { day: '2026-11-04', project: 'Example', deliverable: 'Example|root:abc', deliverableName: 'Release', role: 'Focused Worker', provider: 'codex', model: 'gpt-6-sol', calls: 1, tokens: 1000, cost: 3 },
        { day: '2026-11-09', project: 'unknown', deliverable: null, deliverableName: null, role: 'unknown', provider: 'claude', model: 'opus', calls: 1, tokens: 100, cost: 1 },
    ],
    deliverables: [{ name: 'insights', project: 'Example Studio', agents: 2, totalCost: 12, costByRole: { Lead: 8, Implementer: 4 } }, { name: 'Release', project: 'Example', agents: 1, totalCost: 3, costByRole: { 'Focused Worker': 3 } }],
    coverage: { explicitRoleAgentsPercent: 75, parentLinkedAgentsPercent: 50, unattributedCost: 1, multiAgentDeliverables: { count: 1, cost: 12 }, singleAgentDeliverables: { count: 1, cost: 3 } },
};
