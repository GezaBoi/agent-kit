"""Real CLI/store tests: local state, provenance, lifecycle and concurrent writers."""
import concurrent.futures
from contextlib import chdir
from datetime import datetime, timedelta, timezone
import errno
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
from test_isolation import IsolatedTestCase
from unittest.mock import patch

from tools import friction_store, weekly_usage

ROOT = Path(__file__).resolve().parents[1]

class FrictionTests(IsolatedTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agent-kit-friction-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.env = {**os.environ, 'XDG_STATE_HOME': str(self.base/'state'),
                    'AGENT_KIT_CONFIG_HOME': str(self.base/'config')}
        self.env.pop('AGENT_KIT_FRICTION_DIR', None)
    def cli(self, *args, ok=True, cwd=None, new_project=True):
        p = subprocess.run([str(ROOT/'agent-kit'), 'friction', *(['--new-project'] if new_project else []), *args], cwd=cwd or self.base,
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
    def test_case_variant_project_adopts_existing_history_spelling(self):
        self.add()
        directory=self.base/'state/agent-kit/friction'
        if not (directory/'ALPHA.jsonl').exists(): self.skipTest('case-sensitive filesystem')
        items=json.loads(self.cli('--project','Alpha','list','--format','json',new_project=False).stdout)
        self.assertEqual([i['project'] for i in items],['alpha'])
        self.cli('--project','Alpha','add','--what','Other blocker','--cause','x',new_project=False)
        self.assertEqual({i['project'] for i in self.items()},{'alpha'})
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
    def test_amend_updates_only_the_selected_occurrence_and_rebuilds_totals(self):
        self.add('--id', 'slow', '--occurrence-id', 'first')
        self.add('--id', 'slow', '--occurrence-id', 'second', '--lost-minutes', '15')
        before = self.items()[0]
        path = self.base/'state/agent-kit/friction/alpha.jsonl'
        events = [json.loads(line) for line in path.read_text().splitlines()]
        events[-1]['item'].update(lost_minutes=100, estimated_tokens=200, estimated_usd=3)
        path.write_text(''.join(json.dumps(event)+'\n' for event in events))
        self.cli('--project', 'alpha', 'amend', 'slow', '--occurrence', 'first',
                 '--lost-minutes', '25.5', '--note', 'Recovered from timestamps')
        item = self.items()[0]
        self.assertEqual(item['lost_minutes'], 40.5)
        self.assertIsNone(item['estimated_tokens'])
        self.assertIsNone(item['estimated_usd'])
        self.assertEqual(item['occurrences'][1], before['occurrences'][1])
        first = item['occurrences'][0]
        self.assertEqual(first['lost_minutes'], 25.5)
        audit, = first['amended']
        datetime.fromisoformat(audit['at'])
        self.assertEqual({key: value for key, value in audit.items() if key != 'at'},
                         {'field': 'lost_minutes', 'old': None, 'new': 25.5, 'note': 'Recovered from timestamps'})

        self.cli('--project', 'alpha', 'amend', 'slow', '--occurrence', 'first',
                 '--lost-minutes', '0', '--estimated-tokens', '500', '--estimated-usd', '1.25')
        item = self.items()[0]
        self.assertEqual((item['lost_minutes'], item['estimated_tokens'], item['estimated_usd']), (15, 500, 1.25))
        first = item['occurrences'][0]
        self.assertEqual((first['lost_minutes'], first['estimated_tokens'], first['estimated_usd']), (0, 500, 1.25))
        self.assertEqual(first['amended'][0], audit)
        self.assertEqual([(entry['field'], entry['old'], entry['new']) for entry in first['amended'][1:]],
                         [('lost_minutes', 25.5, 0), ('estimated_tokens', None, 500), ('estimated_usd', None, 1.25)])
        self.assertEqual({k: v for k, v in item.items() if k not in
                          ('occurrences', 'lost_minutes', 'estimated_tokens', 'estimated_usd')},
                         {k: v for k, v in before.items() if k not in
                          ('occurrences', 'lost_minutes', 'estimated_tokens', 'estimated_usd')})

    def test_amend_rejects_unknown_ids_and_invalid_estimates(self):
        self.add('--id', 'slow', '--occurrence-id', 'first')
        before = self.items()
        cases = [
            ('missing', 'first', ('--lost-minutes', '5'), 'unknown friction id: missing'),
            ('slow', 'missing', ('--lost-minutes', '5'), 'unknown occurrence id for friction slow: missing'),
            ('slow', 'first', ('--note', 'note only'), 'requires at least one numeric estimate field'),
            ('slow', 'first', ('--lost-minutes=-1',), 'lost_minutes must be a finite nonnegative number'),
            ('slow', 'first', ('--estimated-usd=nan',), 'estimated_usd must be a finite nonnegative number'),
            ('slow', 'first', ('--estimated-tokens=1.5',), 'invalid int value'),
        ]
        for record_id, occurrence_id, args, error in cases:
            with self.subTest(args=args, record_id=record_id, occurrence_id=occurrence_id):
                result = self.cli('--project', 'alpha', 'amend', record_id,
                                  '--occurrence', occurrence_id, *args, ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
        self.assertEqual(self.items(), before)

    def test_add_hints_once_for_new_merged_occurrence_without_minutes(self):
        self.assertEqual(self.add('--id', 'slow', '--occurrence-id', 'first').stderr, '')
        merged = self.add()
        occurrence_id = json.loads(merged.stdout)['occurrences'][-1]['id']
        self.assertEqual(merged.stderr.splitlines(), [
            f'no --lost-minutes recorded; use `friction amend slow --occurrence {occurrence_id} --lost-minutes N` to correct',
        ])
        self.assertEqual(self.add('--occurrence-id', occurrence_id).stderr, '')
        self.assertEqual(self.add('--lost-minutes', '0').stderr, '')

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
        with self.assertRaisesRegex(ValueError, 'allowed from open: fix-agreed'):
            store.set_state('system','solved',evidence='test')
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
        directory = self.base/'state/agent-kit/friction'
        first_wave = Barrier(8, timeout=10)

        def write(index):
            if index < first_wave.parties:
                first_wave.wait()
            return self.add('--id','same','--occurrence-id',f'run-{index}','--lost-minutes','1')

        self.assertFalse(directory.exists())
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write, range(24)))
        self.assertEqual((directory/'.directories').read_text().splitlines(),
                         [json.dumps(str(directory.resolve()))])
        item=self.items()[0]
        self.assertEqual(item['count'],24); self.assertEqual(item['lost_minutes'],24)
        expected = {f'run-{index}' for index in range(24)}
        self.assertEqual({row['id'] for row in item['occurrences']}, expected)
        paths=list(directory.glob('*.jsonl'))
        self.assertEqual(paths, [directory/'alpha.jsonl'])
        events=[json.loads(x) for x in paths[0].read_text().splitlines()]
        self.assertEqual(len(events),24)
        self.assertEqual([event['item']['count'] for event in events], list(range(1, 25)))
        self.assertEqual({event['item']['occurrences'][-1]['id'] for event in events}, expected)
        self.assertEqual(paths[0].stat().st_mode & 0o777,0o600)
    def test_create_recovers_when_a_concurrent_writer_publishes_the_file(self):
        directory = (self.base/'friction').resolve()
        path = directory/'alpha.jsonl'
        pending = {'.directories', path.name}
        real_open = os.open

        def open_during_publication(name, flags, mode=0o777, *, dir_fd=None):
            if name in pending and flags & os.O_CREAT:
                # Reproduce the first create reporting ENOENT after a peer publishes the file.
                pending.remove(name)
                os.close(real_open(name, flags, mode, dir_fd=dir_fd))
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
            return real_open(name, flags, mode, dir_fd=dir_fd)

        store = friction_store.Store(path, 'alpha')
        with patch.object(os, 'open', side_effect=open_during_publication):
            with self.subTest(file='.directories'):
                self.assertEqual(friction_store.known_directories(directory, directory), [directory])
                self.assertEqual((directory/'.directories').read_text().splitlines(),
                                 [json.dumps(str(directory))])
            with self.subTest(file=path.name):
                store.add({'what': 'Queue blocked delivery', 'occurrence_id': 'started'})
                self.assertEqual([row['id'] for row in store.items()[0]['occurrences']], ['started'])
        self.assertFalse(pending)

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

    def weekly_friction_fixture(self):
        source = self.base / 'episodes.json'
        episodes = {
            'before': '2026-10-18T21:59:59Z',
            'start': '2026-10-18T22:00:00Z',
            'local-monday': '2026-10-18T22:30:00Z',
            'late-sunday': '2026-10-25T22:59:59Z',
            'end': '2026-10-25T23:00:00Z',
        }
        source.write_text(json.dumps([
            {'id': 'fixture', 'what': 'Fixture delay', 'kind': 'systemic',
             'at': at, 'occurrence_id': key}
            for key, at in episodes.items()
        ]))
        imported = self.cli('--project', 'alpha', 'import-json', str(source))
        self.assertEqual(json.loads(imported.stdout)['imported'], len(episodes))
        return episodes

    def test_weekly_friction_uses_local_half_open_week_across_dst(self):
        episodes = self.weekly_friction_fixture()
        now = datetime(2026, 10, 26, 12, tzinfo=timezone.utc)
        zone = 'Europe/Paris'
        real_data_command = weekly_usage.data_command
        real_bounded_paseo = weekly_usage.bounded_paseo

        def verify_window(argv, env):
            self.assertEqual(env['TZ'], zone)
            self.assertEqual(argv[argv.index('--since') + 1], '2026-10-19')
            self.assertEqual(argv[argv.index('--until') + 1], '2026-10-25')

        def data(argv, label, env, timeout=120):
            if label == 'friction digest':
                return real_data_command(argv, label, env, timeout=timeout)
            if label == 'usage report':
                verify_window(argv, env)
            return {}

        def bounded(argv, label, *, env, **kwargs):
            if label == 'friction digest':
                return real_bounded_paseo(argv, label, env=env, **kwargs)
            verify_window(argv, env)
            Path(argv[argv.index('--out-json') + 1]).write_text('{}')

        with chdir(self.base), patch.object(weekly_usage, 'local_env', return_value=self.env.copy()), \
                patch.object(weekly_usage, 'verified_recipient', return_value='fixture-recipient'), \
                patch.object(weekly_usage, 'data_command', side_effect=data), \
                patch.object(weekly_usage, 'bounded_paseo', side_effect=bounded), \
                patch.object(weekly_usage, 'summary', return_value='summary') as summary:
            weekly_usage.run(self.base, 'fixture-recipient', zone, Path('fixture-cli'),
                             clock=now.astimezone)
        friction = summary.call_args.args[3]
        self.assertEqual(friction['top'][0]['count'], 3)
        self.assertEqual(
            {episode['at'] for episode in friction['top'][0]['occurrences']},
            {episodes[key] for key in ('start', 'local-monday', 'late-sunday')},
        )

    def test_standalone_friction_week_defaults_to_utc_with_local_tz(self):
        episodes = self.weekly_friction_fixture()
        self.env['TZ'] = 'Europe/Paris'
        report = json.loads(self.cli('digest', '--all-projects', '--week', '2026-W43',
                                     '--format', 'json').stdout)
        self.assertEqual(
            {episode['at'] for episode in report['top'][0]['occurrences']},
            {episodes[key] for key in ('late-sunday', 'end')},
        )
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
    def test_orchestrator_wrapper_maps_aliases_coerces_and_preserves_extra(self):
        source=self.base/'orchestrator.json'
        source.write_text(json.dumps({'project':'wrapped','exported':'2026-11-09','items':[
            {'id':'w1','what':['Build','blocked'],'occurrences':3,'cause':{'reason':'queue'},
             'fix_idea':['limit jobs','reuse CI'],'details':'Original episode notes','notes':'Existing notes',
             'source':['memory://lead','https://example.test/pr/1'],'links':['https://example.test/commit/a'],
             'kind':None,'confidence':None,'state':'fix-applied','custom':{'keep':True}},
            {'id':'w2','what':'Other delay','occurrences':None,'cause':None,'fix_idea':None}]}))
        preview=json.loads(self.cli('import-json',str(source),'--dry-run').stdout)
        self.assertEqual(preview['project'],'wrapped'); self.assertEqual(preview['accepted'],2)
        self.assertEqual(preview['rejected'],0)
        self.assertTrue(preview['rows'][0]['mappings']); self.assertTrue(preview['rows'][0]['coercions'])
        self.assertFalse((self.base/'state').exists())
        for _ in range(2): self.cli('import-json',str(source))
        items=self.items('wrapped'); self.assertEqual(len(items),2)
        first=next(x for x in items if x['id']=='w1')
        self.assertEqual(first['count'],3); self.assertEqual(first['state'],'fix-agreed')
        self.assertEqual(first['kind'],'systemic')
        self.assertIn('Original episode notes',first['notes']); self.assertIn('Existing notes',first['notes'])
        self.assertIn('limit jobs',first['fix_idea']); self.assertIn('queue',first['cause'])
        self.assertIn('memory://lead',first['links']['other'])
        self.assertEqual(first['extra']['custom'],{'keep':True})
        self.assertEqual(first['occurrences'][0]['extra']['custom'],{'keep':True})
        self.assertEqual(first['extra']['import_wrapper']['exported'],'2026-11-09')
    def test_json_dry_run_reports_rejections_without_writes_and_project_mismatch(self):
        source=self.base/'invalid.json'
        source.write_text(json.dumps({'project':'alpha','items':[{'what':'Valid'},
            {'what':None},{'what':'Negative time','lost_minutes':-1},{'what':'Bad count','occurrences':0},7]}))
        out=self.cli('import-json',str(source),'--dry-run',ok=False)
        self.assertEqual(out.returncode,2)
        report=json.loads(out.stdout); self.assertEqual(report['accepted'],1); self.assertEqual(report['rejected'],4)
        self.assertTrue(all(row.get('reason') for row in report['rows'] if not row['accepted']))
        self.assertFalse((self.base/'state').exists())
        self.assertNotEqual(self.cli('--project','beta','import-json',str(source),'--dry-run',ok=False).returncode,0)
        self.assertFalse((self.base/'state').exists())
    def test_import_notes_append_but_replay_does_not_duplicate_them(self):
        source=self.base/'notes.json'
        source.write_text(json.dumps([{'id':'noted','what':'Slow','details':'First note','occurrence_id':'a'}]))
        self.cli('--project','alpha','import-json',str(source))
        source.write_text(json.dumps([{'id':'noted','what':'Slow','details':{'new':'Second note'},'occurrence_id':'b','mystery':[1,2]}]))
        for _ in range(2): self.cli('--project','alpha','import-json',str(source))
        item=self.items()[0]; self.assertEqual(item['count'],2)
        self.assertEqual(item['notes'].count('First note'),1); self.assertEqual(item['notes'].count('Second note'),1)
        self.assertEqual(item['extra']['mystery'],[1,2])
    def test_digest_limit_can_show_five_without_changing_default_three(self):
        for i in range(6): self.add('--id',str(i),'--count',str(i+1))
        report=json.loads(self.cli('digest','--all-projects','--week','--limit','5','--format','json').stdout)
        self.assertEqual([x['count'] for x in report['top']],[6,5,4,3,2])
        self.assertEqual(len(json.loads(self.cli('digest','--all-projects','--format','json').stdout)['top']),3)

    def test_pr_flag_cannot_override_project_and_unknown_numeric_names_need_optin(self):
        self.add('--id','first')
        self.cli('--project','alpha','add','--what','PR delivery wait','--pr','24',new_project=False)
        rows=self.items(); self.assertEqual(len(rows),2)
        pr=next(x for x in rows if x['what']=='PR delivery wait')
        self.assertEqual(pr['project'],'alpha'); self.assertEqual(pr['links']['prs'],['24'])
        self.assertFalse((self.base/'state/agent-kit/friction/24.jsonl').exists())
        for args in (('--project','24','add','--what','mistake'),
                     ('--project','typo','add','--what','mistake'),
                     ('--pro','alpha','add','--what','abbreviated'),
                     ('--project','alpha','add','--what','abbreviated','--los','2')):
            self.assertNotEqual(self.cli(*args,ok=False,new_project=False).returncode,0)
        self.cli('--project','intentional','add','--what','Explicit new project')
        self.assertEqual(self.items('intentional')[0]['project'],'intentional')
