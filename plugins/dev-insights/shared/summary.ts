import type { Report } from './report.ts';
export const roleOrder = ['Orchestrator', 'Main Orchestrator', 'Lead', 'Implementer', 'Focused Worker', 'Code Reviewer', 'Risk Reviewer', 'Scout', 'Watcher', 'others', 'unknown'];
export const money = (n: number) => '$' + n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
export const roleGroup = (r: string) => roleOrder.includes(r) ? r : !r || r.toLowerCase() === 'unknown' ? 'unknown' : 'others';
const sum = (xs: {
    cost: number;
}[]) => xs.reduce((s, x) => s + x.cost, 0);
export function summarize(report: Report, project: string) {
    const facts = report.facts.filter(f => project === 'all' || f.project === project);
    const total = sum(facts);
    const dayMap = new Map<string, Map<string, number>>();
    // Dates in the report are inclusive calendar days in the report host’s timezone.
    for (let d = new Date(report.since + 'T00:00:00Z'); d.toISOString().slice(0, 10) <= report.until; d.setUTCDate(d.getUTCDate() + 1))
        dayMap.set(d.toISOString().slice(0, 10), new Map());
    const roles = roleOrder.map(name => ({ name, cost: sum(facts.filter(f => roleGroup(f.role) === name)) }));
    const modelMap = new Map<string, number>();
    for (const f of facts) {
        const ps = dayMap.get(f.day);
        if (ps)
            ps.set(f.project, (ps.get(f.project) ?? 0) + f.cost);
        const key = f.provider + ' / ' + f.model;
        modelMap.set(key, (modelMap.get(key) ?? 0) + f.cost);
    }
    const days = [...dayMap].map(([day, projects]) => ({ day, projects: [...projects].map(([name, cost]) => ({ name, cost })), total: [...projects.values()].reduce((s, c) => s + c, 0) }));
    // Facts own costs and grouping. Snapshot metadata supplies agent counts only.
    const grouped = new Map<string, {id:string;name:string;project:string;totalCost:number;costByRole:Record<string,number>;agents:number|null}>();
    for (const f of facts) {
        if (!f.deliverable) continue;
        const key=JSON.stringify([f.project,f.deliverable]);
        const d=grouped.get(key) ?? {id:f.deliverable,name:f.deliverableName ?? f.deliverable,project:f.project,totalCost:0,costByRole:{},agents:null};
        d.totalCost+=f.cost;d.costByRole[f.role]=(d.costByRole[f.role]??0)+f.cost;grouped.set(key,d);
    }
    const deliverables=[...grouped.values()].sort((a,b)=>b.totalCost-a.totalCost);
    for (const d of deliverables) {
        const matches=report.deliverables.filter(m=>m.name===d.name && m.project===d.project);
        const exact=matches.filter(m=>Math.abs(m.totalCost-d.totalCost)<0.001);
        const match=matches.length===1 ? matches[0] : exact.length===1 ? exact[0] : undefined;
        d.agents=match?.agents??null;
    }
    return { maxDay: days.reduce((m, d) => Math.max(m, d.total), 0), maxRole: roles.reduce((m, r) => Math.max(m, r.cost), 0), total, average: total / (days.length || 1), days, roles, models: [...modelMap].map(([name, cost]) => ({ name, cost })).sort((a, b) => b.cost - a.cost), deliverables,
        projects: [...new Set(report.facts.map(f => f.project))].sort(),
        cheapShare: total ? 100 * sum(facts.filter(f => /luna|sonnet|minimax/i.test(f.model))) / total : 0,
        multiCost: deliverables.filter(d => d.agents!==null && d.agents > 1).reduce((s, d) => s + d.totalCost, 0),
        unknownAgentCost:deliverables.filter(d=>d.agents===null).reduce((s,d)=>s+d.totalCost,0),
        singleCost: deliverables.filter(d => d.agents!==null && d.agents <= 1).reduce((s, d) => s + d.totalCost, 0),
    };
}
