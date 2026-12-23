import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ('heavy', 'friction', 'checkpoint', 'pr-watch', 'run-quiet')


class StableCommandTests(IsolatedTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='agent-kit-command-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.bin = self.base / 'path with spaces'
        self.link = self.bin / 'agent-kit'
        self.config = self.base / 'config'
        self.env = {
            **os.environ,
            'AGENT_KIT_PYTHON': sys.executable,
            'AGENT_KIT_CONFIG_HOME': str(self.config),
            'AGENT_KIT_DATA_HOME': str(self.base / 'data'),
            'XDG_STATE_HOME': str(self.base / 'state'),
            'PASEO_HOME': str(self.base / 'paseo'),
            'GIT_CEILING_DIRECTORIES': str(self.base.parent),
        }

    def run_command(self, command, *args, cwd=None, env=None):
        return subprocess.run([str(command), *map(str, args)], cwd=cwd or self.base,
                              env=self.env if env is None else env, text=True,
                              capture_output=True, timeout=15)

    def cli(self, *args, **kwargs):
        return self.run_command(ROOT / 'agent-kit', *args, **kwargs)

    def stable(self, *args, cwd=None):
        env = {**self.env, 'PATH': f'{self.bin}{os.pathsep}{self.env["PATH"]}'}
        return self.run_command('agent-kit', *args, cwd=cwd, env=env)

    def git(self, *args, cwd=None):
        result = self.run_command('git', *args, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def install_fixture_link(self):
        self.bin.mkdir()
        self.link.symlink_to(ROOT / 'agent-kit')

    def register(self, repo, mode, pin):
        common = Path(self.git('rev-parse', '--path-format=absolute', '--git-common-dir', cwd=repo)).resolve()
        self.config.mkdir(exist_ok=True)
        (self.config / 'repos.toml').write_text(
            f'[repos.{json.dumps(str(common))}]\nmode = "{mode}"\n'
            f'version = "v0.9.2"\nkit = {json.dumps(str(pin))}\n'
        )

    def repo(self):
        repo = self.base / 'repo'
        self.git('init', '-b', 'main', repo)
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                 'commit', '--allow-empty', '-m', 'Initial', cwd=repo)
        return repo

    def release(self, location, label):
        location.mkdir(parents=True)
        launcher = location / 'agent-kit'
        launcher.write_text(f'#!/bin/sh\nprintf "%s\\n" "{label}" "$@"\n')
        launcher.chmod(0o755)
        (location / 'tools').mkdir()
        for name in TOOLS:
            tool = location / 'tools' / name
            tool.write_text(
                '#!/usr/bin/env python3\nimport json, os, sys\n'
                f'print(json.dumps([{label!r}, {name!r}, os.getcwd(), sys.argv[1:]]))\n'
                'sys.exit(7)\n'
            )
            tool.chmod(0o755)

    def test_link_preview_is_read_only_and_apply_is_idempotent(self):
        preview = self.cli('link', '--bin-dir', self.bin)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(str(self.link), preview.stdout)
        self.assertFalse(self.bin.exists())
        for _ in range(2):
            apply = self.cli('link', '--bin-dir', self.bin, '--apply')
            self.assertEqual(apply.returncode, 0, apply.stderr)
            self.assertTrue(self.link.is_symlink())
            self.assertEqual(self.link.resolve(), ROOT / 'agent-kit')

    def test_link_refuses_release_snapshot_as_source(self):
        release = self.base / 'snapshot'
        shutil.copytree(ROOT, release, ignore=shutil.ignore_patterns('.git', '__pycache__'))
        (release / 'MANIFEST.json').write_text('{}')
        result = self.run_command(release / 'agent-kit', 'link', '--bin-dir', self.bin, '--apply')
        self.assertEqual(result.returncode, 2)
        self.assertIn('checkout', result.stderr)
        self.assertFalse(self.bin.exists())

    def test_link_apply_preserves_existing_file_or_unrelated_link(self):
        self.bin.mkdir()
        other = self.base / 'other-agent-kit'
        other.write_text('leave me alone\n')
        for symlink in (False, True):
            with self.subTest(symlink=symlink):
                if symlink:
                    self.link.symlink_to(other)
                else:
                    self.link.write_text(other.read_text())
                try:
                    apply = self.cli('link', '--bin-dir', self.bin, '--apply')
                    self.assertEqual(apply.returncode, 2)
                    self.assertIn(str(self.link), apply.stderr)
                    self.assertEqual(self.link.is_symlink(), symlink)
                    self.assertEqual(self.link.read_text(), 'leave me alone\n')
                finally:
                    self.link.unlink()

    def test_preview_refuses_file_in_destination_directory(self):
        occupied = self.base / 'occupied'
        occupied.write_text('leave me alone\n')
        for directory in (occupied, occupied / 'nested'):
            with self.subTest(directory=directory):
                result = self.cli('link', '--bin-dir', directory)
                self.assertEqual(result.returncode, 2)
                self.assertIn('not a directory', result.stderr)

    def test_check_reports_effective_path_separately_from_link_placement(self):
        self.install_fixture_link()
        missing_path = {**self.env, 'PATH': '/usr/bin:/bin'}
        visible_path = {**self.env, 'PATH': f'{self.bin}:/usr/bin:/bin'}
        missing = self.cli('link', '--bin-dir', self.bin, '--check', env=missing_path)
        self.assertEqual(missing.returncode, 2)
        self.assertIn('PATH', missing.stderr)
        found = self.cli('link', '--bin-dir', self.bin, '--check', env=visible_path)
        self.assertEqual(found.returncode, 0, found.stderr)
        shadow = self.base / 'shadow'
        shadow.mkdir()
        (shadow / 'agent-kit').symlink_to(ROOT / 'agent-kit')
        shadowed = self.cli('link', '--bin-dir', self.bin, '--check',
                            env={**visible_path, 'PATH': f'{shadow}:{visible_path["PATH"]}'})
        self.assertEqual(shadowed.returncode, 2)
        self.assertIn(str(shadow / 'agent-kit'), shadowed.stderr)

    def test_stable_command_runs_current_outside_registered_repos(self):
        self.install_fixture_link()
        for cwd in (self.base, self.repo()):
            with self.subTest(cwd=cwd):
                result = self.stable('checkpoint', 'schema', cwd=cwd)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('safety_prelude', json.loads(result.stdout))

    def test_registered_private_worktree_runs_old_pin_and_preserves_args_and_exit(self):
        self.install_fixture_link()
        repo = self.repo()
        worktree = self.base / 'worktree'
        self.git('worktree', 'add', '-b', 'feature', worktree, cwd=repo)
        cwd = worktree / 'nested'
        cwd.mkdir()
        pin = self.base / 'data' / 'v0.9.2-1234'
        self.release(pin, 'private')
        self.register(repo, 'private', pin)
        for name in TOOLS:
            with self.subTest(name=name):
                args = ['flag with spaces', '--', ':: literal ::']
                result = self.stable(name, *args, cwd=cwd)
                self.assertEqual(result.returncode, 7, result.stderr)
                self.assertEqual(json.loads(result.stdout), ['private', name, str(cwd), args])
        board = self.stable('board', 'show', 'item', cwd=cwd)
        self.assertEqual(board.returncode, 0, board.stderr)
        self.assertEqual(board.stdout.splitlines(), ['private', 'board', 'show', 'item'])
        direct = self.cli('checkpoint', 'schema', cwd=cwd)
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn('safety_prelude', json.loads(direct.stdout))
        sync_help = self.stable('sync', '--help', cwd=cwd)
        self.assertEqual(sync_help.returncode, 0, sync_help.stderr)
        self.assertIn('--source', sync_help.stdout)

    def test_registered_shared_dispatches_each_worktree_vendor(self):
        self.install_fixture_link()
        repo = self.repo()
        worktree = self.base / 'worktree'
        self.git('worktree', 'add', '-b', 'feature', worktree, cwd=repo)
        pin = self.base / 'data' / 'v0.9.2-1234'
        self.release(pin, 'cached')
        self.register(repo, 'shared', pin)
        for cwd, label in ((repo, 'primary vendor'), (worktree, 'worktree vendor')):
            with self.subTest(cwd=cwd):
                self.release(cwd / '.agent-kit', label)
                result = self.stable('checkpoint', 'schema', cwd=cwd)
                self.assertEqual(result.returncode, 7, result.stderr)
                self.assertEqual(json.loads(result.stdout), [label, 'checkpoint', str(cwd), ['schema']])

    def test_missing_registered_release_fails_with_sync_recovery(self):
        self.install_fixture_link()
        repo = self.repo()
        self.register(repo, 'private', self.base / 'missing')
        result = self.stable('checkpoint', 'schema', cwd=repo)
        self.assertEqual(result.returncode, 2)
        self.assertIn('v0.9.2', result.stderr)
        self.assertIn('agent-kit sync', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_unknown_commands_suggest_close_matches(self):
        for args, name in ((('checkpont',), 'checkpoint'), (('board', 'anwser'), 'answer')):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(f"Did you mean '{name}'?", result.stderr)

    def test_stable_diagnostics_apply_to_legacy_pins(self):
        self.install_fixture_link()
        repo = self.repo()
        pin = self.base / 'data' / 'v0.9.2-1234'
        self.release(pin, 'private')
        self.register(repo, 'private', pin)
        for args, hint in (
            (('checkpont',), "Did you mean 'checkpoint'?"),
            (('board', 'anwser'), "Did you mean 'answer'?"),
            (('board', 'answer', 'item', 'q-1', 'misplaced answer'), 'q-1 --text "Approved"'),
        ):
            with self.subTest(args=args):
                result = self.stable(*args, cwd=repo)
                self.assertEqual(result.returncode, 2)
                self.assertIn(hint, result.stderr)
                self.assertNotIn('misplaced answer', result.stderr)
        valid = self.stable('board', 'answer', 'item', 'q-1', '--text', 'Approved', cwd=repo)
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(valid.stdout.splitlines(), ['private', 'board', 'answer', 'item', 'q-1', '--text', 'Approved'])

    def test_answer_positional_text_gets_flag_example_without_echo(self):
        answer = 'misplaced private answer'
        for args in (('item', 'q-1', answer), ('q-1', answer), ('item', 'q-1')):
            with self.subTest(args=args):
                result = self.cli('board', 'answer', *args)
                self.assertEqual(result.returncode, 2)
                self.assertIn('agent-kit board answer', result.stderr)
                self.assertIn('q-1 --text "Approved"', result.stderr)
                self.assertNotIn(answer, result.stderr)
