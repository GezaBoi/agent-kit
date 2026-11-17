"""Stubbed Paseo boundary tests; never message or change real agents."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'))

class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='agent-kit-notification-'); self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name); self.bin=self.base/'bin'; self.bin.mkdir()
        self.agents=self.base/'agents.json'; self.calls=self.base/'calls.jsonl'
        self.agents.write_text(json.dumps({'target':{'Id':'target','Status':'idle','Archived':False,'ParentAgentId':'owner'},
                                           'owner':{'Id':'owner','Status':'idle','Archived':False}}))
        stub=self.bin/'paseo'; stub.write_text('''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
args=sys.argv[1:]
with open(os.environ['NOTIFY_CALLS'],'a') as f: f.write(json.dumps(args)+'\\n')
if args[0]=='inspect':
    failures=Path(os.environ['NOTIFY_AGENTS']+'.fail')
    if failures.exists():
        count=int(failures.read_text())
        if count:
            failures.write_text(str(count-1)); print('daemon unavailable',file=sys.stderr); raise SystemExit(1)
    data=json.loads(Path(os.environ['NOTIFY_AGENTS']).read_text()).get(args[1])
    if data is None: raise SystemExit(1)
    print(json.dumps(data))
elif args[0]=='send':
    if os.environ.get('NOTIFY_RESUME_SUPPORTED')=='1':
        path=Path(os.environ['NOTIFY_AGENTS']); agents=json.loads(path.read_text()); agents[args[1]].update(Archived=False,Status='idle'); path.write_text(json.dumps(agents))
    print('Message queued')
    raise SystemExit(int(os.environ.get('NOTIFY_SEND_EXIT','0')))
else: raise SystemExit(2)
'''); stub.chmod(0o755)
        self.env={**os.environ,'PATH':str(self.bin)+':'+os.environ['PATH'],'HEAVY_STATE_DIR':str(self.base/'state'),
            'NOTIFY_CALLS':str(self.calls),'NOTIFY_AGENTS':str(self.agents),'HEAVY_SCHEDULER':'',
            'AGENT_KIT_NOTIFY_RESUME_WAIT':'0','AGENT_KIT_NOTIFY_PROBE_WINDOW':'.15','HEAVY_LOG_DIR':str(self.base/'logs'),'AGENT_KIT_CONFIG_HOME':str(self.base/'config')}
        self.patch=patch.dict(os.environ,self.env); self.patch.start(); self.addCleanup(self.patch.stop)
    def module(self):
        import notifications
        return notifications
    def change(self,key,**values):
        data=json.loads(self.agents.read_text()); data.setdefault(key,{}).update(values); self.agents.write_text(json.dumps(data))
    def sends(self):
        return [row for row in map(json.loads,self.calls.read_text().splitlines()) if row[0]=='send'] if self.calls.exists() else []
    def test_parent_fallback_is_recorded_at_submit_and_used_after_archive(self):
        mod=self.module(); identifier=mod.register('heavy','target',log='job.log')
        self.change('target',Status='closed',Archived=True,ParentAgentId='some-new-owner')
        self.assertTrue(mod.deliver(identifier,'Exit code: 0'))
        self.assertEqual(len(self.sends()),1); self.assertEqual(self.sends()[0][1],'owner')
        self.assertIn('--no-wait',self.sends()[0]); self.assertIn('target',self.sends()[0][2])
        self.assertTrue(mod.deliver(identifier,'Do not resend'))
        self.assertEqual(len(self.sends()),1)
    def test_missing_targets_and_send_failure_are_durable_orphans(self):
        mod=self.module(); identifier=mod.register('pr-watch','target',fallback='owner')
        self.change('target',Status='closed',Archived=True); self.change('owner',Status='closed',Archived=True)
        self.assertFalse(mod.deliver(identifier,'Preserve this result'))
        self.assertEqual(len(self.sends()),0)
        status=mod.status(); self.assertEqual(len(status['orphaned']),1)
        self.assertIn('Preserve this result',status['orphaned'][0]['report'])
        self.change('target',Status='idle',Archived=False); self.change('owner',Status='idle',Archived=False)
        second=mod.register('heavy','target')
        with patch.dict(os.environ,{'NOTIFY_SEND_EXIT':'1'}): self.assertFalse(mod.deliver(second,'Error report'))
        self.assertEqual([x[1] for x in self.sends()],['target','owner'])
        self.assertFalse(mod.deliver(second,'No automatic retry')); self.assertEqual(len(self.sends()),2)
    def test_closed_persistent_runtime_resumes_via_send_and_keeps_provenance(self):
        mod=self.module(); self.change('target',Status='closed',Capabilities={'Persistence':True})
        identifier=mod.register('heavy','target')
        with patch.dict(os.environ,{'NOTIFY_RESUME_SUPPORTED':'1'}): self.assertTrue(mod.deliver(identifier,'Resume with result'))
        self.assertEqual(self.sends()[0][1],'target')
    def test_heavy_background_pending_status_fallback_and_completion(self):
        release=self.base/'release'
        script='from pathlib import Path; import time\np=Path('+repr(str(release))+')\nwhile not p.exists(): time.sleep(.02)\nprint("completed")'
        p=subprocess.run([str(ROOT/'tools/heavy'),'install','--background','--notify','target','--notify-fallback','owner','--',sys.executable,'-c',script],env=self.env,text=True,capture_output=True)
        self.assertEqual(p.returncode,0,p.stderr); result=json.loads(p.stdout)
        self.addCleanup(release.touch)
        self.assertIn('notification',result)
        report=subprocess.run([str(ROOT/'tools/heavy'),'status'],env=self.env,text=True,capture_output=True)
        self.assertEqual(len(json.loads(report.stdout)['notifications']['pending']),1)
        self.change('target',Status='closed',Archived=True)
        release.touch()
        for _ in range(200):
            rows=list((self.base/'state/notifications').glob('*.json'))
            if rows and json.loads(rows[0].read_text())['state']=='accepted': break
            time.sleep(.02)
        self.assertEqual(self.sends()[0][1],'owner'); self.assertEqual(len(self.sends()),1)
        self.assertIn('Exit code: 0',self.sends()[0][2]); self.assertIn(result['log'],self.sends()[0][2])
    def test_pr_watch_uses_same_durable_fallback_path(self):
        gh=self.bin/'gh'; gh.write_text('''#!/usr/bin/env python3
import json,sys
print(json.dumps({'headRefOid':'abc'}) if sys.argv[1:3]==['pr','view'] else json.dumps([{'bucket':'pass','name':'CI'}]))
'''); gh.chmod(0o755)
        self.change('target',Status='closed',Archived=True)
        p=subprocess.run([str(ROOT/'tools/pr-watch'),'--repo','owner/repo','--pr','7','--notify','target','--notify-fallback','owner','--review-wait','0s','--timeout','0s'],env=self.env,text=True,capture_output=True)
        self.assertEqual(p.returncode,0,p.stderr); self.assertEqual(self.sends()[0][1],'owner')
        self.assertIn('Overall: pass',self.sends()[0][2])
        rows=[json.loads(p.read_text()) for p in (self.base/'state/notifications').glob('*.json')]
        self.assertEqual(rows[0]['kind'],'pr-watch'); self.assertEqual(rows[0]['state'],'accepted')

    def test_archived_persistent_recipient_is_never_sent(self):
        mod=self.module(); self.change('target',Status='closed',Archived=True,Capabilities={'Persistence':True})
        identifier=mod.register('heavy','target')
        with patch.dict(os.environ,{'NOTIFY_RESUME_SUPPORTED':'1'}): self.assertTrue(mod.deliver(identifier,'Restore and receive'))
        self.assertEqual([x[1] for x in self.sends()],['owner'])
    def test_archived_skip_routes_to_fallback_and_logs_both_outcomes(self):
        mod=self.module(); self.change('target',Status='closed',Archived=True,Capabilities={'Persistence':True})
        identifier=mod.register('heavy','target')
        self.assertTrue(mod.deliver(identifier,'Result after failed recovery'))
        self.assertEqual([x[1] for x in self.sends()],['owner'])
        row=json.loads((self.base/'state/notifications'/(identifier+'.json')).read_text())
        self.assertEqual(len(row['attempts']),2); self.assertEqual(row['recipient'],'owner')

    def row(self,identifier):
        return json.loads((self.base/'state/notifications'/(identifier+'.json')).read_text())
    def test_probe_failure_then_success_delivers(self):
        mod=self.module(); identifier=mod.register('heavy','target')
        Path(str(self.agents)+'.fail').write_text('1')
        with patch.dict(os.environ,{'AGENT_KIT_NOTIFY_PROBE_WINDOW':'1.5'}):
            self.assertTrue(mod.deliver(identifier,'Transient result'))
        self.assertEqual(self.sends()[0][1],'target')
        self.assertGreaterEqual(self.row(identifier)['attempts'][0]['probes'],2)
    def test_probe_failure_orphan_records_errors(self):
        mod=self.module(); identifier=mod.register('heavy','target')
        Path(str(self.agents)+'.fail').write_text('1000')
        self.assertFalse(mod.deliver(identifier,'Keep this report'))
        row=self.row(identifier)
        self.assertEqual(row['state'],'orphaned'); self.assertFalse(self.sends())
        self.assertEqual([a['route'] for a in row['attempts']],['target','fallback'])
        for attempt in row['attempts']:
            self.assertIn('probe failed after',attempt['reason']); self.assertIn('daemon unavailable',attempt['reason'])
        self.assertIn('daemon unavailable',row['reason'])
    def test_escalation_walks_archived_parent_to_grandparent(self):
        mod=self.module(); identifier=mod.register('heavy','target')
        self.change('target',Archived=True,Capabilities={'Persistence':True})
        self.change('owner',Archived=True,ParentAgentId='grandparent')
        self.change('grandparent',Status='idle',ParentAgentId='higher')
        self.assertTrue(mod.deliver(identifier,'Successful build'))
        self.assertEqual([a[1] for a in self.sends()],['grandparent'])
        self.assertIn('ORPHANED completion for target, escalated:',self.sends()[0][2])
        self.assertEqual(self.row(identifier)['attempts'][-1]['route'],'escalation')
    def test_interim_does_not_escalate(self):
        mod=self.module(); identifier=mod.register('heavy','target')
        self.change('target',Archived=True); self.change('owner',Archived=True,ParentAgentId='grandparent')
        self.change('grandparent',Status='idle')
        self.assertFalse(mod.interim(identifier,'Interim'))
        self.assertFalse(self.sends()); self.assertEqual(self.row(identifier)['state'],'pending')
    def test_status_warning_and_redeliver_cli(self):
        mod=self.module(); identifier=mod.register('heavy','target')
        self.change('target',Archived=True); self.change('owner',Archived=True)
        self.assertFalse(mod.deliver(identifier,'Stored report'))
        path=self.base/'state/notifications'/(identifier+'.json'); before=path.read_bytes()
        result=subprocess.run([str(ROOT/'tools/heavy'),'status'],env=self.env,text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('WARNING: 1 orphaned notification(s)',result.stderr)
        for text in (identifier,'target','age','archived'): self.assertIn(text,result.stderr)
        self.assertEqual(path.read_bytes(),before); json.loads(result.stdout)
        self.change('target',Archived=False)
        result=subprocess.run([str(ROOT/'tools/heavy'),'notify-redeliver',identifier],env=self.env,text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(self.row(identifier)['state'],'accepted')
        self.assertEqual(self.sends()[0][2],'Stored report')

    def test_probe_errors_are_distinct_from_agent_rows(self):
        mod=self.module()
        for text in ('broken json','[]','{}'):
            with self.subTest(text=text), patch.object(mod.subprocess,'run',return_value=subprocess.CompletedProcess([],0,text,'')):
                with self.assertRaises(mod.ProbeError): mod.inspect('target')
        for error in (OSError('unavailable'),subprocess.TimeoutExpired('paseo',15)):
            with self.subTest(error=error), patch.object(mod.subprocess,'run',side_effect=error):
                with self.assertRaises(mod.ProbeError): mod.inspect('target')
    def test_escalation_stops_at_three_hops_and_skips_nonpersistent(self):
        mod=self.module(); identifier=mod.register('heavy','target')
        self.change('target',Archived=True)
        self.change('owner',Status='closed',ParentAgentId='one')
        for name,parent in (('one','two'),('two','three'),('three','four')):
            self.change(name,Status='closed',ParentAgentId=parent)
        self.change('four',Status='idle')
        self.assertFalse(mod.deliver(identifier,'Result'))
        self.assertFalse(self.sends())
        attempts=self.row(identifier)['attempts']
        self.assertEqual([a['recipient'] for a in attempts],['target','owner','one','two','three'])
        self.assertIn('not persistent',attempts[-1]['reason'])
    def test_status_probe_failure_does_not_declare_orphan(self):
        mod=self.module(); mod.register('heavy','target')
        Path(str(self.agents)+'.fail').write_text('1000')
        self.assertEqual(len(mod.status()['pending']),1)
    def test_redeliver_rejects_accepted_record(self):
        mod=self.module(); identifier=mod.register('heavy','target')
        self.assertTrue(mod.deliver(identifier,'Result'))
        with self.assertRaises(ValueError): mod.redeliver(identifier)
        self.assertEqual(len(self.sends()),1)
