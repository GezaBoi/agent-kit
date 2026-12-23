"""Exercise the CLI with temporary Git repositories and a fake local Paseo."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase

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
    if state.get('edit_rules_during_workspace_creation'):
        (Path(flag('--path')) / 'CLAUDE.md').write_text('Updated while the workspace was created.\n')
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


class SetupOrchestratorTests(IsolatedTestCase):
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
        rules = (self.control / 'AGENTS.md').read_text()
        self.assertIn('Main Orchestrator', rules)
        self.assertIn('Create Leads with Paseo MCP `create_agent` and `notifyOnFinish:false`', rules)
        self.assertIn('use `notifyOnFinish:false` when prompting existing Leads', rules)
        self.assertIn("On the Lead's explicit completion report", rules)
        self.assertIn('make sure each has an active owner', rules)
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

    def test_activation_binds_preserved_rules_without_showing_content(self):
        self.control.mkdir(mode=0o700)
        rules = self.control / 'AGENTS.md'
        content = 'Private owner instructions for the adoption test.\n'
        rules.write_text(content)
        self.call('--apply', self.call('--plan')['plan_id'])
        self.configure(adopt=True)
        args = ('--stage', 'activate')
        plan = self.call(*args, '--plan')
        self.assertNotIn(content.strip(), json.dumps(plan))
        rules.write_text(content + 'Changed after preview.\n')
        self.call(*args, '--apply', plan['plan_id'], error='plan changed')
        self.assertEqual(self.writes(), [])
        by_path = {row['path']: row for row in plan['details']['instructions']}
        self.assertEqual(by_path[str(rules)]['source'], 'owner-local')
        claude_rules = str(self.control / 'CLAUDE.md')
        self.assertEqual(by_path[claude_rules]['source'], 'kit-default')
        self.assertRegex(by_path[str(rules)]['sha256'], r'^[0-9a-f]{64}$')
        current_plan = self.call(*args, '--plan')
        result = self.call(*args, '--apply', current_plan['plan_id'])
        self.assertIn('Never call a blocking question tool', result['kickoff'])
        self.assertIn('file the Board question first', result['kickoff'])
        self.assertEqual(rules.read_text(), content + 'Changed after preview.\n')

    def test_transfer_rejects_instruction_symlink_added_after_preview(self):
        self.scaffold()
        args = ('--stage', 'activate', '--provider', 'codex/example-model')
        plan = self.call(*args, '--plan')
        outside = self.base / 'outside.md'
        outside.write_text('Private rules.\n')
        (self.control / 'AGENTS.override.md').symlink_to(outside)
        self.call(*args, '--apply', plan['plan_id'], '--approve-transfer', error='symlink')
        self.assertEqual(self.writes(), [])

    def test_imported_instruction_changes_invalidate_approval(self):
        self.scaffold()
        self.configure(adopt=True)
        (self.control / 'CLAUDE.md').write_text('Contact owner@example.org.\n@AGENTS.md\n@docs/extra.md\n')
        (self.control / 'docs/extra.md').write_text('@./nested.md\n')
        nested = self.control / 'docs/nested.md'
        nested.write_text('Locally imported instructions.\n')
        args = ('--stage', 'activate')
        plan = self.call(*args, '--plan')
        nested.write_text('Changed locally imported instructions.\n')
        self.call(*args, '--apply', plan['plan_id'], error='plan changed')
        entries = {row['path']: row for row in plan['details']['instructions']}
        self.assertEqual(entries[str(nested)]['source'], 'owner-local')
        self.assertNotIn('Locally imported instructions.', json.dumps(plan))
        self.assertEqual(self.writes(), [])

    def test_unsafe_instruction_imports_are_rejected(self):
        self.scaffold()
        self.configure(adopt=True)
        rules = self.control / 'CLAUDE.md'
        outside = self.base / 'outside.md'
        outside.write_text('Outside instructions.\n')
        (self.control / 'link.md').symlink_to(outside)
        (self.control / 'linkdir').symlink_to(self.base, target_is_directory=True)
        (self.control / 'loop.md').write_text('@CLAUDE.md\n')
        for token, error in (
            (f'@{outside}', 'unsafe'),
            ('@../outside.md', 'unsafe'),
            ('@~/outside.md', 'unsafe'),
            ('@docs/with\\ space.md', 'unsafe'),
            ('(@missing.md)', 'unsafe'),
            ('@missing.md', 'missing'),
            ('@link.md', 'symlink'),
            ('@linkdir/outside.md', 'symlink'),
            ('@loop.md', 'cycle'),
        ):
            with self.subTest(token=token):
                rules.write_text(token + '\n')
                self.call('--stage', 'activate', '--plan', error=error)
        self.assertEqual(self.writes(), [])

    def test_transfer_rechecks_instructions_after_creating_workspace(self):
        self.scaffold()
        self.configure(edit_rules_during_workspace_creation=True)
        args = ('--stage', 'activate', '--provider', 'claude/example-model')
        plan = self.call(*args, '--plan')
        self.call(*args, '--apply', plan['plan_id'], '--approve-transfer',
                  error='workspace instructions changed during apply')
        self.assertEqual(self.writes(), ['workspace'])
        self.assertFalse(self.pending.exists())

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
