"""Real CLI/store tests: local state, provenance, lifecycle and concurrent writers."""
import concurrent.futures
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

class FrictionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agent-kit-friction-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.env = {**os.environ, 'XDG_STATE_HOME': str(self.base/'state'),
                    'AGENT_KIT_CONFIG_HOME': str(self.base/'config')}
        self.env.pop('AGENT_KIT_FRICTION_DIR', None)
    def cli(self, *args, ok=True, cwd=None):
        p = subprocess.run([str(ROOT/'agent-kit'), 'friction', *args], cwd=cwd or self.base,
                           env=self.env, text=True, capture_output=True)
        if ok: self.assertEqual(p.returncode, 0, p.stderr)
        return p
    def add(self, *args, ok=True):
        return self.cli('--project','alpha','add','--what','CI queue blocked delivery',
                        '--cause','Unbounded heavy jobs',*args,ok=ok)
    def items(self, project='alpha'):
        return json.loads(self.cli('--project',project,'list','--format','json').stdout)
    def store(self):
        sys.path.insert(0, str(ROOT/'tools'))
        import friction_store
        self.clock = datetime(2026, 11, 9, tzinfo=timezone.utc)
        return friction_store.Store(self.base/'clock.jsonl','clock',clock=lambda:self.clock)
    def test_dedupe_preserves_occurrences_cost_and_explicit_replay(self):
        self.add('--lost-minutes','45','--agent-id','agent-a','--estimated-tokens','500',
                 '--estimated-usd','1.25','--occurrence-id','run-a')
        self.add('--what','CI queue blocked deliveries','--lost-minutes','30','--agent-id','agent-b')
        item = self.items()[0]
        self.assertEqual(item['count'],2)
        self.assertEqual(item['lost_minutes'],75)
        self.assertEqual(item['estimated_tokens'],500)
        self.assertEqual(item['estimated_usd'],1.25)
        self.assertEqual(set(item['agent_ids']),{'agent-a','agent-b'})
        self.add('--lost-minutes','45','--estimated-tokens','500','--occurrence-id','run-a')
        self.assertEqual(self.items()[0]['count'],2)
        self.add('--cause','A separate flaky test')
        self.assertEqual(len(self.items()),2)
    def test_thresholds_unknown_costs_and_scope(self):
        self.assertNotIn('FIX PROPOSAL DUE',self.add().stdout)
        self.assertNotIn('FIX PROPOSAL DUE',self.add().stdout)
        self.assertIn('FIX PROPOSAL DUE',self.add('--scope','kit').stdout)
        item=self.items()[0]; self.assertIsNone(item['estimated_usd']); self.assertEqual(item['scope'],'kit')
        self.assertIn('FIX PROPOSAL DUE',self.add('--id','slow','--lost-minutes','120').stdout)
        self.assertIn('FIX PROPOSAL DUE',self.add('--id','human','--human-interruption').stdout)
    def test_lifecycle_watch_recurrence_and_oneoff_expiry(self):
        store=self.store()
        item,_=store.add({'id':'system','what':'queue','kind':'systemic'})
        with self.assertRaises(ValueError): store.set_state('system','solved',evidence='test')
        store.set_state('system','fix-agreed',evidence='Owner approved repair',owner='lead')
        store.set_state('system','solved',evidence='Verified fix')
        self.clock += timedelta(days=13)
        self.assertEqual(store.items()[0]['state'],'solved')
        reopened,_=store.add({'id':'system','what':'queue'})
        self.assertEqual(reopened['state'],'open'); self.assertEqual(reopened['count'],2)
        store.set_state('system','fix-agreed',evidence='Reapproved')
        store.set_state('system','solved',evidence='Retested')
        self.clock += timedelta(days=14)
        self.assertEqual(store.set_state('system','archived')['state'],'archived')
        self.assertEqual(store.add({'id':'system','what':'queue'})[0]['state'],'open')
        store.add({'id':'once','what':'transient','kind':'one-off'})
        store.add({'id':'recurring','what':'other','kind':'one-off'})
        store.add({'id':'recurring','what':'other'})
        store.add({'id':'approved','what':'approved','kind':'one-off'})
        store.set_state('approved','fix-agreed',evidence='Approved')
        self.clock += timedelta(days=30)
        states={x['id']:x['state'] for x in store.items()}
        self.assertEqual(states,{'system':'open','once':'archived','recurring':'open','approved':'fix-agreed'})
    def test_concurrent_writers_merge_without_losing_events(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda i:self.add('--id','same','--occurrence-id',f'run-{i}','--lost-minutes','1'),range(24)))
        item=self.items()[0]
        self.assertEqual(item['count'],24); self.assertEqual(item['lost_minutes'],24)
        paths=list((self.base/'state/agent-kit/friction').glob('*.jsonl'))
        events=[json.loads(x) for x in paths[0].read_text().splitlines()]
        self.assertEqual(len(events),24)
        self.assertEqual(events[-1]['item']['count'],24)
        self.assertEqual(paths[0].stat().st_mode & 0o777,0o600)
    def test_table_import_preserves_cost_text_history_and_is_idempotent(self):
        table=self.base/'FRICTION.md'
        table.write_text('| # | First seen | What | Cost | Kind | Cause | Fix idea | Count | State |\n'
                         '|---|---|---|---|---|---|---|---|---|\n'
                         '| 7 | 2026-11-07 | Slow review | ~$1,200, ~70 h | systemic | full gates | targeted checks | 4 | fix agreed |\n'
                         '| 8 | 2026-11-09 | Test race | ~35 min | watch | async \\| race | wait | 1 | solved (watch until 2026-11-23) |\n')
        for _ in range(2): self.cli('--project','alpha','import-md',str(table))
        items=self.items(); self.assertEqual(len(items),2)
        slow=next(x for x in items if x['what']=='Slow review')
        self.assertEqual(slow['count'],4); self.assertEqual(slow['lost_minutes'],4200)
        self.assertEqual(slow['estimated_usd'],1200)
        self.assertEqual(slow['state'],'fix-agreed'); self.assertIn('~70 h',slow['occurrences'][0]['cost_note'])
        race=next(x for x in items if x['what']=='Test race')
        self.assertEqual(race['kind'],'systemic'); self.assertEqual(race['cause'],'async | race')
    def test_json_import_and_weekly_all_project_digest(self):
        source=self.base/'memory.json'
        source.write_text(json.dumps([{'id':'weekly','what':'review delay','kind':'systemic','count':3,
            'cause':'Review has no cap','lost_minutes':125,'agent_ids':['source-agent'],'estimated_usd':9,'scope':'kit'}]))
        for _ in range(2): self.cli('--project','alpha','import-json',str(source))
        self.cli('--project','beta','add','--what','Human interruption','--human-interruption')
        self.add('--id','cheap','--lost-minutes','10')
        self.add('--id','expensive','--lost-minutes','10','--estimated-usd','100')
        digest=json.loads(self.cli('digest','--all-projects','--week','--format','json').stdout)
        self.assertEqual(len(digest['top']),3)
        self.assertEqual(digest['top'][0]['project'],'beta')
        self.assertEqual(digest['top'][1]['count'],3)
        self.assertEqual(digest['top'][2]['estimated_usd'],100)
        self.assertEqual(digest['top'][1]['agent_ids'],['source-agent'])
        exported=self.cli('--project','alpha','export','--format','md').stdout
        self.assertIn('review delay',exported); self.assertIn('125',exported)
        self.assertIn('Review has no cap',exported); self.assertIn('source-agent',exported)
        shown=json.loads(self.cli('--project','alpha','show','weekly').stdout)
        self.assertEqual(shown['count'],3)
    def test_overlay_discovery_threshold_override_and_outside_repo_storage(self):
        repo=self.base/'repo'; subprocess.run(['git','init','-q',str(repo)],check=True)
        (repo/'agent-kit.toml').write_text('project = "custom"\n[friction]\nproposal_occurrences = 1\n')
        out=self.cli('add','--what','slow build',cwd=repo)
        self.assertIn('FIX PROPOSAL DUE',out.stdout)
        self.assertEqual(self.items('custom')[0]['project'],'custom')
        (repo/'agent-kit.toml').write_text('project = "custom"\n[friction]\nstorage_dir = '+json.dumps(str(repo/'logs'))+'\n')
        self.assertNotEqual(self.cli('add','--what','unsafe',cwd=repo,ok=False).returncode,0)
        self.assertFalse((repo/'logs').exists())
        self.env['AGENT_KIT_FRICTION_DIR']=str(self.base/'override')
        self.cli('add','--what','safe',cwd=repo)
        self.assertTrue(list((self.base/'override').glob('*.jsonl')))
    def test_reject_invalid_inputs_and_truncated_store(self):
        for args in (('--lost-minutes','-1'),('--estimated-usd','nan'),('--count','0'),('--confidence','invented')):
            self.assertNotEqual(self.add(*args,ok=False).returncode,0)
        self.add('--id','valid')
        path=next((self.base/'state/agent-kit/friction').glob('*.jsonl'))
        with path.open('a') as f: f.write('{broken')
        self.assertNotEqual(self.cli('--project','alpha','list',ok=False).returncode,0)
        self.assertTrue(path.read_text().endswith('{broken'))

    def test_empty_store_aggregation_and_week_filters(self):
        self.assertEqual(self.items('empty'),[])
        report=json.loads(self.cli('digest','--all-projects','--format','json').stdout)
        self.assertEqual(report['top'],[])
        store=self.store()
        store.add({'id':'old','what':'Old slowdown','kind':'systemic','lost_minutes':100})
        self.clock += timedelta(days=7)
        store.add({'id':'old','what':'Old slowdown','lost_minutes':25})
        from friction_store import digest
        current=digest(store.items(),'2026-W47')
        self.assertEqual(current['top'][0]['count'],1)
        self.assertEqual(current['top'][0]['lost_minutes'],25)
        self.assertEqual(current['top'][0]['lifetime_count'],2)
        self.assertEqual(digest(store.items(),'2026-W48')['top'],[])
    def test_unterminated_valid_event_is_refused_without_corrupting_history(self):
        self.add('--id','valid')
        path=next((self.base/'state/agent-kit/friction').glob('*.jsonl'))
        original=path.read_text().rstrip('\n'); path.write_text(original)
        self.assertNotEqual(self.add('--id','new',ok=False).returncode,0)
        self.assertEqual(path.read_text(),original)
    def test_all_projects_finds_previously_used_override_directories(self):
        self.env['AGENT_KIT_FRICTION_DIR']=str(self.base/'first')
        self.add('--id','one')
        self.env['AGENT_KIT_FRICTION_DIR']=str(self.base/'second')
        self.cli('--project','beta','add','--what','Other project delay')
        self.env.pop('AGENT_KIT_FRICTION_DIR')
        result=json.loads(self.cli('digest','--all-projects','--format','json').stdout)
        self.assertEqual({x['project'] for x in result['top']},{'alpha','beta'})

    def test_late_historical_episode_does_not_reopen_verified_fix(self):
        store=self.store()
        store.add({'id':'delay','what':'Delay','kind':'systemic'})
        self.clock += timedelta(days=2)
        store.set_state('delay','fix-agreed',evidence='Approved')
        store.set_state('delay','solved',evidence='Verified')
        self.clock += timedelta(days=1)
        item,_=store.add({'id':'delay','what':'Delay','at':'2026-11-10T00:00:00Z'})
        self.assertEqual(item['state'],'solved')
        self.assertEqual(store.add({'id':'delay','what':'Delay'})[0]['state'],'open')
