import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createReportService} from './report.ts';
import {fixture} from '../shared/fixture.ts';
const input={since:fixture.since,until:fixture.until,refresh:false};
test('caches ranges for 15 minutes, refresh bypasses, failures preserve dated data',async()=>{
 let calls=0, now=1000, fail=false;
 const service=createReportService(async()=>{calls++;if(fail)throw Error('secret stderr');return JSON.stringify({snapshot:fixture});},()=>now);
 const first=await service.get(input); assert.equal(calls,1); assert.equal(first.error,null);
 await service.get(input); assert.equal(calls,1);
 now+=900001; await service.get(input); assert.equal(calls,2);
 fail=true; const bad=await service.get({...input,refresh:true}); assert.equal(calls,3); assert.equal(bad.report.totalCost,16); assert.ok(bad.fetchedAt); assert.ok(bad.error); assert.ok(!bad.error.includes('secret'));
 assert.ok((await service.get(input)).error);
 const other=await service.get({...input,since:'2026-11-02',refresh:true}); assert.equal(other.report,null);
});
test('serializes all ranges and coalesces equivalent concurrent requests',async()=>{
 let active=0,max=0,calls=0;
 const service=createReportService(async()=>{calls++;active++;max=Math.max(max,active);await new Promise(r=>setTimeout(r,10));active--;return JSON.stringify(fixture);});
 await Promise.all([service.get(input),service.get(input),service.get({...input,since:'2026-11-02'})]);
 assert.equal(calls,2);assert.equal(max,1);
});

test('fixed report command and RPC accept Claude-only, Codex-only, and mixed sources', async () => {
    const { mkdtemp, rm, writeFile } = await import('node:fs/promises');
    const { tmpdir } = await import('node:os');
    const { join } = await import('node:path');
    const { runReport } = await import('./report.ts');
    const directory = await mkdtemp(join(tmpdir(), 'dev-insights-fixture-'));
    try {
        const launcher = join(directory, 'fixture-agent-kit');
        for (const providers of [['claude'], ['codex'], ['claude', 'codex']]) {
            const facts = fixture.facts.filter(fact => providers.includes(fact.provider));
            const response = { snapshot: { ...fixture, facts, agents: [{ id: 'hidden-fixture' }] } };
            const expected = ['usage', 'report', '--since', input.since, '--until', input.until, '--format', 'json'];
            const script = [
                '#!/usr/bin/env node',
                `const expected = ${JSON.stringify(expected)};`,
                'if (JSON.stringify(process.argv.slice(2)) !== JSON.stringify(expected)) process.exit(2);',
                `console.log(JSON.stringify(${JSON.stringify(response)}));`,
            ].join('\n');
            await writeFile(launcher, script, { mode: 0o700 });
            const service = createReportService(range => runReport(range, undefined, launcher));
            const result = await service.get(input);
            assert.equal(result.error, null);
            assert.deepEqual(new Set(result.report.facts.map(fact => fact.provider)), new Set(providers));
            assert.equal(result.report.agents, undefined);
        }
    } finally {
        await rm(directory, { recursive: true, force: true });
    }
});
