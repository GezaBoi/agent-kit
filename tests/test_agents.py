"""Only fake PASEO_HOME records and a stub Paseo executable are used here."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase

ROOT = Path(__file__).resolve().parents[1]
PARENT = 'paseo.parent-agent-id'


class AgentTests(IsolatedTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agent-kit-agents-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base/'paseo'
        self.bin = self.base/'bin'
        self.bin.mkdir()
        self.calls = self.base/'calls.jsonl'
        stub = self.bin/'paseo'
        stub.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['AGENT_TEST_CALLS'], 'a') as stream:
    stream.write(json.dumps(args)+'\\n')
if args[:2] == ['agent', 'update']:
    if args[2] == os.environ.get('AGENT_TEST_FAIL'): raise SystemExit(7)
    if args[2] == os.environ.get('AGENT_TEST_NO_WRITE'): raise SystemExit(0)
    path = next((Path(os.environ['PASEO_HOME'])/'agents').rglob(args[2]+'.json'))
    row = json.loads(path.read_text())
    key, value = args[4].split('=', 1)
    row.setdefault('labels', {})[key] = value
    path.write_text(json.dumps(row))
elif args[:2] == ['agent', 'archive']:
    raise SystemExit(int(os.environ.get('AGENT_TEST_ARCHIVE_EXIT', '0')))
else: raise SystemExit(2)
''')
        stub.chmod(0o755)
        self.state = self.base/'state'
        self.env = {**os.environ, 'PASEO_HOME': str(self.home),
                    'XDG_STATE_HOME': str(self.state), 'AGENT_KIT_CONFIG_HOME': str(self.base/'config'),
                    'PATH': str(self.bin)+os.pathsep+os.environ['PATH'],
                    'AGENT_TEST_CALLS': str(self.calls)}
        self.record('old')
        self.record('new')
        self.record('child', 'old', status='running')
        self.record('second', 'old')
        self.record('grandchild', 'child', workspace='other')
        self.record('archived', 'old', archivedAt='2026-11-01')
        self.record('archived-bool', 'old', archived=True)

    def record(self, identifier, parent=None, workspace='one', *, provider=None, **extra):
        directory = self.home/'agents'
        if provider:
            directory /= provider
        path = directory/workspace/(identifier+'.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {'id': identifier, 'title': identifier+' title',
               'labels': {PARENT: parent, 'role': 'Implementer'}, **extra}
        path.write_text(json.dumps(row))
        return path

    def cli(self, *args, **env):
        return subprocess.run([sys.executable, str(ROOT/'sync.py'), 'agents', *args],
                              env={**self.env, **env}, capture_output=True, text=True)

    def invocations(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_children_direct_recursive_json_and_archived_excluded(self):
        result = self.cli('children', 'old', '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        self.assertEqual([r['id'] for r in rows], ['child', 'second'])
        self.assertEqual(rows[0], {'id': 'child', 'title': 'child title', 'status': 'running', 'parent': 'old'})
        result = self.cli('children', 'old', '--recursive', '--json')
        self.assertEqual([r['id'] for r in json.loads(result.stdout)], ['child', 'second', 'grandchild'])
        self.assertIn('grandchild title', self.cli('children', 'old', '--recursive').stdout)
        self.assertEqual(self.invocations(), [])

    def test_reparent_argv_verified_and_only_direct_live_children(self):
        result = self.cli('reparent', '--from', 'old', '--to', 'new')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.invocations(), [
            ['agent', 'update', identifier, '--label', PARENT+'=new']
            for identifier in ('child', 'second')])
        self.assertEqual(result.stdout.count('(verified)'), 2)
        rows = json.loads(self.cli('children', 'new', '--recursive', '--json').stdout)
        self.assertEqual([r['id'] for r in rows], ['child', 'second', 'grandchild'])
        row = json.loads((self.home/'agents/one/child.json').read_text())
        self.assertEqual(row['labels']['role'], 'Implementer')

    def test_reparent_dry_run_is_read_only(self):
        before = {p: p.read_bytes() for p in self.home.rglob('*.json')}
        result = self.cli('reparent', '--from', 'old', '--to', 'new', '--dry-run')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('paseo agent update child --label '+PARENT+'=new', result.stdout)
        self.assertEqual(self.invocations(), [])
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_reparent_detects_no_write_and_continues_after_failures(self):
        for flag in ('AGENT_TEST_NO_WRITE', 'AGENT_TEST_FAIL'):
            with self.subTest(flag=flag):
                self.record('second', 'old')
                self.calls.unlink(missing_ok=True)
                result = self.cli('reparent', '--from', 'old', '--to', 'new', **{flag: 'child'})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('child: FAILED', result.stderr)
                self.assertIn('second: reparented', result.stdout)
                self.assertEqual(len(self.invocations()), 2)

    def test_archive_refuses_descendants_and_succeeds_after_reparent(self):
        result = self.cli('archive', 'old')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('grandchild', result.stdout)
        self.assertNotIn('archived title', result.stdout)
        self.assertIn('agent-kit agents reparent --from old --to <successor>', result.stdout)
        self.assertEqual(self.invocations(), [])
        self.assertEqual(self.cli('reparent', '--from', 'old', '--to', 'new').returncode, 0)
        result = self.cli('archive', 'old')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.invocations()[-1], ['agent', 'archive', 'old'])

    def test_archive_allows_closed_children_and_names_status(self):
        self.record('child', 'old', provider=None, lastStatus='closed')
        self.record('second', 'old', lastStatus='closed')
        self.record('grandchild', 'child', workspace='other', lastStatus='closed')
        result = self.cli('children', 'old', '--recursive', '--json')
        self.assertEqual([row['status'] for row in json.loads(result.stdout)], ['closed'] * 3)
        result = self.cli('archive', 'old')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('closed', result.stdout)
        self.assertNotIn('unknown', result.stdout)
        self.assertEqual(self.invocations(), [['agent', 'archive', 'old']])

    def test_force_cascade_prints_descendants_and_propagates_cli_failure(self):
        result = self.cli('archive', 'old', '--force-cascade')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Force cascade:', result.stdout)
        self.assertIn('grandchild', result.stdout)
        self.assertEqual(self.invocations(), [['agent', 'archive', 'old']])
        self.assertNotEqual(self.cli('archive', 'old', '--force-cascade', AGENT_TEST_ARCHIVE_EXIT='9').returncode, 0)

    def write_board(self, key, version=2, **owners):
        directory = self.state/'agent-kit'/'board'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory/(key * 64 + '.json')
        data = {'version': version, 'repository': {'repository_key': key * 64, 'project': key},
                'items': {slug: {'owner': owner, 'status': 'done' if slug == 'finished' else 'planned'}
                          for slug, owner in owners.items()}}
        if version == 2:
            data['goals'] = {}
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        return path

    def test_archive_warns_for_exact_target_and_cascade_owners_in_persisted_boards(self):
        for parent_provider, child_provider in (('claude', 'claude'), ('codex', 'codex'), ('claude', 'codex')):
            with self.subTest(parent=parent_provider, child=child_provider):
                self.calls.unlink(missing_ok=True)
                parent = self.record('target', provider=parent_provider)
                child = self.record('dependent', 'target', provider=child_provider)
                archived = self.record('previous', 'target', provider=child_provider, archived=True)
                legacy = self.write_board('a', version=1, assigned='target', finished='target',
                                          unrelated='target-other')
                current = self.write_board('b', followup='dependent', formerly='previous')
                before = [path.read_bytes() for path in (legacy, current)]
                refused = self.cli('archive', 'target')
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertNotIn('Warning', refused.stderr)
                result = self.cli('archive', 'target', '--force-cascade')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('target owns open deliverable "assigned"', result.stderr)
                self.assertIn('dependent owns open deliverable "followup"', result.stderr)
                for absent in ('finished', 'unrelated', 'formerly'):
                    self.assertNotIn(absent, result.stderr)
                self.assertEqual(self.invocations(), [['agent', 'archive', 'target']])
                self.assertEqual(list(sorted(legacy.parent.iterdir())), [legacy, current])
                self.assertEqual([path.read_bytes() for path in (legacy, current)], before)
                for path in (parent, child, archived):
                    path.unlink()

    def test_archive_warns_for_target_and_continues_past_unreadable_board(self):
        bad = self.write_board('a', broken='new')
        bad.write_text('broken board payload')
        self.write_board('b', pending='new')
        result = self.cli('archive', 'new')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('could not check all work boards', result.stderr)
        self.assertIn('new owns open deliverable "pending"', result.stderr)
        self.assertNotIn('broken board payload', result.stderr)
        self.assertEqual(self.invocations(), [['agent', 'archive', 'new']])

    def test_invalid_records_fail_closed_and_ids_cannot_inject_options(self):
        path = self.home/'agents/one/bad.json'
        path.write_text('{private malformed data')
        result = self.cli('archive', 'old', '--force-cascade')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('private malformed', result.stderr)
        self.assertEqual(self.invocations(), [])
        path.unlink()
        self.assertNotEqual(self.cli('archive', '--', '--all').returncode, 0)
        self.assertEqual(self.invocations(), [])

    def test_reparent_prevents_self_parenting_and_cycles(self):
        for target in ('old', 'child', 'grandchild'):
            self.assertNotEqual(self.cli('reparent', '--from', 'old', '--to', target).returncode, 0)
        self.assertEqual(self.invocations(), [])

    def test_missing_store_and_duplicate_records_refuse_archive(self):
        missing = self.cli('archive', 'old', PASEO_HOME=str(self.base/'missing'))
        self.assertNotEqual(missing.returncode, 0)
        self.record('child', 'old', workspace='duplicate')
        self.assertNotEqual(self.cli('archive', 'old', '--force-cascade').returncode, 0)
        self.assertEqual(self.invocations(), [])
