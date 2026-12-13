import {test} from 'node:test';
import assert from 'node:assert/strict';
import {fixture} from './fixture.ts';
import {parseReport, rangeSchema} from './report.ts';
import {summarize} from './summary.ts';
test('accepts script envelope and direct report; allows additions, rejects invalid facts',()=>{
 assert.equal(parseReport({snapshot:fixture,extra:1}).facts.length,4);
 assert.equal(parseReport({...fixture,extra:'forward compatible'}).totalCost,16);
 assert.throws(()=>parseReport({...fixture,facts:[{...fixture.facts[0],cost:'bad'}]}));
 assert.throws(()=>rangeSchema.parse({since:'2026-02-30',until:'2026-03-01'}));
 assert.throws(()=>rangeSchema.parse({since:'2026-11-09',until:'2026-11-01'}));
});
test('project filter reconciles daily, role, model and delivery totals; fills zero days',()=>{
 const all=summarize(fixture,'all'); assert.equal(all.total,16); assert.equal(all.days.length,7); assert.equal(all.average,16/7);
 assert.equal(all.cheapShare,25); assert.equal(all.deliverables[0].agents,2);
 const p=summarize(fixture,'Example Studio'); assert.equal(p.total,12); assert.equal(p.deliverables.length,1);
 for(const values of [p.roles,p.models,p.days.map(d=>({cost:d.total}))]) assert.equal(values.reduce((s,x)=>s+x.cost,0),12);
 assert.equal(p.multiCost,12); assert.equal(p.singleCost,0);
});
test('uses top-level facts; optional coverage and deliverable metadata do not gate views',()=>{
 const {facts,coverage,deliverables,...snapshot}=fixture;
 const report=parseReport({snapshot,facts,markdown:'ignored'});
 assert.equal(report.facts.length,4);assert.equal(report.coverage,undefined);
 const derived=summarize(report,'Example Studio');assert.equal(derived.deliverables[0].totalCost,12);assert.equal(derived.deliverables[0].agents,null);
 assert.equal(derived.deliverables[0].costByRole.Lead,8);
 const conflicting=parseReport({snapshot:{...fixture,facts:[]},facts});assert.equal(conflicting.facts.length,4);
 const badMetadata=summarize({...fixture,deliverables:fixture.deliverables.map(d=>({...d,totalCost:999,costByRole:{wrong:999}}))},'Example Studio');
 assert.equal(badMetadata.deliverables[0].totalCost,12);assert.equal(badMetadata.deliverables[0].costByRole.Lead,8);
});
test('synthetic seven-day script envelope reconciles fact-derived views',async()=>{
 const {readFile}=await import('node:fs/promises');
 const raw=JSON.parse(await readFile(new URL('./fixture.synthetic.json',import.meta.url),'utf8'));
 assert.equal(raw.markdown,undefined);
 const r=parseReport(raw),s=summarize(r,'all');
 assert.ok(r.facts.length>0);assert.equal(s.days.length,7);
 assert.ok(Math.abs(s.total-r.totalCost)<0.001);
 for(const xs of [s.days.map(d=>({cost:d.total})),s.roles,s.models]) assert.ok(Math.abs(xs.reduce((n,x)=>n+x.cost,0)-s.total)<0.001);
 const deliveryCost=s.deliverables.reduce((n,d)=>n+d.totalCost,0);
 assert.ok(Math.abs(deliveryCost-r.facts.filter(f=>f.deliverable).reduce((n,f)=>n+f.cost,0))<0.001);
 for(const project of s.projects){const p=summarize(r,project);assert.ok(p.deliverables.every(d=>d.project===project));}
});
