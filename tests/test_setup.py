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
    result = [{'provider': provider, 'status': 'available',
               'enabled': 'Enabled', 'modes': ['auto', 'full-access']}
              for provider in state['providers']]
elif args[:2] == ['provider', 'models']:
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
    state['plugins'] = [{'id': 'work-board', 'enabled': True, 'status': 'starting'}]
    write_config('plugins', [{'id': 'work-board', 'path': args[2], 'enabled': True}])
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


class SetupTests(unittest.TestCase):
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
        scratch = tempfile.TemporaryDirectory()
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
        response = json.dumps(interview) if interview is not None else ('\n'.join(answers) + '\n') if answers else ''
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

    def test_agent_apply_binds_approval_to_inputs_target_and_current_step(self):
        extension = self.source / 'tools/setup_efficiency.py'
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
        self.addCleanup(extension.unlink)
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
        self.assertEqual(tomllib.loads(after)['work_board']['agent_kit'], str(self.source / 'agent-kit'))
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
            'plugins': [{'id': 'work-board', 'path': str(self.source / 'plugins/work-board'), 'enabled': True}],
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
