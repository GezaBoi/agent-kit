from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest

from test_isolation import IsolatedTestCase
from durable_fixtures import durable_fixture
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which('git')
HINT = 'First time? Run `agent-kit setup`.\n'
AGENT_ID = '12345678-1234-1234-1234-123456789abc'

FAKE_PASEO = r"""
import json
import os
from pathlib import Path
import sys

assert 'PASEO_HOST' not in os.environ
state_path = Path(os.environ['FAKE_PASEO_STATE'])
state = json.loads(state_path.read_text())
config_path = Path(os.environ['PASEO_HOME']) / 'config.json'

def write_config(key, value):
    config = json.loads(config_path.read_text()) if config_path.exists() else {'version': 1}
    config[key] = value
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config))

args = sys.argv[1:]
if args != ['--version']:
    home = args.index('--home')
    assert args[home + 1] == os.environ['PASEO_HOME'], args
    del args[home:home + 2]
    if '--json' in args:
        args.remove('--json')
with Path(os.environ['FAKE_PASEO_LOG']).open('a') as stream:
    print(json.dumps(args), file=stream)
result = None
mutated = False
if args == ['--version']:
    print(state['cli'])
    sys.exit(0)
if args == ['status']:
    result = {'daemonVersion': state['daemon'], 'localDaemon': 'running',
              'connectedDaemon': 'reachable', 'private': 'SECRET_DAEMON'}
elif args[:2] == ['agent', 'inspect']:
    result = {'Id': state.get('inspect_id'), 'Private': 'SECRET_AGENT'}
elif args == ['provider', 'ls']:
    result = [{'provider': provider, 'status': state.get('provider_status', {}).get(provider, 'available'),
               'enabled': 'Enabled', 'modes': ['auto', 'full-access']}
              for provider in state['providers']]
elif args[:2] == ['provider', 'models']:
    if state.get('models_unavailable'):
        sys.exit(1)
    result = [{'id': 'opus' if args[2] == 'claude' else 'gpt-6.2-sol'}]
    if state.get('stale_plan') and (Path(os.environ['PASEO_HOME']) / '.agent-kit-reload-pending').exists():
        result = [{'id': 'sonnet' if args[2] == 'claude' else 'gpt-6.1-sol'}]
elif args == ['daemon', 'config', 'get', 'pluginsEnabled']:
    result = {'set': state['gate'], 'value': True if state['gate'] else None}
elif args == ['daemon', 'config', 'set', 'pluginsEnabled', 'true']:
    state['gate'] = True
    write_config('pluginsEnabled', True)
    mutated = True
elif args == ['reload']:
    if state.get('reload_fail'):
        sys.exit(1)
    state['active_gate'] = state['gate']
    mutated = True
    result = {'ok': True}
elif args == ['plugin', 'ls']:
    result = state['plugins']
elif args[:2] == ['plugin', 'install']:
    assert state['active_gate'], 'plugin gate was not reloaded'
    assert not state['plugins'], 'duplicate work-board installation'
    assert Path(args[2]).is_absolute() and Path(args[2]).name == 'work-board'
    state['plugins'] = [{'id': 'work-board', 'source': 'directory', 'path': args[2],
                         'enabled': True, 'status': 'starting'}]
    write_config('plugins', {'work-board': {'source': 'directory', 'path': args[2], 'enabled': True}})
    mutated = True
elif args == ['plugin', 'reload', 'work-board']:
    assert state['active_gate']
    state['plugins'][0]['status'] = 'running'
    mutated = True
elif args == ['workspace', 'ls']:
    result = state['workspaces']
elif args[:2] == ['workspace', 'create']:
    assert not state['workspaces'], 'duplicate local workspace'
    assert args[args.index('--isolation') + 1] == 'local'
    state['workspaces'] = [{'cwd': args[args.index('--path') + 1], 'isolation': 'local',
                            'workspaceId': 'local-workspace'}]
    mutated = True
elif args[0] == 'ls':
    result = state['agents']
elif args[0] == 'run':
    assert 'PASEO_AGENT_ID' not in os.environ
    assert not state['agents'], 'duplicate orchestrator'
    labels = dict(flag.split('=', 1) for i, flag in enumerate(args) if args[i - 1] == '--label')
    state['agents'] = [{'id': '12345678-1234-1234-1234-123456789abc', 'labels': labels,
                        'cwd': args[args.index('--cwd') + 1]}]
    mutated = True
    print(state['agents'][0]['id'])
else:
    raise AssertionError(args)
if mutated:
    state_path.write_text(json.dumps(state))
if result is not None:
    print(json.dumps(result))
"""


class SetupTests(IsolatedTestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.source = Path(scratch.name).resolve() / 'kit'
        cls.source.mkdir()
        for directory in ('core', 'tools'):
            shutil.copytree(ROOT / directory, cls.source / directory,
                            ignore=shutil.ignore_patterns('__pycache__'))
        for name in ('agent-kit', 'sync.py', 'generate.py', 'VERSION'):
            shutil.copy2(ROOT / name, cls.source / name)
        plugin = cls.source / 'plugins/work-board'
        plugin.mkdir(parents=True)
        shutil.copy2(ROOT / 'plugins/work-board/paseo-plugin.json', plugin)
        cls.version = 'v' + (cls.source / 'VERSION').read_text().strip()
        cls.git_fixture(cls.source)
        cls.git(cls.source, 'tag', cls.version)

    @staticmethod
    def git(repo, *args):
        env = {'PATH': os.defpath, 'HOME': str(repo.parent), 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_CONFIG_GLOBAL': os.devnull}
        return subprocess.run([GIT, '-C', str(repo), *args], env=env, text=True,
                              capture_output=True, check=True).stdout.strip()

    @classmethod
    def git_fixture(cls, repo):
        cls.git(repo, 'init')
        cls.git(repo, 'add', '.')
        cls.git(repo, '-c', 'user.name=Setup Test', '-c', 'user.email=test@example.test',
                'commit', '--allow-empty', '-m', 'Fixture')

    def setUp(self):
        scratch = durable_fixture('agent-kit-setup-test-')
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.home = self.base / 'home'
        self.home.mkdir()
        self.config = self.home / 'config'
        self.paseo = self.home / 'paseo'
        self.claude = self.home / 'claude custom'
        self.project = self.base / 'Guided Project'
        self.project.mkdir()
        (self.project / 'README.md').write_text('Local test repository.\n')
        self.git_fixture(self.project)

        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        for name, script in {
            'paseo': f'#!{sys.executable}\n' + FAKE_PASEO,
            'claude': '#!/bin/sh\nexit 0\n',
            'codex': '#!/bin/sh\nexit 0\n',
        }.items():
            binary = bin_dir / name
            binary.write_text(script)
            binary.chmod(0o700)
        (bin_dir / 'git').symlink_to(GIT)
        self.state_path = self.base / 'paseo-state.json'
        self.log = self.base / 'paseo-log.jsonl'
        self.data = {'cli': '0.21.1', 'daemon': '0.21.1', 'gate': False, 'active_gate': False,
                     'providers': ['claude', 'codex'], 'workspaces': [], 'plugins': [], 'agents': []}
        self.state_path.write_text(json.dumps(self.data))
        self.env = {
            'HOME': str(self.home),
            'PATH': str(bin_dir) + os.pathsep + os.defpath,
            'AGENT_KIT_PYTHON': sys.executable,
            'AGENT_KIT_CONFIG_HOME': str(self.config),
            'AGENT_KIT_DATA_HOME': str(self.home / 'data'),
            'XDG_CONFIG_HOME': str(self.home / 'xdg-config'),
            'XDG_DATA_HOME': str(self.home / 'xdg-data'),
            'XDG_STATE_HOME': str(self.home / 'state'),
            'PASEO_HOME': str(self.paseo),
            'CODEX_HOME': str(self.home / 'codex'),
            'CLAUDE_CONFIG_DIR': str(self.claude),
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
            'FAKE_PASEO_STATE': str(self.state_path),
            'FAKE_PASEO_LOG': str(self.log),
            'PYTHONDONTWRITEBYTECODE': '1',
        }

    def cli(self, *args, answers=(), interview=None, status=0):
        response = ('\n'.join(answers) + '\n') if answers else ''
        if interview is not None:
            response = json.dumps(interview)
        result = subprocess.run(
            ['./agent-kit', *args], input=response, env=self.env, cwd=self.source,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def commands(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_agent_preflight_requires_matching_local_identity_before_provider_probe(self):
        result = self.cli('setup', 'preflight', '--json', status=2)
        self.assertIn('Open an agent chat', json.loads(result.stdout)['stop'])
        self.assertFalse(self.log.exists())

        self.env['PASEO_AGENT_ID'] = AGENT_ID
        self.env['PASEO_HOST'] = 'example.invalid'
        self.cli('setup', 'preflight', '--json', status=2)
        self.assertFalse(self.log.exists())
        del self.env['PASEO_HOST']
        self.cli('setup', 'preflight', '--json', status=2)
        self.assertEqual(self.commands(), [['--version'], ['status'], ['agent', 'inspect', AGENT_ID]])

        self.data['inspect_id'] = AGENT_ID
        self.state_path.write_text(json.dumps(self.data))
        result = self.cli('setup', 'preflight', '--json')
        report = json.loads(result.stdout)
        self.assertTrue(report['ok'])
        self.assertEqual({row['id'] for row in report['providers'] if row['available']}, {'claude', 'codex'})
        self.assertNotIn(AGENT_ID, result.stdout)
        self.assertNotIn('SECRET_', result.stdout)
        self.assertFalse(self.paseo.exists())

    def agent_interview(self, **overrides):
        self.env['PASEO_AGENT_ID'] = AGENT_ID
        self.data['inspect_id'] = AGENT_ID
        self.state_path.write_text(json.dumps(self.data))
        return {'technical_level': 'technical', 'owner_name': 'Fixture Owner',
                'providers': ['claude'], 'projects': [], **overrides}

    def agent_plan(self, interview):
        result = self.cli('setup', 'plan', '--json', interview=interview)
        self.assertNotIn(interview['owner_name'], result.stdout)
        redacted = json.loads(result.stdout)
        for step in redacted['steps']:
            if step['id'] == 'machine-profiles':
                step['review'].pop('changed_files', None)
            if step['id'].startswith(('project-register/', 'project-workspace/')):
                step['review'].pop('path', None)
            if step['id'] in ('owner-config', 'work-board-runner', 'rules-claude', 'rules-codex',
                              'setup-complete', 'setup-file-rollback'):
                step['review'].pop('destination', None)
            if step['id'] == 'setup-file-rollback':
                for file in step['review'].get('files', []):
                    self.assertTrue(Path(file.pop('destination')).is_relative_to(self.home))
            if step['id'] == 'impeccable-install':
                for key in ('node', 'git', 'python'):
                    step['review'].pop(key, None)
                for key in ('private_install', 'private_home', 'command_link'):
                    if key in step['review']:
                        self.assertTrue(Path(step['review'].pop(key)).is_relative_to(self.home))
                for row in step['review'].get('providers', {}).values():
                    for key in ({'skill', 'hooks', 'agents'} & row.keys()):
                        self.assertTrue(Path(row.pop(key)).is_relative_to(self.home))
            if step['id'] in ('work-board-install', 'work-board-activate', 'paseo-reload'):
                step['review'].pop('source', None)
            if step['id'] == 'orchestrator-scaffold' and step['state'] in ('ready', 'complete'):
                control = interview.get('extensions', {}).get('orchestrator', {}).get('control_dir')
                expected = Path(control) if control else Path(self.env['XDG_DATA_HOME']) / 'agent-kit/control'
                self.assertEqual(step['review'].pop('control_dir'), str(expected))
        self.assertNotIn(str(self.base), json.dumps(redacted))
        self.assertNotIn('SECRET_EXISTING_CONFIG', result.stdout)
        return {step['id']: step for step in json.loads(result.stdout)['steps']}

    def agent_apply(self, step, interview, *, status=0, plan=None):
        plan = self.agent_plan(interview) if plan is None else plan
        result = self.cli('setup', 'apply', step, '--approve', plan[step]['approval'],
                          interview=interview, status=status)
        return json.loads(result.stdout)

    def test_agent_preflight_waits_for_provider_discovery(self):
        self.data['provider_status'] = {'claude': 'loading', 'codex': 'pending'}
        self.agent_interview()
        report = json.loads(self.cli('setup', 'preflight', '--json', status=2).stdout)
        self.assertTrue(all(row['pending'] and not row['available'] for row in report['providers']))
        self.assertIn('Wait for discovery', report['stop'])
        self.data['provider_status']['codex'] = 'available'
        interview = self.agent_interview(providers=['codex'])
        self.assertIn('skills-codex', self.agent_plan(interview))
        invalid = {**interview, 'providers': ['claude']}
        self.cli('setup', 'plan', '--json', interview=invalid, status=2)

    def test_agent_profile_plan_waits_for_selected_model_catalog(self):
        self.data['models_unavailable'] = True
        interview = self.agent_interview(providers=['codex'])
        profiles = self.agent_plan(interview)['machine-profiles']
        self.assertEqual(profiles['state'], 'blocked')
        self.assertNotIn('approval', profiles)
        self.assertIn('--providers codex', profiles['review']['diagnostic_command'])
        self.assertFalse((self.paseo / 'config.json').exists())

    def test_agent_codex_machine_profiles_backup_and_recover_pending_reload(self):
        self.data['providers'] = ['codex']
        self.data['reload_fail'] = True
        interview = self.agent_interview(providers=['codex'])
        self.paseo.mkdir()
        paseo_config = self.paseo / 'config.json'
        original = {'daemon': {'agentProfiles': [{'name': 'Fixture custom profile'}]},
                    'existing_setting': 'SECRET_EXISTING_CONFIG'}
        paseo_config.write_text(json.dumps(original))
        plan = self.agent_plan(interview)
        native = json.loads(self.cli('machine-setup', '--dry-run', '--preset', 'codex', '--json').stdout)
        review = plan['machine-profiles']['review']
        self.assertEqual(review['model_choice_reasons'], native.get('model_choice_reasons', {}))
        self.assertEqual(review['unknown_profiles'], native.get('unknown_profiles', []))
        self.assertEqual(review['changed_files'], native['changed_files'])
        self.assertNotIn('skills-claude', plan)
        self.assertNotIn('rules-claude', plan)
        self.assertEqual(plan['paseo-reload']['state'], 'complete')
        machine = self.agent_apply('machine-profiles', interview, plan=plan)
        self.assertEqual(machine['changed_files'], review['changed_files'])
        self.assertFalse(self.claude.exists())
        self.assertTrue(machine['backup_stamp'])
        self.assertTrue(machine['reload_pending'])
        self.assertNotIn(['reload'], self.commands())
        config = Path(self.env['CODEX_HOME']) / 'config.toml'
        self.assertTrue(config.is_file())
        self.assertEqual(self.agent_plan(interview)['machine-profiles']['state'], 'blocked')
        failed = self.agent_apply('paseo-reload', interview, status=2)
        self.assertIn('Check the daemon', failed['stop'])
        self.data['reload_fail'] = False
        self.state_path.write_text(json.dumps(self.data))
        self.assertFalse(self.agent_apply('paseo-reload', interview)['reload_pending'])
        applied = self.agent_plan(interview)['machine-profiles']
        self.assertEqual(applied['state'], 'complete')
        self.assertEqual(applied['review']['unknown_profiles'], review['unknown_profiles'])
        self.assertEqual(applied['review']['changed_files'], [])
        self.cli('machine-setup', '--rollback', machine['backup_stamp'], '--json')
        self.assertFalse(config.exists())
        self.assertEqual(json.loads(paseo_config.read_text()), original)

    def test_agent_mixed_skills_rules_and_private_registration(self):
        project_subdir = self.project / 'nested'
        project_subdir.mkdir()
        interview = self.agent_interview(providers=['codex', 'claude'],
                                         projects=[{'path': str(project_subdir)}])
        self.config.mkdir()
        machine = self.config / 'machine.toml'
        machine.write_text('# Keep this comment\nwork_board = { owner_name = "Previous Owner", send = false }\n')
        plan = self.agent_plan(interview)
        self.assertEqual(plan['project-workspace/1']['state'], 'blocked')
        for step in ('project-register/1', 'project-workspace/1'):
            self.assertEqual(plan[step]['review']['path'], str(self.project))
        self.agent_apply('owner-config', interview, plan=plan)
        self.assertIn('# Keep this comment', machine.read_text())
        self.assertEqual(tomllib.loads(machine.read_text())['work_board']['owner_name'], interview['owner_name'])
        self.agent_apply('project-register/1', interview, plan=plan)
        self.assertFalse((self.project / 'agent-kit.toml').exists())
        self.assertTrue((self.project / 'CLAUDE.local.md').is_file())
        self.assertTrue((self.project / 'AGENTS.override.md').is_file())
        self.assertFalse(json.loads(self.state_path.read_text())['workspaces'])
        self.agent_apply('project-workspace/1', interview)
        plan = self.agent_plan(interview)
        self.assertEqual(plan['project-workspace/1']['state'], 'complete')
        self.assertEqual(plan['project-register/1']['state'], 'complete')
        codex_home = Path(self.env['CODEX_HOME'])
        codex_home.mkdir()
        (codex_home / 'AGENTS.md').write_text('Existing user rules\n')
        plan = self.agent_plan(interview)
        for step in ('rules-codex', 'rules-claude', 'skills-claude', 'skills-codex'):
            self.agent_apply(step, interview, plan=plan)
        self.agent_apply('machine-profiles', interview, plan=plan)
        self.assertTrue((codex_home / 'config.toml').is_file())
        self.assertTrue((self.claude / 'settings.json').is_file())
        self.assertTrue((self.home / '.agents/skills/tour').is_symlink())
        self.assertTrue((self.claude / 'skills/tour').is_symlink())
        self.assertIn('Context hygiene', (self.claude / 'CLAUDE.md').read_text())
        self.assertIn('Existing user rules', (codex_home / 'AGENTS.md').read_text())

    def test_agent_private_registration_checks_all_worktrees_after_partial_sync(self):
        linked = self.base / 'Linked Project'
        self.git(self.project, 'worktree', 'add', '--detach', str(linked), 'HEAD')
        conflict = linked / '.agents/skills/agent-kit-lead/SKILL.md'
        conflict.parent.mkdir(parents=True)
        conflict.write_text('Existing unmanaged instructions\n')
        interview = self.agent_interview(projects=[{'path': str(self.project)}])
        self.agent_apply('project-register/1', interview, status=2)
        self.assertTrue((self.config / 'repos.toml').exists())
        self.assertEqual(conflict.read_text(), 'Existing unmanaged instructions\n')
        repair_plan = self.agent_plan(interview)
        self.assertEqual(repair_plan['project-register/1']['state'], 'blocked')
        self.assertEqual(repair_plan['project-workspace/1']['state'], 'blocked')
        conflict.unlink()
        self.cli('sync', str(linked))
        repaired = self.agent_plan(interview)
        self.assertEqual(repaired['project-register/1']['state'], 'complete')
        self.assertEqual(repaired['project-workspace/1']['state'], 'ready')

    def test_agent_owner_and_rules_rollback_restores_previous_bytes(self):
        interview = self.agent_interview()
        self.config.mkdir()
        machine = self.config / 'machine.toml'
        original_machine = '[work_board]\nowner_name = "Previous Owner"\nsend = false\n'
        machine.write_text(original_machine)
        self.claude.mkdir()
        rules = self.claude / 'CLAUDE.md'
        original_rules = 'Existing private instructions.\n'
        rules.write_text(original_rules)
        plan = self.agent_plan(interview)
        for name, path in (('owner-config', machine), ('rules-claude', rules)):
            self.assertEqual(plan[name]['review']['destination'], str(path))
            self.assertEqual(plan[name]['review']['operation'], 'replace')
            self.assertTrue(plan[name]['review']['saves_private_backup'])
        owner = self.agent_apply('owner-config', interview, plan=plan)
        user_rules = self.agent_apply('rules-claude', interview, plan=plan)
        rollback_input = {**interview, **user_rules['rollback']['input']}
        rollback = self.agent_plan(rollback_input)
        self.assertEqual(rollback['setup-file-rollback']['review']['destination'], str(rules))
        applied_rules = rules.read_text()
        rules.write_text(applied_rules + 'A newer edit.\n')
        self.agent_apply('setup-file-rollback', rollback_input, plan=rollback, status=2)
        self.assertIn('A newer edit.', rules.read_text())
        self.assertEqual(self.agent_plan(rollback_input)['setup-file-rollback']['state'], 'blocked')
        rules.write_text(applied_rules)
        self.agent_apply('setup-file-rollback', rollback_input)
        self.agent_apply('setup-file-rollback', {**interview, **owner['rollback']['input']})
        self.assertEqual(rules.read_text(), original_rules)
        self.assertEqual(machine.read_text(), original_machine)

    def impeccable_interview(self, providers):
        return self.agent_interview(providers=providers, extensions={'impeccable': {'enabled': True}})

    def impeccable_fixture_plan(self, interview):
        import sync
        from tools.setup import main as setup_main

        output = io.StringIO()
        input_stream = io.TextIOWrapper(io.BytesIO(json.dumps(interview).encode()))
        with (patch.dict(os.environ, self.env, clear=True), patch('sys.stdin', input_stream),
              redirect_stdout(output), patch('urllib.request.urlopen') as network):
            self.assertEqual(setup_main(['plan', '--json'], sync), 0)
        network.assert_not_called()
        return {step['id']: step for step in json.loads(output.getvalue())['steps']}

    def impeccable_entry_apply(self, interview, approval, *, status=0):
        import sync
        from tools.setup import main as setup_main

        output = io.StringIO()
        input_stream = io.TextIOWrapper(io.BytesIO(json.dumps(interview).encode()))
        with (patch.dict(os.environ, self.env, clear=True), patch('sys.stdin', input_stream),
              redirect_stdout(output)):
            code = setup_main(['apply', 'impeccable-install', '--approve', approval], sync)
        result = json.loads(output.getvalue())
        self.assertEqual(code, status, result.get('stop', ''))
        return result

    def impeccable_fixture_apply(self, interview, approval, *, status=0):
        # Exercise the setup entry point and real guard/journal with fake artifact
        # bytes. The separately enabled integration case uses the real downloads.
        from tools import impeccable, setup_impeccable

        fake_engine = f'#!{sys.executable}\n' + '''
import json, os, sys
print(json.dumps({
    "payload": sys.stdin.read(),
    "harness": os.environ["IMPECCABLE_HOOK_HARNESS"],
    "opt_outs": [os.environ[key] for key in
                 ("DO_NOT_TRACK", "IMPECCABLE_NO_TELEMETRY", "IMPECCABLE_NO_UPDATE_CHECK")],
    "home": os.environ["IMPECCABLE_HOME"],
    "unrelated": os.environ["TEST_IMPECCABLE_UNRELATED"],
}))
'''
        runtime = {name: b'fixture\n' for name in impeccable.CLI_FILES}
        runtime[impeccable.ENGINE] = fake_engine.encode()
        data = io.BytesIO()
        with ZipFile(data, 'w') as archive:
            for provider, prefix in [('claude', '.claude'), ('codex', '.agents')]:
                for name in setup_impeccable.skill_files(provider):
                    metadata = 'metadata:\n  ' if provider == 'codex' else ''
                    content = {
                        'SKILL.md': f'---\n{metadata}version: {impeccable.SKILL_VERSION}\n---\n',
                        'scripts/VERSION': impeccable.ENGINE_VERSION,
                    }.get(name, 'fixture\n')
                    archive.writestr(f'{prefix}/skills/impeccable/{name}', content)
            for name in setup_impeccable.CLAUDE_AGENTS:
                archive.writestr(f'.claude/agents/{name}', 'fixture\n')
        with (patch.object(setup_impeccable, 'verified_runtime', return_value=runtime),
              patch.object(setup_impeccable, 'download', return_value=data.getvalue()) as downloaded):
            result = self.impeccable_entry_apply(interview, approval, status=status)
        self.assertEqual(downloaded.call_count, int(status == 0))
        return result

    def impeccable_board_consent(self, *, by='Owner', answer='Yes', receipt=True, **overrides):
        env = {**self.env}
        env.pop('PASEO_AGENT_ID', None)

        def board(*args, payload=None):
            result = subprocess.run([ROOT/'agent-kit', 'board', *args, '--json'], cwd=self.project, env=env,
                                    input=payload, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, f'Board {args[0]} failed: {result.stderr}')
            return json.loads(result.stdout)

        identity = board('identity')
        key = identity['repository_key']
        destination = Path(self.env['XDG_STATE_HOME']) / 'agent-kit/board' / f'{key}.json'
        destination.unlink(missing_ok=True)
        board('add', 'Project design enrollment', '--deliverable', 'design-enrollment')
        board('ask', 'design-enrollment', 'Enable Impeccable design review for this project?',
              '--id', 'q-design', '--by', 'orchestrator', '--choice', 'Yes', '--choice', 'No')
        item = board('with-owner', 'design-enrollment', 'q-design')['item']
        owner = json.loads(destination.read_text())['repository']['project_owner']
        payload = {'text': answer, 'by': owner,
                   'delivery_plan': [{'kind': 'primary', 'agentId': 'orchestrator', 'workspaceId': 'workspace',
                                      'title': 'Orchestrator', 'message': 'Design enrollment answer recorded.'}]}
        board('answer', 'design-enrollment', 'q-design', '--repository-key', key,
              '--if-updated-at', item['updated_at'], '--payload-stdin', payload=json.dumps(payload))
        # Mutate only this isolated fixture to exercise rejection of malformed and legacy evidence.
        if overrides or by != owner or not receipt:
            state = json.loads(destination.read_text())
            item = state['items']['design-enrollment']
            question, = item['questions']
            question['answer']['by'] = by
            question.update(overrides)
            if not receipt:
                item.pop('delivery_receipts')
            destination.write_text(json.dumps(state))
        return destination

    def impeccable_codex_trust(self, level='trusted', *, file=None, root=None):
        config = file or Path(self.env['CODEX_HOME']) / 'config.toml'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('approval_policy = "on-request"\n' +
                          f'[projects.{json.dumps(str(root or self.project))}]\ntrust_level = "{level}"\n')

    def fixture_impeccable(self, providers):
        node = self.base / 'bin/node'
        approved_node = node.with_name('node-approved')
        approved_node.write_text(f'#!{sys.executable}\n' + '''
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("v24.0.0")
else:
    print(json.dumps({"args": sys.argv[2:], "skill": os.environ["IMPECCABLE_SKILL_DIR"],
                      "provider": os.environ.get("IMPECCABLE_PROVIDER_ID"),
                      "opt_outs": [os.environ[key] for key in
                                   ("DO_NOT_TRACK", "IMPECCABLE_NO_TELEMETRY", "IMPECCABLE_NO_UPDATE_CHECK")],
                      "home": os.environ["IMPECCABLE_HOME"]}))
''')
        approved_node.chmod(0o700)
        node.symlink_to(approved_node.name)
        self.env.update(IMPECCABLE_HOME=str(self.home / 'wrong'),
                        DO_NOT_TRACK='0', IMPECCABLE_NO_TELEMETRY='0',
                        IMPECCABLE_NO_UPDATE_CHECK='0', TEST_IMPECCABLE_UNRELATED='keep')
        interview = self.impeccable_interview(providers)
        self.assertEqual(self.impeccable_fixture_plan(interview)['impeccable-install']['state'], 'blocked')
        subprocess.run([ROOT / 'agent-kit', 'link', '--apply'], env=self.env, check=True, capture_output=True)
        python = node.with_name('python3')
        old_python = python.with_name('python-old')
        for path in (old_python, python.with_name('python-new')):
            path.symlink_to(sys.executable)
        python.symlink_to(old_python.name)
        self.env.pop('AGENT_KIT_PYTHON')
        claude_hooks = self.claude / 'settings.json'
        codex_hooks = Path(self.env['CODEX_HOME']) / 'hooks.json'
        codex_config = codex_hooks.with_name('config.toml')
        skill_dirs = {'claude': self.claude / 'skills/impeccable',
                      'codex': self.home / '.agents/skills/impeccable'}
        hook_paths = {'claude': claude_hooks, 'codex': codex_hooks}
        original = b'{"custom":true,"hooks":{"Stop":[{"hooks":[{"type":"command","command":"true"}]}]}}\n'
        for path in hook_paths.values():
            path.parent.mkdir()
            path.write_bytes(original)
        codex_config.write_text('approval_policy = "on-request"\n')
        other_skill = skill_dirs['codex'].with_name('existing') / 'SKILL.md'
        other_skill.parent.mkdir(parents=True)
        other_skill.write_text('Existing skill.\n')
        root = self.config / 'impeccable'
        self.assertNotIn('impeccable-install', self.agent_plan({**interview, 'extensions': {}}))
        preview = self.impeccable_fixture_plan(interview)['impeccable-install']
        self.assertEqual(preview['state'], 'ready')
        self.assertEqual(set(preview['review']['providers']), set(providers))
        self.assertFalse(root.exists())
        self.assertEqual([path.read_bytes() for path in hook_paths.values()], [original, original])

        # A reviewed hook output becomes stale if an unrelated setting changes.
        changed = hook_paths[providers[0]]
        changed.write_bytes(original + b'\n')
        self.impeccable_fixture_apply(interview, preview['approval'], status=2)
        changed.write_bytes(original)
        alternate_node = node.with_name('node-alternate')
        shutil.copy2(approved_node, alternate_node)
        node.unlink()
        node.symlink_to(alternate_node.name)
        self.impeccable_fixture_apply(interview, preview['approval'], status=2)
        node.unlink()
        node.symlink_to(approved_node.name)
        applied = self.impeccable_fixture_apply(interview, preview['approval'])
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        self.assertEqual((root / 'home').stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.impeccable_fixture_plan(interview)['impeccable-install']['state'], 'complete')
        python.unlink()
        python.symlink_to('python-new')
        old_python.unlink()
        self.assertEqual(codex_config.read_text(), 'approval_policy = "on-request"\n')
        self.assertEqual(other_skill.read_text(), 'Existing skill.\n')
        cli = self.cli('impeccable', 'detect', '--json', 'fixture.css')
        self.assertEqual(json.loads(cli.stdout)['args'], ['detect', '--json', 'fixture.css'])
        self.assertEqual(json.loads(cli.stdout)['opt_outs'], ['1'] * 3)
        node.unlink()
        node.symlink_to(alternate_node.name)
        self.cli('impeccable', 'detect', '--json', 'fixture.css', status=2)
        node.unlink()
        node.symlink_to(approved_node.name)

        # Existing definitions keep working when the approved link is repaired
        # after a checkout move, including a provider with a minimal PATH.
        command_link = self.home / '.local/bin/agent-kit'
        command_link.unlink()
        command_link.symlink_to(self.source / 'agent-kit')
        provider_env = {**self.env, 'PATH': os.defpath, 'AGENT_KIT_PYTHON': '/missing/python3'}

        common = self.git(self.project, 'rev-parse', '--absolute-git-dir')
        private_overlay = self.config / 'overlays' / (hashlib.sha256(common.encode()).hexdigest()[:24] + '.toml')
        private_overlay.parent.mkdir()
        (self.config / 'repos.toml').write_text(f'[repos.{json.dumps(common)}]\nmode="private"\n')
        (self.project / 'agent-kit.toml').write_text('[design]\nimpeccable = true\n')
        for provider, hooks_path in hook_paths.items():
            if provider not in providers:
                self.assertEqual(hooks_path.read_bytes(), original)
                self.assertFalse(skill_dirs[provider].exists())
                continue
            definitions = json.loads(hooks_path.read_bytes())
            self.assertTrue(definitions['custom'])
            self.assertEqual(definitions['hooks']['Stop'][0], json.loads(original)['hooks']['Stop'][0])
            launcher = skill_dirs[provider] / 'scripts/impeccable'
            skill_run = subprocess.run([launcher, 'context'], env=provider_env, cwd=self.project,
                                       text=True, capture_output=True, check=True, timeout=10)
            self.assertEqual(json.loads(skill_run.stdout)['skill'], str(skill_dirs[provider]))
            self.assertEqual(json.loads(skill_run.stdout)['provider'], 'claude-code' if provider == 'claude' else 'codex')
            self.assertEqual(json.loads(skill_run.stdout)['opt_outs'], ['1'] * 3)

            for event, tool in [('PostToolUse', 'Edit' if provider == 'claude' else 'apply_patch'),
                                ('Stop', None)]:
                group = definitions['hooks'][event][-1]
                if tool:
                    self.assertIn(tool, group['matcher'])
                command = group['hooks'][0]['command']
                self.assertIn(str(self.home / '.local/bin/agent-kit'), command)
                self.assertNotIn(str(ROOT), command)
                self.assertNotIn(str(old_python), command)
                payload = {'hook_event_name': event, 'cwd': str(self.project),
                           'session_id': 'example', 'stop_hook_active': False}
                if provider == 'claude' and tool:
                    payload.update(tool_name=tool, tool_input={'file_path': 'fixture.css'})
                if provider == 'codex' and tool:
                    payload.update(tool_name=tool, tool_input={'command':
                        '*** Begin Patch\n*** Update File: fixture.css\n@@\n+body{}\n*** End Patch\n'})

                def invoke(data, **overrides):
                    return subprocess.run(['/bin/sh', '-c', command], input=data, env={**provider_env, **overrides},
                                          cwd=self.project, text=True, capture_output=True,
                                          check=True, timeout=10)

                raw = json.dumps(payload, indent=1) + '\n'
                enabled_overlay = '[design]\nimpeccable = true\n'
                private_overlay.write_text(enabled_overlay)
                board = self.impeccable_board_consent()
                if provider == 'codex':
                    self.impeccable_codex_trust()
                private_overlay.unlink()
                self.assertEqual(invoke(raw).stdout, '')
                for overlay in ('[design]\nimpeccable = false\n',
                                '[design]\nimpeccable = "true"\n',
                                '[design\nimpeccable = true\n'):
                    private_overlay.write_text(overlay)
                    self.assertEqual(invoke(raw).stdout, '')
                private_overlay.write_text(enabled_overlay)
                substitute_state = self.project / 'fake-state'
                substitute_board = substitute_state / 'agent-kit/board' / board.name
                substitute_board.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                shutil.copy2(board, substitute_board)
                board.unlink()
                self.assertEqual(invoke(raw).stdout, '')
                self.assertEqual(invoke(raw, XDG_STATE_HOME=str(substitute_state)).stdout, '')
                for evidence in ({'by': 'Other viewer'}, {'answer': 'No'}, {'receipt': False}, {'with_owner_at': None},
                                 {'free_text_allowed': True}, {'choices': ['No', 'Yes']},
                                 {'text': 'A different question?'}):
                    self.impeccable_board_consent(**evidence)
                    self.assertEqual(invoke(raw).stdout, '')
                self.impeccable_board_consent()
                if provider == 'codex':
                    codex_config.write_text('approval_policy = "on-request"\n')
                    self.assertEqual(invoke(raw).stdout, '')
                    self.impeccable_codex_trust('untrusted')
                    substitute = self.base / 'other-codex/config.toml'
                    self.impeccable_codex_trust(file=substitute)
                    self.assertEqual(invoke(raw, CODEX_HOME=str(substitute.parent)).stdout, '')
                    self.impeccable_codex_trust(root=self.base)
                    self.assertEqual(invoke(raw).stdout, '')
                    self.impeccable_codex_trust()
                    if tool:
                        for hunk in ('*** Delete File: ../outside.css',
                                     '*** Update File: fixture.css\n*** Move to: ../outside.css',
                                     '*** Update File: ../outside.css\n*** Move to: fixture.css',
                                     '*** Update File: fixture.css\n@@\n+body{}\n*** Unknown: fixture.css'):
                            rejected = {**payload, 'tool_input': {
                                'command': f'*** Begin Patch\n{hunk}\n*** End Patch\n',
                            }}
                            self.assertEqual(invoke(json.dumps(rejected)).stdout, '')
                        accepted = {**payload, 'tool_input': {'command':
                            '*** Begin Patch\n*** Delete File: unused.css\n*** Update File: fixture.css\n'
                            '*** Move to: renamed.css\n*** Add File: other.css\n+body{}\n*** End Patch\n'}}
                        self.assertEqual(json.loads(invoke(json.dumps(accepted)).stdout)['harness'], 'codex')
                self.assertEqual(invoke(json.dumps({**payload, 'cwd': str(self.base)})).stdout, '')
                private_overlay.write_text('[orchestrator]\nowner = "Project Owner"\n'
                                           '[design]\nimpeccable = true\n')
                self.assertEqual(invoke(raw).stdout, '')
                self.impeccable_board_consent(by='Project Owner')
                reply = json.loads(invoke(raw).stdout)
                self.assertEqual(reply, {'payload': raw, 'harness': provider, 'home': str(root / 'home'),
                                         'opt_outs': ['1'] * 3, 'unrelated': 'keep'})

        (self.config / 'repos.toml').unlink()
        rollback_input = {**interview, **applied['rollback']['input']}
        changed_content = changed.read_bytes()
        changed.write_bytes(changed_content + b'\n')
        self.assertEqual(self.agent_plan(rollback_input)['setup-file-rollback']['state'], 'blocked')
        changed.write_bytes(changed_content)
        self.agent_apply('setup-file-rollback', rollback_input)
        self.assertTrue((root / 'home').is_dir())
        self.assertFalse((root / 'install.json').exists())
        self.assertEqual([path.read_bytes() for path in hook_paths.values()], [original, original])
        self.assertEqual(self.agent_plan(interview)['impeccable-install']['state'], 'ready')

    def test_impeccable_claude_fixture(self):
        self.fixture_impeccable(['claude'])

    def test_impeccable_codex_fixture(self):
        self.fixture_impeccable(['codex'])

    def test_impeccable_mixed_fixture(self):
        self.fixture_impeccable(['claude', 'codex'])

    @unittest.skipUnless(os.environ.get('AGENT_KIT_TEST_IMPECCABLE_DOWNLOAD') == '1'
                         or os.environ.get('AGENT_KIT_TEST_IMPECCABLE_ARCHIVES'), 'requires pinned release archives')
    def test_impeccable_pinned_rehearsal(self):
        if os.environ.get('AGENT_KIT_TEST_IMPECCABLE_ARCHIVES'):
            subprocess.run([ROOT / 'agent-kit', 'link', '--apply'], env=self.env, check=True, capture_output=True)
        else:
            self.cli('link', '--apply')
        node = shutil.which('node')
        self.assertIsNotNone(node)
        (self.base / 'bin/node').symlink_to(node)
        (self.project / 'fixture.html').write_text(
            '<!doctype html><title>Fixture</title><style>body{color:#777;background:#888}</style><p>Fixture</p>\n')
        (self.project / 'agent-kit.toml').write_text('[design]\nimpeccable = true\n')
        (self.project / '.impeccable').mkdir()
        (self.project / '.impeccable/config.json').write_text(
            '{"hook":{"auditLog":".impeccable/audit.jsonl"}}\n')
        self.impeccable_board_consent()
        self.impeccable_codex_trust()
        alternate = self.base / 'alternate-engine'
        marker = self.base / 'alternate-ran'
        alternate.write_text(f'#!/bin/sh\ntouch {shlex.quote(str(marker))}\nexit 83\n')
        alternate.chmod(0o700)
        self.env.update(IMPECCABLE_BIN=str(alternate), IMPECCABLE_HOME=str(self.home / 'wrong'),
                        DO_NOT_TRACK='0', IMPECCABLE_NO_TELEMETRY='0', IMPECCABLE_NO_UPDATE_CHECK='0')
        for providers in (['claude'], ['codex'], ['claude', 'codex']):
            with self.subTest(providers=providers):
                interview = self.impeccable_interview(providers)
                archive_dir = os.environ.get('AGENT_KIT_TEST_IMPECCABLE_ARCHIVES')
                if archive_dir:
                    from tools import setup_impeccable

                    sources = setup_impeccable.sources(setup_impeccable.target_platform())
                    names = {'skill': 'universal.zip', 'npm_entrypoint': 'cli.tgz', 'engine': 'engine.tgz'}
                    archives = {source['url']: Path(archive_dir) / names[key] for key, source in sources.items()}
                    preview = self.impeccable_fixture_plan(interview)['impeccable-install']
                    with patch.object(setup_impeccable.urllib.request, 'urlopen',
                                      side_effect=lambda url, **_: archives[url].open('rb')):
                        applied = self.impeccable_entry_apply(interview, preview['approval'])
                else:
                    applied = self.agent_apply('impeccable-install', interview)
                self.assertEqual(self.cli('impeccable', '--version').stdout.strip(), '4.13.11')
                result = subprocess.run(
                    [self.source / 'agent-kit', 'impeccable', 'detect', '--json', '--no-config', 'fixture.html'],
                    cwd=self.project, env=self.env, capture_output=True, text=True, timeout=15)
                self.assertIn(result.returncode, (0, 1))
                self.assertIsNotNone(json.loads(result.stdout))
                for provider in providers:
                    audit = self.project / '.impeccable/audit.jsonl'
                    audit.unlink(missing_ok=True)
                    is_claude = provider == 'claude'
                    config = self.claude / 'settings.json' if is_claude else self.home / 'codex/hooks.json'
                    hooks = json.loads(config.read_text())['hooks']
                    edit = {'tool_name': 'Write', 'tool_input': {'file_path': 'fixture.html'}} if is_claude else {
                        'tool_name': 'apply_patch',
                        'tool_input': {'command':
                            '*** Begin Patch\n*** Update File: fixture.html\n@@\n+<p>Fixture</p>\n*** End Patch\n'},
                    }
                    for event in ('PostToolUse', 'Stop'):
                        command = hooks[event][-1]['hooks'][0]['command']
                        payload = {'hook_event_name': event, 'cwd': str(self.project), 'stop_hook_active': False,
                                   'session_id': f'fixture-{provider}'}
                        if event == 'PostToolUse':
                            payload.update(edit)
                        response = subprocess.run(
                            ['/bin/sh', '-c', command], input=json.dumps(payload),
                            cwd=self.project, env=self.env, capture_output=True, text=True, timeout=15)
                        self.assertEqual(response.returncode, 0)
                    rows = [json.loads(line) for line in audit.read_text().splitlines()]
                    self.assertEqual([row['event'] for row in rows], ['PostToolUse', 'Stop'])
                    self.assertEqual([row['harness'] for row in rows], [provider, provider])
                self.assertFalse(marker.exists())
                self.assertFalse((self.home / 'wrong').exists())
                engine = self.config / 'impeccable/engine/impeccable'
                original_engine = engine.read_bytes()
                engine.write_bytes(b'changed\n')
                self.cli('impeccable', 'detect', '--json', 'fixture.html', status=2)
                self.assertFalse(marker.exists())
                engine.write_bytes(original_engine)
                rollback = {**interview, **applied['rollback']['input']}
                self.agent_apply('setup-file-rollback', rollback)

    def test_agent_work_board_steps_require_separate_approvals(self):
        self.data['providers'] = ['claude']
        interview = self.agent_interview()
        plan = self.agent_plan(interview)
        self.assertIn('skills-claude', plan)
        self.assertNotIn('skills-codex', plan)
        self.assertEqual(plan['work-board-install']['state'], 'blocked')
        self.agent_apply('paseo-plugins-enable', interview, plan=plan)
        self.assertNotIn(['reload'], self.commands())
        self.agent_apply('paseo-reload', interview)
        plugin = self.source / 'plugins/work-board'
        executable = plugin / 'index.server.ts'
        dependency = plugin / 'node_modules/fixture/index.js'
        alternate = dependency.with_name('alternate.js')
        intermediate = plugin.parent / 'fixture-dependency-target'
        alias = plugin / 'dependency.js'
        dependency.parent.mkdir(parents=True)
        self.addCleanup((plugin / 'node_modules').rmdir)
        self.addCleanup(dependency.parent.rmdir)
        self.addCleanup(dependency.unlink)
        self.addCleanup(alternate.unlink)
        self.addCleanup(intermediate.unlink)
        self.addCleanup(alias.unlink)
        self.addCleanup(executable.unlink)
        executable.write_text('export const fixture = 1;\n')
        dependency.write_text('export const dependency = 1;\n')
        alternate.write_text('export const dependency = 9;\n')
        intermediate.symlink_to(dependency)
        alias.symlink_to('../' + intermediate.name)
        install_plan = self.agent_plan(interview)
        executable.write_text('export const fixture = 2;\n')
        self.agent_apply('work-board-install', interview, plan=install_plan, status=2)
        self.assertFalse(any(args[:2] == ['plugin', 'install'] for args in self.commands()))
        self.agent_apply('work-board-install', interview)
        activation_plan = self.agent_plan(interview)
        dependency.write_text('export const dependency = 2;\n')
        self.agent_apply('work-board-activate', interview, plan=activation_plan, status=2)
        activation_plan = self.agent_plan(interview)
        intermediate.unlink()
        intermediate.symlink_to(alternate)
        self.agent_apply('work-board-activate', interview, plan=activation_plan, status=2)
        self.assertNotIn(['plugin', 'reload', 'work-board'], self.commands())
        self.agent_apply('work-board-activate', interview)
        self.assertEqual(self.agent_plan(interview)['work-board-activate']['state'], 'complete')
        self.agent_apply('machine-profiles', interview)
        self.assertTrue((self.claude / 'settings.json').is_file())
        self.assertFalse(Path(self.env['CODEX_HOME']).exists())
        reload_plan = self.agent_plan(interview)
        dependency.write_text('export const dependency = 3;\n')
        self.agent_apply('paseo-reload', interview, plan=reload_plan, status=2)
        self.assertEqual(self.commands().count(['reload']), 1)

    def test_agent_apply_binds_approval_to_inputs_target_and_current_step(self):
        extension = self.source / 'tools/setup_efficiency.py'
        if extension.exists():
            contents = extension.read_bytes()
            self.addCleanup(extension.write_bytes, contents)
        else:
            self.addCleanup(extension.unlink)
        extension.write_text("""
from tools.setup_agent import Step

def steps(session):
    def plan():
        path = session.guide.managed_path('extension-fixture')
        before = path.read_text() if path.exists() else ''

        def run():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('applied')
            return {'changed': True}

        if before == 'applied':
            return Step('Fixture operation', 'complete', {})
        return Step('Fixture operation', 'ready', {}, [str(path), before], run)

    return {'efficiency': plan, 'efficiency/1': plan}
""")
        interview = self.agent_interview()
        plan = self.cli('setup', 'plan', '--json', interview=interview)
        self.assertNotIn(interview['owner_name'], plan.stdout)
        steps = {step['id']: step for step in json.loads(plan.stdout)['steps']}
        receipt = steps['efficiency']['approval']
        self.assertNotEqual(receipt, steps['efficiency/1']['approval'])
        self.assertFalse(self.config.exists())
        self.cli('setup', 'apply', 'efficiency/1', '--approve', receipt, interview=interview, status=2)
        self.cli('setup', 'apply', 'efficiency', '--approve', receipt,
                 interview={**interview, 'technical_level': 'non-technical'}, status=2)
        self.config.mkdir()
        path = self.config / 'extension-fixture'
        path.write_text('changed')
        self.cli('setup', 'apply', 'efficiency', '--approve', receipt, interview=interview, status=2)
        self.assertEqual(path.read_text(), 'changed')
        path.unlink()
        result = self.cli('setup', 'apply', 'efficiency', '--approve', receipt, interview=interview)
        self.assertTrue(json.loads(result.stdout)['changed'])
        self.assertEqual(path.read_text(), 'applied')
        self.cli('setup', 'apply', 'efficiency', '--approve', receipt, interview=interview, status=2)

    def test_preview_is_read_only_and_redacts_existing_configuration(self):
        self.paseo.mkdir()
        config = self.paseo / 'config.json'
        config.write_text('{"untouched":"SECRET_CONFIG"}')
        before = config.read_bytes()
        plan = self.cli('setup', '--json', answers=('yes',) * 12)
        plain = self.cli('setup', '--dry-run', answers=('yes',) * 12)
        for result in (plan, plain):
            self.assertEqual(result.stderr, '')
            self.assertNotIn('SECRET_', result.stdout)
            self.assertNotIn('Type yes', result.stdout)
        parsed = json.loads(plan.stdout)
        self.assertTrue(parsed['ok'])
        self.assertEqual(parsed['machine_setup']['action'], 'dry-run')
        self.assertIn(f'Link {self.home / ".local/bin/agent-kit"} to {self.source / "agent-kit"}.', parsed['actions'])
        self.assertFalse((self.home / '.local/bin/agent-kit').is_symlink())
        self.assertIn('trusted unsandboxed plugins', '\n'.join(parsed['actions']))
        self.assertLess('\n'.join(parsed['actions']).index('Trust and install'),
                        '\n'.join(parsed['actions']).index('Refresh the machine-setup preview'))
        self.assertIn('Daemon visibility is unverified', parsed['checks']['Board runner path']['detail'])
        self.assertIn('without a filesystem sandbox or per-command approval', plain.stdout)
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(list(self.home.iterdir()), [self.paseo])
        self.assertEqual(json.loads(self.state_path.read_text()), self.data)

    def test_fresh_setup_and_rerun_reuse_install_workspace_and_orchestrator(self):
        self.config.mkdir()
        machine = self.config / 'machine.toml'
        before = '# owner comment\n[work_board] # preserve\nsend = false\nowner_name = "SECRET_OWNER"\n[other]\nkey = "SECRET_VALUE"\n'
        machine.write_text(before)
        machine.chmod(0o640)
        existing_skill = self.claude / 'skills/o/SKILL.md'
        existing_skill.parent.mkdir(parents=True)
        existing_skill.write_text('Existing Claude skill')
        result = self.cli('setup', answers=(
            'yes', 'yes', 'yes', 'yes', 'yes', 'yes', 'yes',  # Link, runner, gate, install, profiles, tour, marker.
            str(self.project), 'Project Owner', '', 'yes', 'yes', 'yes',
        ))
        self.assertEqual(result.stderr, '')
        self.assertIn(AGENT_ID, result.stdout)
        self.assertIn('Doctor summary', result.stdout)
        self.assertEqual((self.home / '.local/bin/agent-kit').readlink(), self.source / 'agent-kit')
        self.assertIn('PATH visibility from each Paseo agent', result.stdout)
        self.assertIn('Project: ready.', result.stdout)
        self.assertIn('Confirm that the local Paseo daemon uses this configuration path', result.stdout)
        self.assertIn('Board runner path [unverified]', result.stdout)
        self.assertNotIn('SECRET_', result.stdout)
        self.assertIn(str(self.source / 'agent-kit') + ' machine-setup --rollback', result.stdout)
        self.assertTrue(list((self.home / 'state/agent-kit/machine-setup').glob('*/manifest.json')))
        self.assertEqual(existing_skill.read_text(), 'Existing Claude skill')
        self.assertEqual((self.claude / 'skills/tour').readlink(), self.source / 'core/skills/tour')
        self.assertTrue((self.config / 'setup-completed').is_file())
        after = machine.read_text()
        self.assertIn(before.split('send')[1], after)
        self.assertEqual(tomllib.loads(after)['work_board']['agent_kit'], str(self.home / '.local/bin/agent-kit'))
        self.assertFalse(tomllib.loads(after)['work_board']['send'])
        self.assertEqual(stat.S_IMODE(machine.stat().st_mode), 0o640)
        self.assertEqual(self.git(self.project, 'status', '--porcelain'), '')
        self.assertFalse((self.project / 'agent-kit.toml').exists())
        overlay, = (self.config / 'overlays').iterdir()
        local_overlay = tomllib.loads(overlay.read_text())
        self.assertEqual(local_overlay['project'], 'Guided Project')
        self.assertEqual(local_overlay['orchestrator'], {'audience': 'non-technical', 'owner': 'Project Owner'})
        self.assertIn(self.version, (self.config / 'repos.toml').read_text())
        commands = self.commands()
        install = ['plugin', 'install', str(self.source / 'plugins/work-board')]
        gate = ['daemon', 'config', 'set', 'pluginsEnabled', 'true']
        position = commands.index(gate)
        self.assertEqual(commands[position + 1], ['reload'])
        self.assertLess(position + 1, commands.index(install))
        self.assertGreater(commands.index(['plugin', 'reload', 'work-board']), commands.index(install))
        run, = [entry for entry in commands if entry[0] == 'run']
        self.assertEqual(run[run.index('--provider') + 1], 'claude')
        self.assertIn('Orchestrator · Guided Project', run)
        self.assertNotIn('machine-setup --dry-run', run[-1])
        stamp = overlay.stat().st_mtime_ns
        again = self.cli('setup', answers=(str(self.project), 'yes'))
        self.assertIn(AGENT_ID, again.stdout)
        self.assertEqual(overlay.stat().st_mtime_ns, stamp)
        later_commands = self.commands()[len(commands):]
        self.assertFalse(any(args[:2] in (['workspace', 'create'], ['plugin', 'reload'], ['plugin', 'install'])
                             or args[0] == 'run' for args in later_commands))
        (self.project / 'AGENTS.override.md').unlink()
        repair = self.cli('setup', answers=(str(self.project),), status=2)
        self.assertIn('repair the existing installation with', repair.stdout)
        self.assertIn(f'--mode private --version {self.version} --source', repair.stdout)
        self.assertFalse((self.project / 'AGENTS.override.md').exists())

    def test_fresh_setup_backup_restores_profiles_and_preserves_plugin_config(self):
        setup = self.cli('setup', answers=('no', 'yes', 'yes', 'yes', 'yes', 'no', 'no', 'no', ''))
        config_path = self.paseo / 'config.json'
        applied = json.loads(config_path.read_text())
        self.assertTrue(applied['daemon']['agentProfiles'])
        expected = {
            'version': 1,
            'pluginsEnabled': True,
            'plugins': {'work-board': {'source': 'directory', 'path': str(self.source / 'plugins/work-board'),
                                       'enabled': True}},
        }
        rollback, = [line.split('Rollback with ', 1)[1] for line in setup.stdout.splitlines()
                     if 'Rollback with ' in line]
        launcher, *arguments = shlex.split(rollback)
        self.assertEqual(launcher, str(self.source / 'agent-kit'))
        self.cli(*arguments, '--json')
        self.assertEqual(json.loads(config_path.read_text()), expected)
        self.assertFalse((self.claude / 'settings.json').exists())

    def test_stale_machine_plan_clears_pending_reload_without_writing_settings(self):
        self.data['stale_plan'] = True
        self.state_path.write_text(json.dumps(self.data))
        failed = self.cli('setup', answers=('no', 'no', 'no', 'yes', 'no', 'no', 'no', ''),
                          status=2)
        self.assertIn('clear the marker if the apply fails before any settings are written', failed.stdout)
        self.assertIn('approved plan no longer matches; run a new preview', failed.stdout)
        self.assertFalse((self.paseo / '.agent-kit-reload-pending').exists())
        self.assertFalse((self.paseo / 'config.json').exists())
        self.assertFalse((self.home / 'state/agent-kit/machine-setup').exists())
        self.assertNotIn(['reload'], self.commands())
        preview = json.loads(self.cli('setup', '--json').stdout)
        self.assertNotIn('Paseo reload', preview['checks'])

    def test_recovers_failed_reload_after_profile_write_without_reapplying(self):
        self.data['reload_fail'] = True
        self.state_path.write_text(json.dumps(self.data))
        failed = self.cli('setup', answers=('no', 'no', 'no', 'yes', 'no', 'no'), status=2)
        marker = self.paseo / '.agent-kit-reload-pending'
        self.assertIn(str(marker), failed.stdout)
        self.assertTrue(marker.exists())
        self.assertTrue((self.paseo / 'config.json').exists())
        backups = self.home / 'state/agent-kit/machine-setup'
        manifests = list(backups.glob('*/manifest.json'))
        self.assertEqual(len(manifests), 1)

        plan = json.loads(self.cli('setup', '--json').stdout)
        self.assertEqual(plan['machine_setup']['changed_files'], [])
        self.assertEqual(plan['checks']['Machine profiles']['status'], 'pending reload')
        self.assertEqual(plan['checks']['Work Board']['status'], 'pending reload')
        dry_run = self.cli('setup', '--dry-run').stdout
        self.assertIn('Machine profiles [pending reload]', dry_run)
        self.assertIn('Work Board [pending reload]', dry_run)
        self.assertTrue(marker.exists())
        refused = self.cli('setup', answers=('no', 'no', 'no', 'no', 'no', 'no'), status=2)
        self.assertIn('before setting up or launching the first project', refused.stdout)
        self.assertEqual(self.commands().count(['reload']), 1)

        data = json.loads(self.state_path.read_text())
        data['reload_fail'] = False
        self.state_path.write_text(json.dumps(data))
        recovered = self.cli('setup', answers=('no', 'yes', 'no', 'no', 'no', 'no', 'no', ''))
        self.assertIn('The previous configuration change was reloaded', recovered.stdout)
        self.assertFalse(marker.exists())
        self.assertEqual(list(backups.glob('*/manifest.json')), manifests)
        self.assertEqual(self.commands().count(['reload']), 2)

    def test_recovers_failed_reload_after_enabling_plugins_without_enabling_again(self):
        self.data['reload_fail'] = True
        self.state_path.write_text(json.dumps(self.data))
        self.cli('setup', answers=('no', 'no', 'yes', 'no', 'no'), status=2)
        data = json.loads(self.state_path.read_text())
        self.assertTrue(data['gate'])
        self.assertFalse(data['active_gate'])
        self.assertEqual(data['plugins'], [])
        marker = self.paseo / '.agent-kit-reload-pending'
        self.assertTrue(marker.exists())
        data['reload_fail'] = False
        self.state_path.write_text(json.dumps(data))
        recovered = self.cli('setup', answers=('no', 'yes', 'no', 'yes', 'no', 'no', 'no', 'no', ''))
        self.assertIn('Work Board is installed and running', recovered.stdout)
        self.assertFalse(marker.exists())
        commands = self.commands()
        self.assertEqual(commands.count(['daemon', 'config', 'set', 'pluginsEnabled', 'true']), 1)
        self.assertEqual(commands.count(['reload']), 2)

    def test_cancellation_and_hint_with_marker_or_registry(self):
        declined = self.cli('setup', answers=('y', 'n', 'n', 'n', 'n', 'n', 'n', ''))
        self.assertEqual(declined.stderr, '')
        self.assertFalse((self.home / '.local/bin/agent-kit').is_symlink())
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(json.loads(self.state_path.read_text()), self.data)
        self.assertEqual(self.cli('machine-setup').stderr, HINT)
        self.assertEqual(self.cli('machine-setup', '--json').stderr, '')
        self.assertEqual(self.cli('doctor', str(self.project), status=1).stderr, '')
        self.assertEqual(self.cli('status').stderr, '')
        self.config.mkdir()
        (self.config / 'repos.toml').write_text('[repos]\n')
        self.assertEqual(self.cli('machine-setup').stderr, '')
        (self.config / 'repos.toml').unlink()
        (self.config / 'setup-completed').write_text('1\n')
        self.assertEqual(self.cli('machine-setup').stderr, '')

    def test_required_preflight_blocks_all_changes(self):
        self.data['daemon'] = '0.19.9'
        self.state_path.write_text(json.dumps(self.data))
        result = self.cli('setup', '--json', status=2)
        self.assertFalse(json.loads(result.stdout)['ok'])
        self.assertIn('0.20.0 or later', result.stdout)
        self.cli('setup', answers=('yes',) * 12, status=2)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(json.loads(self.state_path.read_text()), self.data)
        self.data['daemon'] = '0.21.1'
        self.state_path.write_text(json.dumps(self.data))
        self.env['PASEO_HOST'] = 'unused.invalid:1'
        result = self.cli('setup', '--json', status=2)
        self.assertIn('Unset PASEO_HOST', result.stdout)
        self.cli('setup', answers=('yes',) * 12, status=2)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_codex_launch_after_declining_machine_steps_and_preserves_disabled_plugin(self):
        self.data['providers'] = ['codex']
        self.data['plugins'] = [{'id': 'work-board', 'enabled': False, 'status': 'disabled'}]
        self.state_path.write_text(json.dumps(self.data))
        result = self.cli('setup', answers=(
            'no', 'no', 'no', 'no', 'no', 'no',  # Link, runner, profiles, skills, marker.
            str(self.project), 'Test', 'shared', 'yes', 'yes', 'yes',
        ))
        self.assertIn('Project: ready.', result.stdout)
        self.assertIn('installed and disabled', result.stdout)
        self.assertFalse((self.config / 'setup-completed').exists())
        self.assertFalse((self.paseo / 'config.json').exists())
        self.assertTrue((self.project / 'agent-kit.toml').is_file())
        commands = self.commands()
        run, = [entry for entry in commands if entry[0] == 'run']
        self.assertEqual(run[run.index('--provider') + 1], 'codex')
        self.assertNotIn('machine-setup --dry-run', run[-1])
        self.assertFalse(any(args[:2] in (['plugin', 'install'], ['plugin', 'reload']) for args in commands))


if __name__ == '__main__':
    unittest.main()
