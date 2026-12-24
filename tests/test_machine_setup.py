import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest

from test_isolation import IsolatedTestCase
from unittest.mock import patch

from tools import machine_setup

ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = [
    {'provider': 'claude', 'status': 'available', 'enabled': 'Enabled',
     'defaultMode': 'auto', 'modes': 'Plan Mode, Accept File Edits, Auto mode, Bypass'},
    {'provider': 'codex', 'status': 'available', 'enabled': 'Enabled',
     'defaultMode': 'auto-review', 'modes': 'Default Permissions, Auto-review, Full Access'},
]
CLAUDE_MODELS = [
    {'id': 'claude-opus-5-5', 'thinkingOptionIds': ['medium', 'high']},
    {'id': 'claude-sonnet-5', 'thinkingOptionIds': ['medium', 'high']},
    {'id': 'claude-haiku-4-5', 'thinkingOptionIds': ['none']},
]
CODEX_MODELS = [
    {'id': name, 'thinkingOptionIds': ['medium', 'high'], 'contextWindow': 1_000_000}
    for name in ('gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6-luna')
]
CLAUDE_ENV = {
    'CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS': '15000',
    'CLAUDE_CODE_AUTO_COMPACT_WINDOW': '300000',
}


class MachineSetupTests(IsolatedTestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(scratch).resolve()
        self.home = self.base / 'home'
        self.home.mkdir()
        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        self.fixture = self.base / 'discovery.json'
        self.commands = self.base / 'commands'
        paseo = bin_dir / 'paseo'
        paseo.write_text(f'#!{sys.executable}\n' + """
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
assert 'PASEO_HOST' not in os.environ
assert args[-3:] == ['--json', '--home', os.environ['PASEO_HOME']]
with open(os.environ['SETUP_COMMANDS'], 'a') as log:
    print(' '.join(args[:-3]), file=log)
data = json.loads(Path(os.environ['SETUP_FIXTURE']).read_text())
key = 'providers' if args[1] == 'ls' else args[2]
if key not in data:
    print('PRIVATE_CLI_DIAGNOSTIC', file=sys.stderr)
    sys.exit(1)
print(json.dumps(data[key]))
""")
        paseo.chmod(0o700)
        self.env = {
            'HOME': str(self.home),
            'PASEO_HOME': str(self.home / 'paseo'),
            'CODEX_HOME': str(self.home / 'codex'),
            'CLAUDE_CONFIG_DIR': str(self.home / 'claude'),
            'XDG_CONFIG_HOME': str(self.home / 'config'),
            'XDG_STATE_HOME': str(self.home / 'state'),
            'XDG_DATA_HOME': str(self.home / 'data'),
            'PATH': str(bin_dir) + os.pathsep + os.defpath,
            'SETUP_COMMANDS': str(self.commands),
            'SETUP_FIXTURE': str(self.fixture),
            'PYTHONDONTWRITEBYTECODE': '1',
        }
        self.enterContext(patch.dict(os.environ, self.env))
        os.environ.pop('AGENT_KIT_LAUNCHED_BY_RUNNER', None)
        os.environ.pop('AGENT_KIT_CONFIG_HOME', None)
        self.paths, self.backups = machine_setup.locations()
        self.discovery()

    def discovery(self, providers=PROVIDERS[:1], claude=CLAUDE_MODELS, codex=CODEX_MODELS):
        self.fixture.write_text(json.dumps({'providers': providers, 'claude': claude, 'codex': codex}))

    def command(self, *args, status=0, as_json=True):
        result = subprocess.run(
            [sys.executable, str(ROOT / 'sync.py'), 'machine-setup', *args, *(['--json'] if as_json else [])],
            capture_output=True, text=True, cwd=self.home, check=False,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertEqual(result.stderr, '')
        return json.loads(result.stdout) if as_json else result.stdout

    def write(self, name, data):
        path = self.paths[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def profiles(self):
        config = json.loads(self.paths['paseo'].read_text())
        return {row['name']: row for row in config['daemon']['agentProfiles']}

    def test_empty_claude_home_dry_run_apply_and_rollback(self):
        self.discovery(claude=[*CLAUDE_MODELS[:2], {**CLAUDE_MODELS[2], 'contextWindow': 200_000}])
        preview = self.command()
        self.assertEqual(preview['action'], 'dry-run')
        self.assertEqual(preview['preset'], 'claude')
        self.assertIn('availability', preview['reason'])
        self.assertIn('subscription', preview['discovery_limits'])
        self.assertTrue(preview['reload_required'])
        self.assertEqual(preview['proposed_values']['claude']['autoCompactWindow'], 300_000)
        self.assertEqual(preview['proposed_values']['claude']['env'], CLAUDE_ENV)
        self.assertEqual(set(preview['changed_files']), {str(self.paths[name]) for name in ('paseo', 'claude')})
        self.assertIsNone(preview['backup_stamp'])
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertIn('- [file absent]', self.command('--dry-run', as_json=False))

        applied = self.command('--apply')
        self.assertEqual(json.loads(self.paths['claude'].read_text()),
                         {'autoCompactWindow': 300_000, 'env': CLAUDE_ENV})
        roles = self.profiles()
        for role, family in {
            'Orchestrator': 'opus', 'Risk Reviewer': 'opus', 'Lead': 'sonnet',
            'Implementer': 'sonnet', 'Code Reviewer': 'sonnet', 'Scout': 'sonnet',
            'Watcher': 'haiku', 'Focused Worker': 'haiku',
        }.items():
            self.assertIn(f'-{family}-', roles[role]['model'])
            self.assertEqual(roles[role]['modeId'], 'auto')
        self.assertNotIn('thinkingOptionId', roles['Watcher'])
        self.assertEqual(len({row['id'] for row in roles.values()}), len(roles))
        for name in ('paseo', 'claude'):
            self.assertEqual(stat.S_IMODE(self.paths[name].stat().st_mode), 0o600)
        stamp = applied['backup_stamp']
        self.assertTrue(stamp)
        self.assertFalse(self.paths['codex'].parent.exists())
        self.assertNotIn('models codex', self.commands.read_text())

        with patch.dict(os.environ, {'PASEO_HOST': 'unrelated.example:5000'}):
            again = self.command('--apply')
        self.assertEqual(again['changed_files'], [])
        self.assertIsNone(again['backup_stamp'])
        self.assertFalse(again['reload_required'])

        restored = self.command('--rollback', stamp)
        self.assertTrue(restored['reload_required'])
        self.assertFalse(any(path.exists() for path in self.paths.values()))
        self.assertIn('already', self.command('--rollback', stamp, status=2)['error'])

    def test_existing_setup_without_compaction_env_has_pending_claude_change(self):
        self.command('--apply')
        path = self.paths['claude']
        settings = json.loads(path.read_text())
        settings['env'].pop('CLAUDE_CODE_AUTO_COMPACT_WINDOW')
        original = json.dumps(settings).encode()
        path.write_bytes(original)

        preview = self.command('--dry-run')
        self.assertEqual(preview['changed_files'], [str(path)])
        self.assertEqual(preview['proposed_values']['claude']['env'], CLAUDE_ENV)
        self.assertIn('CLAUDE_CODE_AUTO_COMPACT_WINDOW', self.command('--dry-run', as_json=False))
        self.assertEqual(path.read_bytes(), original)

        applied = self.command('--apply', '--expect-plan', preview['plan_id'])
        self.assertEqual(applied['changed_files'], [str(path)])
        self.assertEqual(json.loads(path.read_text())['env'], CLAUDE_ENV)
        updated = self.command()
        self.assertEqual(updated['changed_files'], [])
        self.assertNotEqual(updated['plan_id'], preview['plan_id'])
        self.command('--rollback', applied['backup_stamp'])
        self.assertEqual(path.read_bytes(), original)

    def test_mixed_preserves_unrelated_json_and_toml_and_backs_up_originals(self):
        self.discovery(PROVIDERS)
        custom = {'id': 'custom', 'name': 'Personal', 'provider': 'opencode', 'notes': 'PRIVATE_PROFILE'}
        paseo = {
            'version': 1, 'app': {'baseUrl': 'PRIVATE_URL'},
            'daemon': {'auth': {'passwordHash': 'PRIVATE_HASH'}, 'agentProfiles': [
                {'id': 'my-lead', 'name': 'Lead', 'provider': 'codex', 'notes': 'PRIVATE_NOTES',
                 'featureValues': {'fast_mode': True}}, custom,
            ]},
        }
        claude = {'env': {'ANTHROPIC_AUTH_TOKEN': 'PRIVATE_TOKEN'}, 'autoCompactWindow': 33}
        toml = (
            b'# PRIVATE_COMMENT\r\n"model_auto_compact_token_limit" \t= 14_000 # custom\r\n'
            b'tool_output_token_limit = 15_000 # keep this comment\r\n'
            b'prompt = """\r\nmodel_auto_compact_token_limit = 17\r\n"""\r\n'
            b'[profiles.personal]\r\nmodel_auto_compact_token_limit = 22\r\n'
            b'tool_output_token_limit = 7\r\nsecret = "PRIVATE_TOML"\r\n'
        )
        old = {'paseo': json.dumps(paseo).encode(), 'claude': json.dumps(claude).encode(), 'codex': toml}
        for name, value in old.items():
            self.write(name, value).chmod(0o640)
        text = self.command(as_json=False)
        self.assertIn('existing values redacted', text)
        self.assertNotIn('PRIVATE_', text)
        report = self.command('--apply')
        self.assertEqual(report['preset'], 'mixed')
        self.assertNotIn('PRIVATE_', json.dumps(report))
        self.assertEqual(report['proposed_values']['claude']['autoCompactWindow'], 300_000)
        self.assertEqual(report['proposed_values']['claude']['env'], CLAUDE_ENV)
        self.assertEqual(report['proposed_values']['codex']['model_auto_compact_token_limit'], 250_000)
        self.assertEqual(report['proposed_values']['codex']['tool_output_token_limit'], 12_000)
        self.assertEqual(self.paths['codex'].read_bytes(), toml.replace(b'14_000', b'250000').replace(b'15_000', b'12000'))
        self.assertEqual(json.loads(self.paths['claude'].read_text())['env'],
                         {**claude['env'], **CLAUDE_ENV})
        self.assertEqual(json.loads(self.paths['paseo'].read_text())['daemon']['auth'], paseo['daemon']['auth'])
        roles = self.profiles()
        self.assertEqual(roles['Personal'], custom)
        self.assertEqual(roles['Orchestrator']['provider'], 'claude')
        self.assertEqual(roles['Lead']['provider'], 'codex')
        self.assertEqual((roles['Lead']['id'], roles['Lead']['notes']), ('my-lead', 'PRIVATE_NOTES'))
        self.assertEqual(roles['Lead']['featureValues'], {'fast_mode': True})
        self.assertEqual(roles['Risk Reviewer']['model'], 'gpt-6.2-astra')
        self.assertEqual(roles['Focused Worker']['model'], 'gpt-6-luna')

        directory = self.backups / report['backup_stamp']
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for name, data in old.items():
            backup = directory / f'{name}.before'
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertEqual(backup.read_bytes(), data)
        self.command('--rollback', report['backup_stamp'])
        for name, data in old.items():
            self.assertEqual(self.paths[name].read_bytes(), data)
            self.assertEqual(stat.S_IMODE(self.paths[name].stat().st_mode), 0o640)

    def test_codex_compaction_uses_lead_or_orchestrator_when_luna_window_is_unknown(self):
        self.discovery(PROVIDERS, codex=[
            {key: value for key, value in row.items() if key != 'contextWindow'} for row in CODEX_MODELS
        ])
        for preset, role, model, limit in (
            ('mixed', 'Lead', 'gpt-6.2-sol', 250_000),
            ('codex', 'Orchestrator', 'gpt-6.2-astra', 163_200),
        ):
            with self.subTest(preset=preset):
                proposed = self.command('--preset', preset)['proposed_values']
                profiles = {row['name']: row['model'] for row in proposed['paseo']['daemon.agentProfiles']}
                self.assertEqual(profiles[role], model)
                self.assertEqual(profiles['Watcher'], 'gpt-6-luna')
                self.assertEqual(proposed['codex']['model_auto_compact_token_limit'], limit)

    def test_explicit_codex_uses_metadata_and_leaves_claude_uninitialized(self):
        self.discovery(PROVIDERS, codex=[{'id': 'gpt-6.2-sol', 'contextWindow': 200_000}])
        report = self.command('--preset', 'codex', '--apply')
        self.assertEqual(report['preset'], 'codex')
        self.assertEqual(report['proposed_values']['codex']['model_auto_compact_token_limit'], 120_000)
        self.assertFalse(self.paths['claude'].parent.exists())
        self.assertEqual(set(row['provider'] for row in self.profiles().values()), {'codex'})
        settings = tomllib.loads(self.paths['codex'].read_text())
        self.assertEqual(settings['model_auto_compact_token_limit'], 120_000)
        self.assertEqual(settings['tool_output_token_limit'], 12_000)
        self.assertEqual(report['proposed_values']['codex']['tool_output_token_limit'], 12_000)

    def test_claude_missing_haiku_falls_back_and_metadata_overrides_known_window(self):
        self.discovery(claude=[
            {**CLAUDE_MODELS[0], 'contextWindowTokens': 200_000},
            CLAUDE_MODELS[1],
        ])
        preview = self.command()
        proposed = preview['proposed_values']
        self.assertEqual(proposed['claude']['autoCompactWindow'], 130_000)
        self.assertEqual(proposed['claude']['env']['CLAUDE_CODE_AUTO_COMPACT_WINDOW'], '130000')
        rows = {row['name']: row for row in proposed['paseo']['daemon.agentProfiles']}
        self.assertEqual(rows['Watcher']['model'], 'claude-sonnet-5')
        self.assertIn('configured preference haiku was unavailable; selected advertised fallback',
                      preview['model_choice_reasons']['Watcher'])
        result = self.command('--preset', 'mixed', status=2)
        self.assertIn('requires', result['error'])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_toml_replaces_only_the_root_value_when_quotes_contain_hashes(self):
        config = b"model_auto_compact_token_limit = 'old#value'  # keep\n[table]\nkeep = 7\n"
        result = machine_setup.update_toml(config, 'model_auto_compact_token_limit', 120_000)
        self.assertEqual(result, config.replace(b"'old#value'", b'120000'))

    def test_fresh_runtime_falls_back_to_installed_cli_without_creating_files(self):
        self.fixture.write_text('{}')
        claude = self.base / 'bin/claude'
        claude.write_text('#!/bin/sh\nexit 0\n')
        claude.chmod(0o700)
        result = self.command()
        self.assertEqual(result['preset'], 'claude')
        self.assertIn('installed local CLIs', result['reason'])
        self.assertNotIn('PRIVATE_', json.dumps(result))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_malformed_input_and_symlinks_fail_before_writes(self):
        malformed = self.write('claude', b'{"a": "PRIVATE_MALFORMED",\n')
        result = self.command('--apply', status=2)
        self.assertIn('invalid Claude settings JSON', result['error'])
        self.assertNotIn('PRIVATE_MALFORMED', json.dumps(result))
        self.assertFalse(self.backups.exists())
        malformed.unlink()
        sentinel = self.base / 'outside'
        sentinel.write_text('leave me alone')
        malformed.symlink_to(sentinel)
        self.assertIn('symlink', self.command('--apply', status=2)['error'])
        self.assertEqual(sentinel.read_text(), 'leave me alone')
        self.assertFalse(self.paths['paseo'].exists())

    def test_invalid_claude_env_values_are_rejected_without_disclosure(self):
        for env in ('PRIVATE_ENV', *({key: ['PRIVATE_VALUE']} for key in CLAUDE_ENV)):
            with self.subTest(env=env):
                original = json.dumps({'env': env}).encode()
                path = self.write('claude', original)
                result = self.command('--apply', status=2)
                self.assertIn('Claude settings env', result['error'])
                self.assertNotIn('PRIVATE_', json.dumps(result))
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(self.paths['paseo'].exists())
                self.assertFalse(self.backups.exists())

    def test_symlink_ancestor_error_suggests_real_paths(self):
        linked_home = self.base / 'linked-home'
        linked_home.symlink_to(self.home, target_is_directory=True)
        with patch.dict(os.environ, {'PASEO_HOME': str(linked_home / 'paseo')}):
            result = self.command('--apply', status=2)
        self.assertIn('symlink', result['error'])
        self.assertIn('real path', result['error'])
        self.assertNotIn(str(linked_home), result['error'])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_rollback_preflights_conflicts_and_rejects_moved_paths_and_stale_stamps(self):
        report = self.command('--apply')
        stamp = report['backup_stamp']
        original = self.paths['paseo'].read_bytes()
        codex = str(self.base / 'elsewhere')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': codex}):
            self.assertIn('paths', self.command('--rollback', stamp, status=2)['error'])
        self.paths['paseo'].write_bytes(original + b' ')
        self.assertIn('conflict', self.command('--rollback', stamp, status=2)['error'])
        self.assertTrue(self.paths['claude'].exists())
        self.paths['paseo'].write_bytes(original)

        self.discovery(claude=CLAUDE_MODELS[:2])
        newer = self.command('--apply')['backup_stamp']
        self.assertIn('newer', self.command('--rollback', stamp, status=2)['error'])
        self.command('--rollback', newer)
        self.command('--rollback', stamp)
        self.assertFalse(self.paths['claude'].exists())
        self.assertIn('invalid backup stamp', self.command('--rollback', '../config', status=2)['error'])

    def invoke_with_fault(self, args, injected):
        out = io.StringIO()
        with patch.object(machine_setup, 'atomic_write', side_effect=injected), contextlib.redirect_stdout(out):
            self.assertEqual(machine_setup.main([*args, '--json']), 2)
        return json.loads(out.getvalue())

    def test_partial_apply_compensates_earlier_writes(self):
        atomic_write = machine_setup.atomic_write

        def fail_claude(path, desired, expected=None):
            if path == self.paths['claude']:
                raise OSError('PRIVATE_FAULT')
            atomic_write(path, desired, expected)

        result = self.invoke_with_fault(['--apply'], fail_claude)
        self.assertIn('restored', result['error'])
        self.assertNotIn('PRIVATE_FAULT', json.dumps(result))
        self.assertEqual(result['changed_files'], [])
        self.assertFalse(self.paths['paseo'].exists())
        self.assertFalse(self.paths['claude'].exists())
        self.assertIn('already', self.command('--rollback', result['backup_stamp'], status=2)['error'])

    def test_partial_apply_leaves_recovery_backup_if_compensation_fails(self):
        atomic_write = machine_setup.atomic_write

        def fail_claude_and_restore(path, desired, expected=None):
            if path == self.paths['claude'] or (path == self.paths['paseo'] and desired.data is None):
                raise OSError('PRIVATE_FAULT')
            atomic_write(path, desired, expected)

        result = self.invoke_with_fault(['--apply'], fail_claude_and_restore)
        self.assertIn('restoration incomplete', result['error'])
        self.assertEqual(result['changed_files'], [str(self.paths['paseo'])])
        self.assertTrue(result['reload_required'])
        self.command('--rollback', result['backup_stamp'])
        self.assertFalse(any(path.exists() for path in self.paths.values()))

    def test_partial_rollback_can_resume(self):
        stamp = self.command('--apply')['backup_stamp']
        atomic_write = machine_setup.atomic_write

        def fail_paseo(path, desired, expected=None):
            if path == self.paths['paseo']:
                raise OSError('PRIVATE_FAULT')
            atomic_write(path, desired, expected)

        result = self.invoke_with_fault(['--rollback', stamp], fail_paseo)
        self.assertEqual(result['changed_files'], [str(self.paths['claude'])])
        self.assertFalse(self.paths['claude'].exists())
        self.assertTrue(self.paths['paseo'].exists())
        retry = self.command('--rollback', stamp)
        self.assertEqual(retry['changed_files'], [str(self.paths['paseo'])])
        self.assertTrue(retry['reload_required'])

    def test_rollback_retry_after_files_restored_reports_no_changes(self):
        stamp = self.command('--apply')['backup_stamp']
        with patch.object(machine_setup, 'save_manifest', side_effect=OSError):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(machine_setup.main(['--rollback', stamp, '--json']), 2)
        first = json.loads(output.getvalue())
        self.assertTrue(first['reload_required'])
        self.assertFalse(any(path.exists() for path in self.paths.values()))
        retry = self.command('--rollback', stamp)
        self.assertEqual(retry['changed_files'], [])
        self.assertTrue(retry['reload_required'])

    def test_rollback_retry_fences_parent_after_visible_unlink(self):
        stamp = self.command('--apply')['backup_stamp']
        path = self.paths['paseo']
        inode = path.parent.stat().st_ino
        fsync = os.fsync
        fenced = []

        def fail_after_unlink(fd):
            if os.fstat(fd).st_ino == inode and not path.exists():
                raise OSError('injected directory fsync failure')
            fsync(fd)

        failed = io.StringIO()
        with patch.object(os, 'fsync', side_effect=fail_after_unlink), contextlib.redirect_stdout(failed):
            self.assertEqual(machine_setup.main(['--rollback', stamp, '--json']), 2)
        self.assertFalse(path.exists())
        self.assertTrue(json.loads(failed.getvalue())['reload_required'])
        manifest = self.backups / stamp / 'manifest.json'
        self.assertEqual(json.loads(manifest.read_text())['state'], 'applied')

        def record(fd):
            fenced.append(os.fstat(fd).st_ino)
            fsync(fd)

        retried = io.StringIO()
        with patch.object(os, 'fsync', side_effect=record), contextlib.redirect_stdout(retried):
            self.assertEqual(machine_setup.main(['--rollback', stamp, '--json']), 0)
        self.assertIn(inode, fenced)
        retry = json.loads(retried.getvalue())
        self.assertEqual(retry['changed_files'], [])
        self.assertTrue(retry['reload_required'])

    def test_apply_after_visible_replace_with_failed_sync_keeps_recovery_journal(self):
        path = self.paths['paseo']
        path.parent.mkdir()
        inode = path.parent.stat().st_ino
        fsync = os.fsync

        def fail_after_replace(fd):
            if os.fstat(fd).st_ino == inode and path.exists():
                raise OSError('injected directory fsync failure')
            fsync(fd)

        failed = io.StringIO()
        with patch.object(os, 'fsync', side_effect=fail_after_replace), contextlib.redirect_stdout(failed):
            self.assertEqual(machine_setup.main(['--apply', '--json']), 2)
        report = json.loads(failed.getvalue())
        self.assertTrue(report['reload_required'])
        self.assertEqual(report['changed_files'], [str(path)])
        manifest = self.backups / report['backup_stamp'] / 'manifest.json'
        self.assertEqual(json.loads(manifest.read_text())['state'], 'pending')
        self.assertTrue(self.command('--rollback', report['backup_stamp'])['reload_required'])

    def test_approval_rejects_provider_drift_and_replay_after_rollback(self):
        plan = self.command()['plan_id']
        self.assertRegex(plan, r'^[0-9a-f]{64}$')
        self.discovery(PROVIDERS)
        rejected = self.command('--apply', '--expect-plan', plan, status=2)
        self.assertIn('new preview', rejected['error'])
        self.assertFalse(self.backups.exists())
        self.discovery()
        applied = self.command('--apply', '--expect-plan', plan)
        stamp = applied['backup_stamp']
        self.command('--rollback', stamp)
        rejected = self.command('--apply', '--expect-plan', plan, status=2)
        self.assertIn('new preview', rejected['error'])
        self.assertNotEqual(self.command()['plan_id'], plan)
        self.assertIn('requires --apply', self.command('--expect-plan', plan, status=2)['error'])

    def test_approval_rejects_drift_in_an_unchanged_selected_file(self):
        self.command('--apply')
        config = json.loads(self.paths['paseo'].read_text())
        config['daemon']['agentProfiles'].pop()
        self.paths['paseo'].write_text(json.dumps(config))
        preview = self.command()
        self.assertEqual(preview['changed_files'], [str(self.paths['paseo'])])
        with self.paths['claude'].open('a') as file:
            file.write(' ')
        stamps = set(self.backups.iterdir())
        rejected = self.command('--apply', '--expect-plan', preview['plan_id'], status=2)
        self.assertIn('new preview', rejected['error'])
        self.assertEqual(set(self.backups.iterdir()), stamps)
        self.assertEqual(json.loads(self.paths['paseo'].read_text()), config)

    def test_approval_rechecks_discovery_after_lock_before_creating_state(self):
        approval = self.command()['plan_id']
        lock = machine_setup.machine_lock

        @contextlib.contextmanager
        def lock_with_drift():
            with lock():
                self.discovery(PROVIDERS)
                yield

        output = io.StringIO()
        with patch.object(machine_setup, 'machine_lock', lock_with_drift), contextlib.redirect_stdout(output):
            self.assertEqual(machine_setup.main(['--apply', '--expect-plan', approval, '--json']), 2)
        self.assertIn('new preview', json.loads(output.getvalue())['error'])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_existing_mode_changes_only_with_supported_mode_metadata(self):
        original = json.dumps({'daemon': {'agentProfiles': [
            {'name': 'Orchestrator', 'provider': 'claude', 'model': CLAUDE_MODELS[0]['id'],
             'modeId': 'plan'},
        ]}}).encode()
        path = self.write('paseo', original)
        provider = {'provider': 'claude', 'status': 'available', 'defaultMode': 'auto'}
        for mode_metadata in ({}, {'modes': 'Plan Mode'}, {'modes': []}):
            with self.subTest(mode_metadata=mode_metadata):
                self.discovery([{**provider, **mode_metadata}])
                preview = self.command()
                proposed = preview['proposed_values']['paseo']['daemon.agentProfiles'][0]
                self.assertNotIn('modeId', proposed)
                self.assertEqual(path.read_bytes(), original)
        self.discovery([provider])
        preview = self.command()
        self.command('--apply', '--expect-plan', preview['plan_id'])
        self.assertEqual(self.profiles()['Orchestrator']['modeId'], 'plan')
        without_modes = self.command()['plan_id']
        self.discovery()
        preview = self.command()
        proposed = preview['proposed_values']['paseo']['daemon.agentProfiles'][0]
        self.assertEqual(proposed['modeId'], 'auto')
        self.assertNotEqual(preview['plan_id'], without_modes)
        self.assertIn('"modeId": "auto"', self.command(as_json=False))
        self.command('--apply', '--expect-plan', preview['plan_id'])
        self.assertEqual(self.profiles()['Orchestrator']['modeId'], 'auto')

    def test_explicit_provider_override_reasons_and_unknown_profile_preservation(self):
        self.discovery(providers=PROVIDERS)
        machine = Path(self.env['XDG_CONFIG_HOME']) / 'agent-kit' / 'machine.toml'
        machine.parent.mkdir(parents=True)
        machine.write_text('[routing.profiles.Lead]\nclaude = "opus"\ncodex = "gpt-6.2-astra"\nmixed = "claude"\nthinking = "high"\n')
        self.write('paseo', json.dumps({'daemon': {'agentProfiles': [
            {'name': 'Personal Profile', 'provider': 'custom', 'model': 'keep-me'},
        ]}}).encode())
        preview = self.command('--providers', 'codex')
        profiles = {row['name']: row for row in preview['proposed_values']['paseo']['daemon.agentProfiles']}
        self.assertEqual(preview['preset'], 'codex')
        self.assertEqual(profiles['Lead']['model'], 'gpt-6.2-astra')
        self.assertIn('selected advertised model', preview['model_choice_reasons']['Lead'])
        self.assertEqual(preview['unknown_profiles'], ['Personal Profile'])
        mixed = self.command('--preset', 'mixed')
        mixed_profiles = {row['name']: row for row in mixed['proposed_values']['paseo']['daemon.agentProfiles']}
        self.assertEqual(mixed_profiles['Orchestrator']['provider'], 'claude')
        self.assertEqual(mixed_profiles['Lead']['provider'], 'claude')
        self.command('--providers', 'codex', '--apply')
        self.assertEqual(self.profiles()['Personal Profile']['model'], 'keep-me')

    def test_explicit_provider_list_rejects_unknown_and_duplicate_values(self):
        for value in ('unknown', 'claude,claude', ''):
            result = self.command('--providers', value, status=2)
            self.assertFalse(result['ok'])

    def test_provider_and_model_selection_require_advertised_availability(self):
        self.discovery(providers=[PROVIDERS[0]])
        unavailable = self.command('--providers', 'codex', status=2)
        self.assertIn('requires available providers', unavailable['error'])
        self.discovery(PROVIDERS, codex=[{'id': 'gpt-6.2-sol', 'enabled': False}])
        no_models = self.command('--preset', 'codex', status=2)
        self.assertIn('no selectable codex models', no_models['error'])

    def test_positive_catalog_without_a_configured_match_fails_actionably(self):
        self.discovery(PROVIDERS, claude=[{'id': 'unrelated-model'}])
        claude = self.command('--preset', 'claude', status=2)
        self.assertIn('no available Claude model matches', claude['error'])
        self.discovery(PROVIDERS, codex=[{'id': 'unrelated-model'}])
        codex = self.command('--preset', 'codex', status=2)
        self.assertIn('no available Codex model matches', codex['error'])

    def test_legacy_alias_fallback_is_reported_as_uncertain(self):
        self.fixture.write_text(json.dumps({'providers': PROVIDERS}))
        preview = self.command('--preset', 'claude')
        self.assertIn('legacy fallback', preview['model_choice_reasons']['Orchestrator'])
        self.assertIn('catalog discovery was unavailable', preview['model_choice_reasons']['Orchestrator'])
        self.assertIn('subscription', preview['discovery_limits'])

    def test_explicit_providers_require_a_discovered_model_catalog(self):
        self.fixture.write_text(json.dumps({'providers': PROVIDERS}))
        result = self.command('--providers', 'claude', status=2)
        self.assertIn('model catalog is unavailable for explicitly selected provider claude', result['error'])
        self.assertNotIn('PRIVATE_CLI_DIAGNOSTIC', json.dumps(result))

    def test_thinking_retained_only_for_unchanged_model_with_unknown_options(self):
        self.discovery(claude=[{'id': row['id']} for row in CLAUDE_MODELS])
        self.write('paseo', json.dumps({'daemon': {'agentProfiles': [
            {'name': 'Orchestrator', 'provider': 'claude', 'model': CLAUDE_MODELS[0]['id'],
             'thinkingOptionId': 'xhigh'},
            {'name': 'Watcher', 'provider': 'codex', 'model': 'old', 'thinkingOptionId': 'xhigh'},
        ]}}).encode())
        self.command('--apply')
        roles = self.profiles()
        self.assertEqual(roles['Orchestrator']['thinkingOptionId'], 'xhigh')
        self.assertNotIn('thinkingOptionId', roles['Watcher'])
        self.discovery(claude=[{**CLAUDE_MODELS[0], 'thinkingOptionIds': []}, *CLAUDE_MODELS[1:]])
        self.command('--apply')
        self.assertNotIn('thinkingOptionId', self.profiles()['Orchestrator'])

    def test_discovery_times_out_and_discards_oversize_output(self):
        env = os.environ.copy()
        with patch.object(machine_setup, 'DISCOVERY_MAX_BYTES', 32):
            result = machine_setup.bounded_stdout(
                [sys.executable, '-c', 'print("x" * 1000000)'], env)
        self.assertIsNone(result)
        with patch.object(machine_setup, 'DISCOVERY_TIMEOUT', 0.1):
            result = machine_setup.bounded_stdout(
                [sys.executable, '-c', 'import time; time.sleep(20)'], env)
        self.assertIsNone(result)

    def test_publish_refuses_an_edit_after_scratch_fsync(self):
        path = self.write('claude', b'{}')
        expected = machine_setup.snapshot(path)
        fsync = os.fsync

        def edit_after_sync(fd):
            fsync(fd)
            if stat.S_ISREG(os.fstat(fd).st_mode):
                path.write_bytes(b'{"new": true}')

        with patch.object(os, 'fsync', side_effect=edit_after_sync):
            with self.assertRaisesRegex(machine_setup.SetupError, 'changed before publication'):
                machine_setup.atomic_write(path, machine_setup.Snapshot(b'{"setup": true}', 0o600), expected)
        self.assertEqual(path.read_bytes(), b'{"new": true}')
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_publish_refuses_parent_substitution(self):
        path = self.write('claude', b'{}')
        expected = machine_setup.snapshot(path)
        moved = self.home / 'moved'
        outside = self.base / 'other'
        outside.mkdir()
        (outside / path.name).write_bytes(b'outside')
        fsync = os.fsync

        def substitute(fd):
            fsync(fd)
            if stat.S_ISREG(os.fstat(fd).st_mode):
                path.parent.rename(moved)
                path.parent.symlink_to(outside, target_is_directory=True)

        with patch.object(os, 'fsync', side_effect=substitute):
            with self.assertRaisesRegex(machine_setup.SetupError, 'symlink'):
                machine_setup.atomic_write(path, machine_setup.Snapshot(b'{"setup": true}', 0o600), expected)
        self.assertEqual((outside / path.name).read_bytes(), b'outside')
        self.assertEqual((moved / path.name).read_bytes(), b'{}')
        self.assertEqual(list(moved.iterdir()), [moved / path.name])

    def test_new_backup_ancestors_fsynced_before_target_mutation(self):
        directories = []
        fsync = os.fsync
        atomic = machine_setup.atomic_write

        def record(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                directories.append(os.fstat(fd).st_ino)
            fsync(fd)

        def check_before_target(path, desired, expected=None):
            if path in self.paths.values():
                ancestors = [self.home, self.home / 'state', self.backups.parent, self.backups]
                expected_inodes = [item.stat().st_ino for item in ancestors]
                start = directories.index(expected_inodes[0])
                self.assertEqual(directories[start:start + len(expected_inodes)], expected_inodes)
            atomic(path, desired, expected)

        with patch.object(os, 'fsync', side_effect=record), patch.object(
            machine_setup, 'atomic_write', side_effect=check_before_target,
        ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(machine_setup.main(['--apply', '--json']), 0)

    def test_retry_fences_backup_ancestry_after_mkdir_fsync_failure(self):
        inode = self.home.stat().st_ino
        fsync = os.fsync
        synced = []
        atomic = machine_setup.atomic_write
        state = self.home / 'state'

        def fail_after_mkdir(fd):
            if os.fstat(fd).st_ino == inode and state.exists():
                raise OSError('injected ancestry fsync failure')
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_after_mkdir), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(machine_setup.main(['--apply', '--json']), 2)
        self.assertTrue(state.is_dir())
        self.assertFalse(any(path.exists() for path in self.paths.values()))

        def record(fd):
            synced.append(os.fstat(fd).st_ino)
            fsync(fd)

        def check_before_target(path, desired, expected=None):
            if path in self.paths.values():
                self.assertIn(inode, synced)
            atomic(path, desired, expected)

        with patch.object(os, 'fsync', side_effect=record), patch.object(
            machine_setup, 'atomic_write', side_effect=check_before_target,
        ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(machine_setup.main(['--apply', '--json']), 0)

    def test_interrupted_journal_publication_blocks_only_published_transactions(self):
        save = machine_setup.save_manifest

        def fail_after_publish(directory, manifest):
            save(directory, manifest)
            raise OSError('PRIVATE_FAULT')

        with patch.object(machine_setup, 'save_manifest', side_effect=OSError):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(machine_setup.main(['--apply', '--json']), 2)
        abandoned = json.loads(out.getvalue())['backup_stamp']
        self.assertTrue(abandoned)
        self.assertIn('abandoned', self.command('--rollback', abandoned, status=2)['error'])

        with patch.object(machine_setup, 'save_manifest', side_effect=fail_after_publish):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(machine_setup.main(['--apply', '--json']), 2)
        published = json.loads(out.getvalue())['backup_stamp']
        blocked = self.command('--apply', status=2)
        self.assertEqual(blocked['backup_stamp'], published)
        self.assertIn(published, blocked['error'])
        self.assertFalse(any(path.exists() for path in self.paths.values()))
        self.command('--rollback', published)
        self.command('--apply')

    def test_special_modes_rejected_during_preflight(self):
        path = self.write('claude', b'{}')
        path.chmod(0o4600)
        self.assertIn('special permission', self.command('--apply', status=2)['error'])
        self.assertFalse(self.backups.exists())

    def test_backup_stamp_increases_when_wall_clock_repeats_or_moves_back(self):
        from datetime import datetime, timezone

        dates = iter([datetime(2026, 12, 2, tzinfo=timezone.utc)] * 2
                     + [datetime(2025, 1, 1, tzinfo=timezone.utc)])

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz):
                return next(dates)

        with patch.object(machine_setup, 'datetime', FixedClock), machine_setup.transaction_lock(self.backups):
            stamps = [machine_setup.reserve_backup(self.backups, {}).name for _ in range(3)]
        self.assertEqual(stamps, ['20261202T000000.000000Z', '20261202T000000.000001Z',
                                  '20261202T000000.000002Z'])

    def test_setup_lock_serializes_processes_with_different_state_roots(self):
        other_root = self.base / 'other-state'
        script = (
            'from pathlib import Path\n'
            'import sys\n'
            'from tools.machine_setup import machine_lock, transaction_lock\n'
            'sys.stdin.readline()\n'
            'print("ready", flush=True)\n'
            'with machine_lock(), transaction_lock(Path(sys.argv[1])):\n'
            '    print("locked", flush=True)\n'
        )
        with subprocess.Popen([sys.executable, '-c', script, str(other_root)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT) as process:
            with machine_setup.machine_lock(), machine_setup.transaction_lock(self.backups):
                process.stdin.write('\n')
                process.stdin.flush()
                self.assertEqual(process.stdout.readline().strip(), 'ready')
                with self.assertRaises(subprocess.TimeoutExpired):
                    process.communicate(timeout=0.2)
                self.assertFalse(other_root.exists())
            output, error = process.communicate(timeout=5)
        self.assertEqual((process.returncode, output.strip(), error), (0, 'locked', ''))


if __name__ == '__main__':
    unittest.main()
