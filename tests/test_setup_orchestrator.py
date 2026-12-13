"""Exercise the CLI with temporary Git repositories and a fake local Paseo."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PASEO = r'''
import json
import os
from pathlib import Path
import sys

assert 'PASEO_AGENT_ID' not in os.environ
args = sys.argv[1:]
file = Path(os.environ['FAKE_PASEO_STATE'])
state = json.loads(file.read_text())

def flag(name):
    return args[args.index(name) + 1]

def record(action):
    state['writes'].append(action)
    file.write_text(json.dumps(state))

assert flag('--home') == os.environ['PASEO_HOME']
if args[:2] == ['workspace', 'ls']:
    print(json.dumps(state['workspaces']))
elif args[:2] == ['workspace', 'create']:
    assert flag('--isolation') == 'local'
    state['workspaces'].append({'cwd': flag('--path'), 'workspaceId': 'control', 'isolation': 'local'})
    record('workspace')
    print('{}')
elif args[:2] == ['agent', 'ls']:
    rows = state['agents']
    if '--label' in args:
        assert flag('--label') == 'role=Main Orchestrator'
        rows = [row for row in rows if row['labels'].get('role') == 'Main Orchestrator']
    if '--global' not in args:
        rows = [row for row in rows if row['cwd'] == os.getcwd()]
    print(json.dumps(rows))
elif args[:2] == ['agent', 'inspect']:
    row = next(row for row in state['agents'] if row['id'] == args[2])
    print(json.dumps({'Id': row['id'], 'Cwd': row['cwd'], 'Archived': False,
                      'ParentAgentId': row.get('parent')}))
elif args[:2] == ['agent', 'update']:
    row = next(row for row in state['agents'] if row['id'] == args[2])
    row['labels']['role'] = flag('--label').split('=', 1)[1]
    row['name'] = flag('--name')
    record('adopt')
elif args[:3] == ['daemon', 'config', 'get']:
    assert args[3] == 'daemon.agentProfiles'
    print(json.dumps({'value': state.get('profiles', [])}))
elif args[0] == 'run':
    labels = dict(args[i + 1].split('=', 1) for i, arg in enumerate(args) if arg == '--label')
    assert labels['role'] == 'Main Orchestrator'
    assert labels['predecessor'] == 'source'
    assert any(arg.startswith('--provider=') for arg in args)
    assert 'ParentAgentId' in args[-4]
    state['agents'].append({'id': 'successor', 'cwd': flag('--cwd'), 'workspaceId': flag('--workspace'),
                            'labels': labels, 'parent': state.get('launch_parent')})
    record('launch')
    if state.get('lose_launch_response'):
        sys.exit(1)
    print('successor')
else:
    raise AssertionError(args)
'''


class SetupOrchestratorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.control = self.base / 'control'
        self.state = self.base / 'paseo-state.json'
        self.pending = self.base / 'state/agent-kit/main-orchestrator.pending'
        self.env = {**os.environ, 'PATH': f'{self.base}{os.pathsep}{os.environ["PATH"]}',
                    'PASEO_HOME': str(self.base / 'paseo-home'), 'PASEO_AGENT_ID': 'source',
                    'XDG_STATE_HOME': str(self.base / 'state'), 'FAKE_PASEO_STATE': str(self.state)}
        self.env.pop('PASEO_HOST', None)
        paseo = self.base / 'paseo'
        paseo.write_text(f'#!{sys.executable}\n{PASEO}')
        paseo.chmod(0o700)
        self.configure()

    def configure(self, *, adopt=False, parent=None, **extra):
        source = {'id': 'source', 'workspaceId': 'control' if adopt else 'other',
                  'cwd': str(self.control if adopt else self.base / 'project'),
                  'labels': {'role': 'Setup Agent'}, 'parent': parent}
        self.state.write_text(json.dumps({
            'agents': [source], 'writes': [],
            'workspaces': ([{'workspaceId': 'control', 'isolation': 'local', 'cwd': str(self.control)}]
                           if adopt else []), **extra,
        }))

    def call(self, *args, error=None):
        completed = subprocess.run([str(ROOT / 'agent-kit'), 'setup-orchestrator',
                                    '--control-dir', str(self.control), '--json', *args],
                                   cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=15)
        if error:
            self.assertEqual(completed.returncode, 2, completed.stderr)
            self.assertIn(error, completed.stderr)
        else:
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return json.loads(completed.stdout)

    def scaffold(self):
        plan = self.call('--plan')
        self.assertFalse(self.control.exists())
        self.call('--apply', plan['plan_id'])

    def writes(self):
        return json.loads(self.state.read_text())['writes']

    def test_scaffold_is_local_and_preserves_existing_files(self):
        self.scaffold()
        self.assertEqual(self.control.stat().st_mode & 0o777, 0o700)
        self.assertTrue((self.control / '.git').is_dir())
        self.assertIn('Main Orchestrator', (self.control / 'AGENTS.md').read_text())
        self.assertEqual((self.control / 'CLAUDE.md').read_text(), '@AGENTS.md\n')
        decisions = self.control / 'docs/decisions.md'
        decisions.write_text('An existing owner decision.\n')
        summary = self.call('--plan')
        self.assertIn('docs/decisions.md', summary['details']['preserve_files'])
        self.call('--apply', summary['plan_id'])
        self.assertEqual(decisions.read_text(), 'An existing owner decision.\n')
        self.assertEqual(self.writes(), [])

    def test_old_approval_and_symlink_are_rejected(self):
        plan = self.call('--plan')
        self.control.mkdir(mode=0o700)
        rules = self.control / 'AGENTS.md'
        rules.write_text('Existing rules\n')
        self.call('--apply', plan['plan_id'], error='plan changed')
        outside = self.base / 'outside'
        rules.rename(outside)
        rules.symlink_to(outside)
        self.call('--plan', error='regular file')
        self.assertEqual(outside.read_text(), 'Existing rules\n')
        self.assertFalse((self.control / '.git').exists())

    def test_adopts_top_level_session_already_in_control_workspace(self):
        self.scaffold()
        self.configure(adopt=True)
        args = ('--stage', 'activate')
        plan = self.call(*args, '--plan')
        self.assertEqual(plan['details']['action'], 'adopt')
        result = self.call(*args, '--apply', plan['plan_id'])
        self.assertEqual(result['main_orchestrator_id'], 'source')
        self.assertIn('ParentAgentId', result['kickoff'])
        self.assertEqual(self.call(*args, '--plan')['details']['action'], 'reuse')
        self.assertEqual(self.writes(), ['adopt'])

    def test_child_cannot_be_adopted_or_transfer_the_role(self):
        self.scaffold()
        self.configure(adopt=True, parent='other')
        self.call('--stage', 'activate', '--plan', error='has a parent')
        self.assertEqual(self.writes(), [])

    def test_transfer_requires_approval_and_recovers_lost_response_without_duplicate(self):
        self.scaffold()
        self.configure(lose_launch_response=True)
        args = ('--stage', 'activate', '--provider', 'codex/example-model')
        plan = self.call(*args, '--plan')
        self.assertEqual(plan['details']['action'], 'transfer')
        self.assertIn('cannot move', plan['notice'])
        self.call(*args, '--apply', plan['plan_id'], error='explicit owner approval')
        self.assertEqual(self.writes(), [])
        self.call(*args, '--apply', plan['plan_id'], '--approve-transfer', error='pending operation')
        self.assertTrue(self.pending.exists())
        resume = self.call(*args, '--plan')
        self.assertEqual(resume['details']['action'], 'reuse')
        self.assertEqual(self.call(*args, '--apply', resume['plan_id'])['main_orchestrator_id'], 'successor')
        self.assertEqual(self.writes(), ['workspace', 'launch'])
        self.assertFalse(self.pending.exists())

    def test_parent_link_after_launch_blocks_confirmation_and_reuse(self):
        self.scaffold()
        self.configure(launch_parent='other')
        args = ('--stage', 'activate', '--provider', 'claude/example-model')
        plan = self.call(*args, '--plan')
        self.call(*args, '--apply', plan['plan_id'], '--approve-transfer', error='has a parent')
        self.call(*args, '--plan', error='has a parent')
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.writes(), ['workspace', 'launch'])

    def test_profile_supports_both_providers_and_prefers_main_profile(self):
        self.scaffold()
        for provider in ('claude', 'codex'):
            with self.subTest(provider=provider):
                self.configure(profiles=[
                    {'name': 'Orchestrator', 'provider': provider, 'model': 'alternative'},
                    {'name': 'Main Orchestrator', 'provider': provider, 'model': 'example-model',
                     'thinkingOptionId': 'high', 'modeId': 'default'},
                ])
                plan = self.call('--stage', 'activate', '--plan')['details']
                self.assertEqual(plan['provider'], f'{provider}/example-model')
                self.assertEqual(plan['profile'], 'Main Orchestrator')
                self.assertEqual((plan['thinking'], plan['mode']), ('high', 'default'))
        self.assertEqual(self.writes(), [])
