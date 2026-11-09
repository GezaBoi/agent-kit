"""Only fake PASEO_HOME records and a stub Paseo executable are used here."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PARENT = 'paseo.parent-agent-id'


class AgentTests(unittest.TestCase):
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
        self.env = {**os.environ, 'PASEO_HOME': str(self.home),
                    'PATH': str(self.bin)+os.pathsep+os.environ['PATH'],
                    'AGENT_TEST_CALLS': str(self.calls)}
        self.record('old')
        self.record('new')
        self.record('child', 'old', status='running')
        self.record('second', 'old')
        self.record('grandchild', 'child', workspace='other')
        self.record('archived', 'old', archivedAt='2026-11-01')
        self.record('archived-bool', 'old', archived=True)

    def record(self, identifier, parent=None, workspace='one', **extra):
        path = self.home/'agents'/workspace/(identifier+'.json')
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

    def test_force_cascade_prints_descendants_and_propagates_cli_failure(self):
        result = self.cli('archive', 'old', '--force-cascade')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Force cascade:', result.stdout)
        self.assertIn('grandchild', result.stdout)
        self.assertEqual(self.invocations(), [['agent', 'archive', 'old']])
        self.assertNotEqual(self.cli('archive', 'old', '--force-cascade', AGENT_TEST_ARCHIVE_EXIT='9').returncode, 0)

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
