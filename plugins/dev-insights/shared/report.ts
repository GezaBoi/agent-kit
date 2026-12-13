import { defineRpc } from '@getpaseo/plugin';
import { z } from 'zod';
export const dateSchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/).refine(s => { const d = new Date(s + 'T00:00:00Z'); return !Number.isNaN(d.valueOf()) && d.toISOString().slice(0, 10) === s; }, 'Use a valid YYYY-MM-DD date');
const cost = z.number().finite().nonnegative();
const count = z.number().int().nonnegative();
const split = z.object({ count, cost });
export const factSchema = z.object({ day: dateSchema, project: z.string(), deliverable: z.string().nullable(), deliverableName: z.string().nullable(), role: z.string(), provider: z.string(), model: z.string(), calls: count, tokens: count, cost });
export const reportSchema = z.object({
    since: dateSchema, until: dateSchema, totalCost: cost, facts: z.array(factSchema),
    deliverables: z.array(z.object({ name: z.string(), project: z.string(), agents: count, totalCost: cost, costByRole: z.record(z.string(), cost) })).default([]),
    coverage: z.object({ explicitRoleAgentsPercent: z.number().min(0).max(100), parentLinkedAgentsPercent: z.number().min(0).max(100), unattributedCost: z.number().finite(), multiAgentDeliverables: split, singleAgentDeliverables: split }).partial().optional(),
});
export const rangeSchema = z.object({ since: dateSchema, until: dateSchema, refresh: z.boolean().default(false) }).refine(v => v.since <= v.until, 'Since must be on or before until');
export const resultSchema = z.object({ report: reportSchema.nullable(), fetchedAt: z.string().nullable(), error: z.string().nullable() });
export const reportRpc = defineRpc({ name: 'delivery.report', input: rangeSchema, output: resultSchema });
export type Report = z.infer<typeof reportSchema>;
export type Range = z.infer<typeof rangeSchema>;
export type ReportResult = z.infer<typeof resultSchema>;
export function parseReport(value: unknown): Report {
    const envelope = z.object({ snapshot: z.record(z.string(), z.unknown()), facts: z.unknown().optional() }).safeParse(value);
    return reportSchema.parse(envelope.success ? { ...envelope.data.snapshot, facts: envelope.data.facts ?? envelope.data.snapshot.facts } : value);
}
