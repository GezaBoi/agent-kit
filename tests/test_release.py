"""Release acceptance scenarios through real CLI commands and isolated Git repositories."""
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
import unittest
from unittest.mock import patch

from durable_fixtures import durable_fixture

ROOT = Path(__file__).resolve().parents[1]
OLD = 'v0.9.2'
TAG = 'v0.9.3'
SECRET = 'fixture-credential-never-echo'


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        # This fixture enrolls repositories as ordinary durable checkouts.
        temp = durable_fixture('agent-kit-release-test-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.source = self.base/'source'
        self.origin = self.base/'origin.git'
        self.calls = self.base/'calls'
        self.fake = self.base/'bin'
        self.fake.mkdir()
        self.config = self.base/'config'
        self.data = self.base/'data'
        self.env = {**os.environ, 'PATH': str(self.fake) + os.pathsep + os.environ['PATH'],
                    'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.test',
                    'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.test',
                    'AGENT_KIT_PYTHON': sys.executable,
                    'AGENT_KIT_CONFIG_HOME': str(self.config), 'AGENT_KIT_DATA_HOME': str(self.data),
                    'XDG_STATE_HOME': str(self.base/'state'), 'PASEO_HOME': str(self.base/'paseo'),
                    'AGENT_KIT_BOARD_REMINDER_AUTOSTART': '0',
                    'HEAVY_STATE_DIR': str(self.base/'heavy'), 'FIXTURE_CALLS': str(self.calls),
                    'FIXTURE_FAIL_TEST': str(self.base/'fail-test'),
                    'FIXTURE_CONFIG': str(self.config)}
        self.env.pop('HEAVY_SCHEDULER', None)
        self.env.pop('HEAVY_JOB_CLASS', None)
        self.env.pop('AGENT_KIT_RELEASE_GATE_TIMEOUT_MINUTES', None)
        self.script(self.fake/'paseo', '[ "$*" = "plugin reload work-board" ] || exit 99\n'
                    'echo "paseo $*" >> "$FIXTURE_CALLS"\n')
        self.script(self.fake/'gh', 'echo gh >> "$FIXTURE_CALLS"\nexit 99\n')
        skip = shutil.ignore_patterns('.git', '__pycache__', 'tests', 'node_modules', '.DS_Store')

        def ignore_fixture_files(directory, names):
            ignored = skip(directory, names)
            # The fixture defines its own scheduler policy in machine.toml.
            if Path(directory) == ROOT:
                ignored.add('agent-kit.toml')
            return ignored

        shutil.copytree(ROOT, self.source, ignore=ignore_fixture_files)
        tests = self.source/'tests'
        tests.mkdir()
        (tests/'test_gate.py').write_text(
            'import os, unittest\nfrom pathlib import Path\n'
            'class Gate(unittest.TestCase):\n'
            '    def test_release(self):\n'
            '        guard = Path(os.environ["AGENT_KIT_TEST_REGISTRY_GUARD"])\n'
            '        config = Path(os.environ["FIXTURE_CONFIG"])\n'
            '        self.assertNotEqual(Path(os.environ["AGENT_KIT_CONFIG_HOME"]), config)\n'
            '        self.assertIn(str((config / "repos.toml").resolve()), guard.read_text().splitlines())\n'
            '        with open(os.environ["FIXTURE_CALLS"], "a") as calls:\n'
            '            calls.write("gate\\n")\n'
            '        self.assertEqual(Path("VERSION").read_text(), "0.9.3\\n")\n'
            f'        self.assertFalse(Path(os.environ["FIXTURE_FAIL_TEST"]).exists(), "{SECRET}")\n')
        (self.source/'VERSION').write_text('0.9.2\n')
        self.changelog = b'# Unreleased\r\n\r\n- Candidate.  \r\n\r\n# 0.9.2\n\n# Unreleased\n'
        (self.source/'CHANGELOG.md').write_bytes(self.changelog)
        self.git('init', '--bare', '--initial-branch=main', self.origin)
        self.git('init', '--initial-branch=main')
        self.commit('fixture baseline')
        self.initial = self.git('rev-parse', 'HEAD').stdout.strip()
        self.git('tag', '-a', OLD, '-m', OLD)
        self.git('remote', 'add', 'origin', self.origin)
        self.git('push', 'origin', 'main', OLD)

    @staticmethod
    def script(path, body):
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(0o700)

    def call(self, *args, cwd=None, code=0):
        result = subprocess.run([str(a) for a in args], cwd=cwd or self.source,
                                env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        return result

    def git(self, *args, cwd=None, code=0):
        return self.call('git', *args, cwd=cwd, code=code)

    def cli(self, *args, cwd=None, code=0):
        return self.call(self.source/'agent-kit', *args, cwd=cwd, code=code)

    def release(self, *args, cwd=None, code=0):
        return self.cli('release', TAG, *args, cwd=cwd, code=code)

    def commit(self, message, cwd=None):
        self.git('add', '-A', cwd=cwd)
        self.git('commit', '-m', message, cwd=cwd)

    def branch(self, name, filename='branch.txt'):
        self.git('checkout', '-b', name)
        with (self.source/filename).open('a') as file:
            file.write(name + '\n')
        self.commit(name)
        return self.git('rev-parse', 'HEAD').stdout.strip()

    def register(self, mode, name, version=OLD):
        repo = self.base/name
        self.git('init', '--initial-branch=main', repo)
        (repo/'README.md').write_text('rollout target\n')
        self.commit('target baseline', cwd=repo)
        self.cli('sync', '--source', self.source, '--version', version, '--mode', mode, repo)
        return repo

    def test_server_is_excluded_from_release_snapshot_and_shared_sync(self):
        archive = subprocess.check_output(['git', 'archive', '--format=tar', OLD], cwd=self.source)
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            names = source.getnames()
        self.assertIn('schemas/work-board.schema.json', names)
        self.assertFalse(any(name == 'server' or name.startswith('server/') for name in names))
        target = self.register('shared', 'synthetic-server-exclusion')
        vendor = target / '.agent-kit'
        manifest = json.loads((vendor / 'MANIFEST.json').read_text())
        self.assertNotIn('server', {path.split('/', 1)[0] for path in manifest['files']})
        self.assertFalse((vendor / 'server').exists())

    def reminder_holder(self):
        lock = self.base/'state/agent-kit/board/reminder-worker.lock'
        if not lock.exists():
            return None
        result = subprocess.run(['lsof', '-nP', '-t', '--', str(lock)], capture_output=True,
                                text=True, timeout=5)
        pids = result.stdout.splitlines()
        return int(pids[0]) if len(pids) == 1 else None

    def wait_for_reminder(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(.05)
        self.fail('reminder worker did not reach the expected fixture state')

    def reminder_fixture(self, repo):
        self.addCleanup(self.cli, 'board', 'reminders', '--stop-for', self.env['PASEO_HOME'], cwd=repo)
        self.script(self.fake/'paseo', r'''
if [ "$1" = inspect ]; then
    printf '%s' '{"id":"alpha","provider":"codex"}'
elif [ "$1" = send ]; then
    if [ -n "${FIXTURE_DELIVERY_READY:-}" ] && [ ! -f "$FIXTURE_DELIVERY_READY" ]; then
        touch "$FIXTURE_DELIVERY_READY"
        until [ -f "$FIXTURE_DELIVERY_RELEASE" ]; do sleep .05; done
    fi
    printf '%s\n' "$3" >> "$FIXTURE_CALLS"
else
    exit 99
fi
''')
        self.env['PASEO_AGENT_ID'] = 'alpha'
        agents = Path(self.env['PASEO_HOME'])/'agents'/'codex'
        agents.mkdir(parents=True)
        (agents/'alpha.json').write_text(json.dumps({'id': 'alpha', 'status': 'idle',
                                                     'labels': {'role': 'Orchestrator'}}))
        self.cli('board', 'add', 'Fixture reminders', '--deliverable', 'work', cwd=repo)
        # The legacy CLI can create this blocker and the successor can check in on it.
        self.cli('board', 'block', 'work', '--text', 'Check the room', cwd=repo)
        directory = self.base/'state/agent-kit/board'
        return next(directory.glob('*.json'))

    @staticmethod
    def make_reminder_due(path, *, legacy_question=False):
        data = json.loads(path.read_text())
        item = data['items']['work']
        wait = item['questions'][0]['outside_wait'] if legacy_question else item['blockers'][0]
        wait['next_check_in_at'] = '2020-01-01T00:00:00Z'
        path.write_text(json.dumps(data))

    def test_reminder_worker_migrates_v0915_during_guarded_sync(self):
        legacy = 'v0.9.15'
        if subprocess.run(['git', 'rev-parse', '--verify', f'refs/tags/{legacy}^{{commit}}'],
                          cwd=ROOT, capture_output=True).returncode:
            self.skipTest(f'{legacy} tag is unavailable')
        self.git('fetch', '--no-tags', ROOT, f'refs/tags/{legacy}:refs/tags/{legacy}')
        self.git('tag', TAG, self.initial)
        repo = self.register('private', 'alpha', version=legacy)
        common, entry = next(iter(self.registry().items()))
        path = self.reminder_fixture(repo)
        self.cli('board', 'ask', 'work', 'Check the room?', '--waiting-on', 'Alpha desk',
                 '--check-in', '3d', cwd=repo)
        self.make_reminder_due(path, legacy_question=True)
        delivery_ready = self.base/'delivery-ready'
        delivery_release = self.base/'delivery-release'
        self.env.update(FIXTURE_DELIVERY_READY=str(delivery_ready), FIXTURE_DELIVERY_RELEASE=str(delivery_release))
        old = subprocess.Popen([sys.executable, '-m', 'tools.board_reminders'], cwd=entry['kit'],
                               env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def reap(process):
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=5)

        self.addCleanup(reap, old)
        self.wait_for_reminder(delivery_ready.exists)
        self.assertEqual(self.reminder_holder(), old.pid)
        self.make_reminder_due(path)
        self.env['AGENT_KIT_BOARD_REMINDER_AUTOSTART'] = '1'
        sync = subprocess.Popen([self.source/'agent-kit', 'sync', repo, '--version', TAG,
                                 '--release-guard', common, 'private', legacy, self.initial],
                                cwd=self.source, env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(reap, sync)

        def refreshing():
            if sync.poll() is not None:
                stdout, stderr = sync.communicate()
                self.fail(f'guarded sync exited early ({sync.returncode}): {stdout}{stderr}')
            return (path.parent/'reminder-target').exists()

        self.wait_for_reminder(refreshing)
        self.assertIsNone(old.poll())
        self.assertIsNone(sync.poll())
        delivery_release.touch()
        stdout, stderr = sync.communicate(timeout=20)
        self.assertEqual(sync.returncode, 0, stdout + stderr)
        self.assertEqual(old.wait(timeout=5), -signal.SIGTERM)
        successor = self.wait_for_reminder(self.reminder_holder)
        self.assertNotEqual(successor, old.pid)
        self.wait_for_reminder(lambda: self.calls.exists() and len(self.calls.read_text().splitlines()) == 2)
        legacy_send, successor_send = self.calls.read_text().splitlines()
        self.assertIn('check in with Alpha desk', legacy_send)
        self.assertIn('work is due for a check-in on a blocker review', successor_send)
        self.assertEqual(json.loads((path.parent/'reminder-target').read_text())['install'],
                         self.registry()[common]['kit'])

    def test_sync_and_shared_only_release_transfer_and_stop_reminder_worker(self):
        repo = self.register('shared', 'alpha')
        self.commit('adopt generated files', cwd=repo)
        linked = self.base/'alpha-linked'
        self.git('worktree', 'add', '--detach', linked, cwd=repo)
        path = self.reminder_fixture(repo)
        state = path.parent
        self.env['AGENT_KIT_BOARD_REMINDER_AUTOSTART'] = '1'
        self.cli('board', 'reminders', '--wake', cwd=repo)
        first = self.wait_for_reminder(self.reminder_holder)
        self.cli('sync', repo)
        synced = self.wait_for_reminder(self.reminder_holder)
        self.assertNotEqual(first, synced)
        before = (self.config/'repos.toml').read_bytes()
        before_trees = {root: self.tree_bytes(root, timestamps=True) for root in (repo, linked)}
        self.assertIn('Refresh Board reminders', self.release('--apply', '--yes').stdout)
        released = self.wait_for_reminder(self.reminder_holder)
        self.assertNotIn(released, (first, synced))
        self.assertEqual((self.config/'repos.toml').read_bytes(), before)
        for root, snapshot in before_trees.items():
            self.assertEqual(self.tree_bytes(root, timestamps=True), snapshot)
        chosen = json.loads((state/'reminder-target').read_text())['install']
        self.assertTrue(Path(chosen).name.startswith(TAG+'-'))
        wrong = self.base/'other-paseo'
        self.cli('board', 'reminders', '--stop-for', wrong, cwd=repo, code=2)
        expected_home = self.env['PASEO_HOME']
        self.env['PASEO_HOME'] = str(wrong)
        try:
            denied = self.cli('board', 'reminders', '--stop-for', wrong, cwd=repo, code=2)
            self.assertIn('different Paseo home', denied.stderr)
        finally:
            self.env['PASEO_HOME'] = expected_home
        self.assertEqual(self.reminder_holder(), released)
        self.cli('sync', '--version', OLD, repo)
        downgraded = self.wait_for_reminder(self.reminder_holder)
        self.assertNotEqual(downgraded, released)
        self.assertEqual(json.loads((state/'reminder-target').read_text())['install'],
                         next(iter(self.registry().values()))['kit'])
        versions = json.loads(self.cli('versions', '--json').stdout)
        self.assertEqual(versions['machine_version'], TAG[1:])
        self.assertEqual(versions['reminder_worker'], {'status': 'running', 'version': OLD[1:]})
        self.cli('board', 'reminders', '--stop-for', self.env['PASEO_HOME'], cwd=repo)
        self.assertIsNone(self.reminder_holder())
        with (state/'reminder-worker.lock').open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_reminder_worker_resumes_after_successor_exits_before_readiness(self):
        repo = self.register('private', 'alpha')
        path = self.reminder_fixture(repo)
        self.env['AGENT_KIT_BOARD_REMINDER_AUTOSTART'] = '1'
        self.cli('sync', repo)
        first = self.wait_for_reminder(self.reminder_holder)
        target_path = path.parent/'reminder-target'
        first_target = target_path.read_bytes()

        child_started = self.base/'child-started'
        child_exit = self.base/'child-exit'
        self.env.update(FIXTURE_CHILD_STARTED=str(child_started), FIXTURE_CHILD_EXIT=str(child_exit))
        module = self.source/'tools'/'board_reminder_worker.py'
        module.write_text(module.read_text().removesuffix('    main()\n') + '''
    Path(os.environ['FIXTURE_CHILD_STARTED']).touch()
    while not Path(os.environ['FIXTURE_CHILD_EXIT']).exists():
        time.sleep(.025)
    raise SystemExit(17)
''')
        self.commit('fixture successor exits during startup')
        self.git('tag', TAG)
        with subprocess.Popen([self.source/'agent-kit', 'sync', repo, '--version', TAG], cwd=self.source,
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as sync:
            try:
                self.wait_for_reminder(child_started.exists)
                self.assertIsNone(sync.poll())
                self.assertNotEqual(target_path.read_bytes(), first_target)
                self.make_reminder_due(path)
            finally:
                child_exit.touch()
            stdout, stderr = sync.communicate(timeout=10)
        self.assertEqual(sync.returncode, 2, stdout + stderr)
        self.assertIn('exited before initializing', stderr)
        self.assertEqual(target_path.read_bytes(), first_target)
        self.assertNotEqual(self.wait_for_reminder(self.reminder_holder), first)
        self.wait_for_reminder(self.calls.exists)
        self.cli('board', 'reminders', cwd=repo)
        sends = self.calls.read_text().splitlines()
        self.assertEqual(len(sends), 1)
        self.assertIn('work is due for a check-in on a blocker review', sends[0])

    def test_reminder_worker_backs_off_for_unavailable_checkout(self):
        repo = self.register('private', 'alpha')
        other = self.register('private', 'beta')
        self.reminder_fixture(repo)
        moved = self.base/'moved'
        repo.rename(moved)
        self.addCleanup(moved.rename, repo)

        probes = self.base/'unavailable-probes'
        self.env.update(FIXTURE_UNAVAILABLE_CHECKOUT=str(repo), FIXTURE_PROBES=str(probes),
                        FIXTURE_GIT=shutil.which('git', path=self.env['PATH']),
                        AGENT_KIT_BOARD_REMINDER_AUTOSTART='1')
        self.script(self.fake/'git', '''
if [ "$1" = -C ] && [ "$2" = "$FIXTURE_UNAVAILABLE_CHECKOUT" ] && [ "$4" = --show-toplevel ]; then
    printf 'probe\n' >> "$FIXTURE_PROBES"
fi
exec "$FIXTURE_GIT" "$@"
''')
        self.cli('board', 'reminders', '--wake')
        self.wait_for_reminder(probes.exists)
        first = self.wait_for_reminder(self.reminder_holder)
        time.sleep(1)
        self.assertEqual(probes.read_text().splitlines(), ['probe'])
        self.cli('sync', other)
        self.assertNotEqual(self.wait_for_reminder(self.reminder_holder), first)
        self.wait_for_reminder(lambda: len(probes.read_text().splitlines()) == 2)
        self.cli('board', 'reminders', '--stop-for', self.env['PASEO_HOME'])
        self.assertIsNone(self.reminder_holder())

    def pins(self):
        return [entry['version'] for entry in json.loads(self.cli('status').stdout).values()]

    def registry(self):
        return json.loads(self.cli('status').stdout)

    def save_registry(self, entries):
        self.config.mkdir(parents=True, exist_ok=True)
        text = '# Fixture registry.\n'
        for key, item in sorted(entries.items()):
            text += '\n[repos.' + json.dumps(key) + ']\n'
            for name, value in sorted(item.items()):
                text += name + ' = ' + json.dumps(value) + '\n'
        (self.config/'repos.toml').write_text(text)

    @staticmethod
    def tree_bytes(root, *, timestamps=False):
        result = {}
        for path in sorted(root.rglob('*')):
            relative = str(path.relative_to(root))
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if path.is_symlink():
                result[relative] = ('symlink', mode, os.readlink(path))
            elif path.is_dir():
                result[relative] = ('directory', mode)
            elif path.is_file():
                result[relative] = ('file', mode, path.read_bytes())
            if timestamps and relative in result:
                result[relative] += (info.st_mtime_ns, info.st_ctime_ns)
        return result

    def seen(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def scheduler(self, body, *, project_max=0, machine_max=None):
        scheduler = self.fake/'scheduler'
        self.config.mkdir(exist_ok=True)
        default = project_max if machine_max is None else machine_max
        (self.config/'machine.toml').write_text(
            f'heavy_scheduler = {json.dumps(str(scheduler))}\n[heavy]\nproject_max = {default}\n')
        self.script(scheduler,
                    '[ "$1" = "--project" ] && [ "$2" = "$PWD/.git" ] && '
                    f'[ "$5" = "--project-max" ] && [ "$6" = "{project_max}" ] && '
                    '[ "$7" = "unit-test" ] && [ "$8" = "--" ] || exit 99\n'
                    'echo scheduler >> "$FIXTURE_CALLS"\n' + body)

    def python_scheduler(self, body):
        script = self.base/'scheduler.py'
        script.write_text(body)
        self.scheduler(f'shift 8\nexec {shlex.join((sys.executable, str(script)))} "$@"\n')

    def start_release(self):
        self.branch('candidate')
        self.git('checkout', 'main')
        return subprocess.Popen((str(self.source/'agent-kit'), 'release', TAG, '--branch',
                                 'candidate', '--apply', '--yes'), cwd=self.source, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)

    def wait_for_file(self, path):
        deadline = time.monotonic() + 15
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(path.exists(), f'{path.name} was never created')

    def assert_cancelled_release(self, process):
        stdout, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 2, stdout + stderr)
        self.assertIn('full unittest gate cancelled; no test result', stderr)
        self.assertIn('Resume after resolving', stdout)
        self.assertEqual(self.git('rev-parse', 'main', cwd=self.origin).stdout.strip(), self.initial)
        self.git('show-ref', '--verify', f'refs/tags/{TAG}', cwd=self.origin, code=128)

    def prompt(self, answer, *args, while_waiting=None):
        master, slave = pty.openpty()
        try:
            with subprocess.Popen([str(self.source/'agent-kit'), 'release', TAG, '--apply', *args],
                                  cwd=self.source, env=self.env, stdin=slave, stdout=slave,
                                  stderr=slave) as command:
                os.close(slave)
                slave = None
                output = b''
                try:
                    while b'Type yes to continue' not in output:
                        self.assertTrue(select.select([master], [], [], 10)[0], output)
                        output += os.read(master, 8192)
                    if while_waiting:
                        while_waiting()
                    os.write(master, (answer + '\n').encode())
                    return command.wait(timeout=45)
                finally:
                    if command.poll() is None:
                        command.kill()
        finally:
            os.close(master)
            if slave is not None:
                os.close(slave)

    def test_s1_dry_run_approval_and_revalidation(self):
        self.branch('candidate')
        self.git('checkout', 'main')
        plan = self.release('--branch', 'candidate')
        self.assertIn('Dry run', plan.stdout)
        self.assertEqual(self.release('--dry-run', '--branch', 'candidate').stdout, plan.stdout)
        self.assertIn('not allowed', self.release('--dry-run', '--apply', code=2).stderr)
        self.assertIn('Fast-forward candidate', plan.stdout)
        self.assertEqual(self.seen(), [])
        self.assertFalse(list((self.source/'.git').glob('agent-kit-release*')))
        self.assertIn('requires a terminal', self.release('--apply', code=2).stderr)
        self.assertEqual(self.prompt('no', '--branch', 'candidate'), 1)
        self.assertEqual(self.git('rev-parse', 'HEAD').stdout.strip(), self.initial)

        def move_branch():
            self.git('branch', '--force', 'candidate', 'main')

        self.assertEqual(self.prompt('yes', '--branch', 'candidate', while_waiting=move_branch), 2)
        self.assertFalse((self.source/'.git'/f'agent-kit-release-{TAG}.json').exists())
        self.assertEqual(self.prompt('yes', '--branch', 'candidate'), 0)

    def test_s1_fast_forward_preserves_an_ignored_file(self):
        self.branch('candidate')
        ignored = self.source/'__pycache__'/'owner-data'
        ignored.parent.mkdir(exist_ok=True)
        ignored.write_text('branch version')
        self.git('add', '-f', ignored)
        self.git('commit', '-m', 'fixture branch tracks ignored path')
        self.git('checkout', 'main')
        ignored.parent.mkdir(exist_ok=True)
        ignored.write_text('local version')
        self.assertIn('git merge failed', self.release('--branch', 'candidate',
                                                       '--apply', '--yes', code=2).stderr)
        self.assertEqual(ignored.read_text(), 'local version')
        self.assertEqual(self.git('rev-parse', 'HEAD').stdout.strip(), self.initial)

    def test_s1_preconditions_use_live_origin_and_reject_tags_and_non_ff(self):
        (self.source/'dirty').touch()
        self.assertIn('clean checkout', self.release(code=2).stderr)
        (self.source/'dirty').unlink()
        self.branch('one')
        self.assertIn('local main', self.release(code=2).stderr)
        self.git('checkout', 'main')
        self.branch('two', 'elsewhere.txt')
        self.git('checkout', 'main')
        self.assertIn('given order', self.release('--branch', 'one', '--branch', 'two', code=2).stderr)
        self.git('tag', TAG, 'two')
        self.assertIn('target tag already exists', self.release(code=2).stderr)
        self.git('push', 'origin', TAG)
        self.git('tag', '-d', TAG)
        self.assertIn('target tag already exists', self.release(code=2).stderr)
        self.git('--git-dir', self.origin, 'update-ref', '-d', f'refs/tags/{TAG}')
        other = self.base/'other'
        self.git('clone', self.origin, other)
        self.assertIn('share the agent-kit Git repository', self.release(cwd=other, code=2).stderr)
        (other/'advance').touch()
        self.commit('advance live main', cwd=other)
        self.git('push', 'origin', 'main', cwd=other)
        self.assertIn('live origin/main', self.release(code=2).stderr)

    def test_s2_ff_gate_failure_verified_retry_and_atomic_publish(self):
        self.branch('first')
        candidate = self.branch('second')
        self.git('checkout', 'main')
        marker = Path(self.env['FIXTURE_FAIL_TEST'])
        marker.touch()
        run = self.release('--branch', 'first', '--branch', 'second', '--apply', '--yes', code=2)
        self.assertIn('python3 -m unittest discover -s tests -q', run.stderr)
        self.assertIn('Resume', run.stdout)
        self.assertEqual(self.git('rev-parse', 'HEAD').stdout.strip(), candidate)
        self.assertEqual(self.git('--git-dir', self.origin, 'rev-parse', 'main').stdout.strip(), self.initial)
        expected = self.changelog.replace(b'# Unreleased', b'# 0.9.3', 1)
        changelog = self.source/'CHANGELOG.md'
        self.assertEqual(changelog.read_bytes(), expected)
        changelog.write_bytes(expected + b'owner edit\n')
        self.assertIn('approved release bytes', self.release('--apply', '--yes', code=2).stderr)
        changelog.write_bytes(expected)
        self.git('add', 'CHANGELOG.md')
        marker.unlink()
        hook = self.origin/'hooks/pre-receive'
        self.script(hook, f'echo {SECRET} >&2\nexit 1\n')
        self.assertIn('git push failed', self.release('--apply', '--yes', code=2).stderr)
        tag_commit = self.git('rev-parse', TAG).stdout.strip()
        self.assertEqual(self.git('--git-dir', self.origin, 'rev-parse', 'main').stdout.strip(), self.initial)
        self.git('--git-dir', self.origin, 'rev-parse', '--verify', f'refs/tags/{TAG}', code=128)
        hook.unlink()
        done = self.release('--apply', '--yes')
        self.assertIn('Release files and full unittest gate | verified', done.stdout)
        self.assertEqual(self.git('--git-dir', self.origin, 'rev-parse', 'main', TAG).stdout.split(),
                         [tag_commit, tag_commit])
        self.assertEqual(self.git('rev-parse', 'HEAD^').stdout.strip(), candidate)
        self.assertEqual(self.git('status', '--porcelain').stdout, '')
        self.release('--apply', '--yes')
        self.assertEqual(self.seen(), ['gate', 'gate'])

    def test_nested_release_apply_stops_before_changing_the_checkout(self):
        self.branch('candidate')
        self.git('checkout', 'main')
        self.scheduler('[ -z "$HEAVY_JOB_CLASS" ] || exit 125\n'
                       'shift 8\nHEAVY_JOB_CLASS=unit-test exec "$@"\n', project_max=1)
        run = self.cli('heavy', 'unit-test', '--', self.source/'agent-kit',
                       'release', TAG, '--branch', 'candidate', '--apply', '--yes', code=2)
        self.assertIn(f'agent-kit release {TAG} --branch candidate --apply', run.stderr)
        self.assertEqual(self.seen(), ['scheduler'])
        self.assertEqual(self.git('rev-parse', 'HEAD').stdout.strip(), self.initial)
        self.assertEqual((self.source/'VERSION').read_text(), '0.9.2\n')
        self.assertEqual((self.source/'CHANGELOG.md').read_bytes(), self.changelog)
        self.assertFalse(list((self.source/'.git').glob('agent-kit-release*')))

    def test_scheduler_exit_124_is_reported_as_admission_failure(self):
        self.scheduler('exit 124\n')
        run = self.release('--apply', '--yes', code=2)
        self.assertIn('scheduler admission', run.stderr)
        self.assertIn('exit 124', run.stderr)
        self.assertNotIn('timed out', run.stdout + run.stderr)
        self.assertEqual(self.seen(), ['scheduler'])

    def test_failed_gate_reports_failed_tests_and_keeps_a_private_bounded_log(self):
        (self.source/'tests'/'test_noise.py').write_text(
            'import unittest\n'
            'class Noise(unittest.TestCase):\n'
            '    def test_red(self):\n'
            '        print("output-prefix" + "x" * (1024 * 1024))\n'
            f'        self.fail({SECRET!r})\n')
        self.branch('candidate')
        self.git('checkout', 'main')
        result = self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.assertIn('test_noise.Noise.test_red', result.stderr)
        logs = list(self.data.glob('release-gates/**/*.log'))
        self.assertEqual(len(logs), 1)
        log, = logs
        self.assertIn(str(log), result.stderr)
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertLess(log.stat().st_size, 1024 * 1024)
        output = log.read_text()
        self.assertIn(SECRET, output)
        self.assertNotIn('output-prefix', output)

    def test_release_gate_uses_tracked_inputs_despite_an_untracked_overlay(self):
        self.scheduler('shift 8\nexec "$@"\n')
        (self.source/'tests'/'test_isolated.py').write_text(
            'from pathlib import Path\n'
            'assert not Path("agent-kit.toml").exists()\n'
            'assert not Path("__pycache__/owner-data").exists()\n')
        self.branch('candidate')
        self.git('checkout', 'main')
        (self.source/'agent-kit.toml').write_text('invalid-local-overlay\n')
        (self.source/'__pycache__').mkdir(exist_ok=True)
        local_file = self.source/'__pycache__'/'owner-data'
        local_file.touch()
        result = self.release('--branch', 'candidate', '--apply', '--yes')
        self.assertIn('untracked agent-kit.toml', result.stdout)
        self.assertEqual(self.seen(), ['scheduler', 'gate'])
        self.assertEqual((self.source/'agent-kit.toml').read_text(), 'invalid-local-overlay\n')
        self.assertTrue(local_file.exists())

    def test_abort_restores_live_main_and_backs_up_the_unpublished_journal(self):
        candidate = self.branch('candidate')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        pending = self.source/'.git'/f'agent-kit-release-{TAG}.json'
        journal = pending.read_bytes()
        self.git('add', 'CHANGELOG.md')
        index = self.source/'.git'/'index'
        upstream = self.base/'upstream'
        self.git('clone', self.origin, upstream)
        (upstream/'upstream.txt').touch()
        self.commit('advance live main', cwd=upstream)
        self.git('push', 'origin', 'main', cwd=upstream)
        live = self.git('rev-parse', 'HEAD', cwd=upstream).stdout.strip()
        self.git('branch', 'local-mirror', self.initial)
        self.git('config', 'remote.origin.fetch', '+refs/heads/main:refs/heads/local-mirror')
        index.chmod(0o664)
        result = self.cli('release', 'abort', TAG)
        self.assertEqual(stat.S_IMODE(index.stat().st_mode), 0o664)
        self.assertIn(live, result.stdout)
        backup, = list(pending.parent.glob(f'agent-kit-release-{TAG}.aborted-*.json'))
        self.assertEqual(backup.read_bytes(), journal)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertFalse(pending.exists())
        self.assertEqual(self.git('rev-parse', 'main').stdout.strip(), live)
        self.assertEqual(self.git('rev-parse', 'local-mirror').stdout.strip(), self.initial)
        self.assertEqual(self.git('rev-parse', 'candidate').stdout.strip(), candidate)
        self.assertIn(candidate, self.git('for-each-ref', '--format=%(objectname)',
                                         f'refs/agent-kit/aborted/{TAG}').stdout)
        self.assertEqual(self.git('status', '--porcelain').stdout, '')
        self.assertEqual((self.source/'VERSION').read_bytes(), b'0.9.2\n')
        self.assertEqual((self.source/'CHANGELOG.md').read_bytes(), self.changelog)

    def test_abort_refuses_a_release_commit_even_if_the_push_failed(self):
        self.branch('candidate')
        self.git('checkout', 'main')
        self.script(self.origin/'hooks/pre-receive', 'exit 1\n')
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        head = self.git('rev-parse', 'HEAD').stdout.strip()
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('release commit', result.stderr)
        self.assertEqual(self.git('rev-parse', 'HEAD').stdout.strip(), head)
        self.assertTrue((self.source/'.git'/f'agent-kit-release-{TAG}.json').is_file())

    def test_abort_preserves_unexpected_edits(self):
        self.branch('candidate')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        (self.source/'VERSION').write_text('0.9.99\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('approved release bytes', result.stderr)
        self.assertEqual((self.source/'VERSION').read_text(), '0.9.99\n')

    def test_abort_keeps_an_ignored_file_in_the_way_of_live_main(self):
        (self.source/'artifact').write_text('tracked\n')
        self.commit('live tracks an artifact')
        self.git('push', 'origin', 'main')
        self.git('checkout', '-b', 'candidate')
        self.git('rm', 'artifact')
        self.commit('remove artifact from candidate')
        candidate = self.git('rev-parse', 'HEAD').stdout.strip()
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        (self.source/'.git'/'info'/'exclude').write_text('artifact\n')
        (self.source/'artifact').write_text('owner data\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('blocks safe restoration', result.stderr)
        self.assertEqual((self.source/'artifact').read_text(), 'owner data\n')
        self.assertEqual(self.git('rev-parse', 'main').stdout.strip(), candidate)
        self.assertTrue((self.source/'.git'/f'agent-kit-release-{TAG}.json').is_file())

    def abort_race_fixture(self):
        self.branch('candidate')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)

    def wrap_git(self, body):
        script = self.base/'git-wrapper.py'
        real_git = shutil.which('git')
        script.write_text('import os, subprocess, sys\nfrom pathlib import Path\n'
                          f'real_git = {real_git!r}\n' + body +
                          '\nos.execv(real_git, [real_git, *sys.argv[1:]])\n')
        self.script(self.fake/'git', f'exec {shlex.join((sys.executable, str(script)))} "$@"\n')

    def inject_python(self, body):
        (self.fake/'sitecustomize.py').write_text('import os\nfrom pathlib import Path\n' + body)
        self.env['PYTHONPATH'] = str(self.fake)
        self.addCleanup(self.env.pop, 'PYTHONPATH', None)

    def test_abort_preserves_an_editor_save_during_displacement(self):
        (self.source/'z.txt').write_text('live\n')
        self.commit('add tracked file')
        self.git('push', 'origin', 'main')
        self.git('checkout', '-b', 'candidate')
        (self.source/'z.txt').write_text('candidate\n')
        self.commit('edit tracked file')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.inject_python('rename = os.rename\n'
                           'def save_before_move(src, dst, *args, **kwargs):\n'
                           '    if src == "z.txt" and ".agent-kit-abort-" in str(dst):\n'
                           '        Path("z.txt").write_text("owner-only\\n")\n'
                           '    return rename(src, dst, *args, **kwargs)\n'
                           'os.rename = save_before_move\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn("an unexpected version of 'z.txt' is preserved", result.stderr)
        self.assertEqual((self.source/'z.txt').read_text(), 'owner-only\n')
        self.assertEqual(self.git('rev-parse', 'main').stdout, self.git('rev-parse', 'candidate').stdout)
        self.assertFalse((self.source/'.git'/'index.lock').exists())
        backups = [file.read_text() for spool in (self.source/'.git').glob('.agent-kit-abort-*')
                   for file in spool.glob('old-*')]
        self.assertIn('owner-only\n', backups)

    def test_abort_retains_writes_to_an_open_displaced_original(self):
        (self.source/'z.txt').write_text('live\n')
        self.commit('add tracked file')
        self.git('push', 'origin', 'main')
        self.git('checkout', '-b', 'candidate')
        (self.source/'z.txt').write_text('candidate\n')
        self.commit('edit tracked file')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.inject_python('original = open("z.txt", "r+")\n'
                           'replace = os.replace\n'
                           'def save_to_original(src, dst, *args, **kwargs):\n'
                           f'    if Path(dst).name == "agent-kit-release-{TAG}.json":\n'
                           '        if \'\"completed\": true\' in Path(src).read_text():\n'
                           '            original.write("owner-only\\n")\n'
                           '            original.truncate()\n'
                           '            original.flush()\n'
                           '    return replace(src, dst, *args, **kwargs)\n'
                           'os.replace = save_to_original\n')
        result = self.cli('release', 'abort', TAG)
        spool, = (self.source/'.git').glob('.agent-kit-abort-*')
        self.assertIn(str(spool), result.stdout)
        changes = json.loads((spool/'paths.json').read_text())
        saved, = [spool/f'old-{change["slot"]}' for change in changes if change['name'] == 'z.txt']
        self.assertEqual(saved.read_text(), 'owner-only\n')
        self.assertEqual((self.source/'z.txt').read_text(), 'live\n')

    def test_abort_retries_a_failed_final_index_install(self):
        self.abort_race_fixture()
        index = self.source/'.git'/'index'
        self.inject_python('replace = os.replace\n'
                           'def fail_index_install(src, dst, *args, **kwargs):\n'
                           f'    if Path(dst) == Path({str(index)!r}) and Path(src).name == "index.lock":\n'
                           '        raise OSError(5, "injected install failure")\n'
                           '    return replace(src, dst, *args, **kwargs)\n'
                           'os.replace = fail_index_install\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('could not finish the abort transaction', result.stderr)
        self.assertEqual(self.git('rev-parse', 'main').stdout.strip(), self.initial)
        self.assertTrue(index.with_name('index.lock').exists())
        self.env.pop('PYTHONPATH')
        self.cli('release', 'abort', TAG)
        self.assertEqual(self.git('status', '--porcelain').stdout, '')
        self.assertFalse(index.with_name('index.lock').exists())

    def test_abort_recovers_an_interrupted_private_checkout(self):
        self.abort_race_fixture()
        directory = self.source/'.git'
        pending = directory/f'agent-kit-release-{TAG}.json'
        state = json.loads(pending.read_text())
        stage = directory/'agent-kit-abort-interrupted'
        shadow = stage/'target'/'git'
        shadow.mkdir(parents=True)
        (shadow/'index.lock').touch()
        (stage/'pending-index').touch()
        os.link(stage/'pending-index', directory/'index.lock')
        state['abort'] = {'source': state['plan']['candidate'], 'target': self.initial,
                          'git_dir': str(directory), 'stage': stage.name}
        pending.write_text(json.dumps(state))
        with (stage/'lease').open('w') as active_writer:
            fcntl.flock(active_writer, fcntl.LOCK_EX)
            result = self.cli('release', 'abort', TAG, code=2)
            self.assertIn('the private abort checkout is still running', result.stderr)
            self.assertTrue((directory/'index.lock').exists())
        self.git('remote', 'set-url', 'origin', self.base/'unavailable-origin.git')
        self.cli('release', 'abort', TAG, code=2)
        self.assertFalse((directory/'index.lock').exists())
        self.assertFalse(stage.exists())
        self.git('remote', 'set-url', 'origin', self.origin)
        self.cli('release', 'abort', TAG)
        self.assertEqual(self.git('status', '--porcelain').stdout, '')

    def test_abort_restores_paths_that_changed_between_files_and_directories(self):
        (self.source/'file-path').write_text('live file\n')
        (self.source/'directory-path').mkdir()
        (self.source/'directory-path'/'nested.txt').write_text('live nested file\n')
        self.commit('add paths with different types')
        self.git('push', 'origin', 'main')
        self.git('checkout', '-b', 'candidate')
        (self.source/'file-path').unlink()
        (self.source/'file-path'/'intermediate').mkdir(parents=True)
        (self.source/'file-path'/'intermediate'/'nested.txt').write_text('candidate nested file\n')
        shutil.rmtree(self.source/'directory-path')
        (self.source/'directory-path').write_text('candidate file\n')
        self.commit('swap path types')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.cli('release', 'abort', TAG)
        self.assertEqual((self.source/'file-path').read_text(), 'live file\n')
        self.assertEqual((self.source/'directory-path'/'nested.txt').read_text(), 'live nested file\n')
        self.assertEqual(self.git('status', '--porcelain').stdout, '')

    def test_abort_restores_the_exact_spelling_of_case_only_renames(self):
        (self.source/'lower.txt').write_text('live\n')
        (self.source/'other.txt').write_text('same\n')
        self.commit('add lowercase paths')
        self.git('push', 'origin', 'main')
        self.git('checkout', '-b', 'candidate')
        for before, after in (('lower.txt', 'Lower.txt'), ('other.txt', 'Other.txt')):
            self.git('mv', before, 'intermediate.txt')
            self.git('mv', 'intermediate.txt', after)
        (self.source/'Lower.txt').write_text('candidate\n')
        self.commit('rename with and without a content change')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.cli('release', 'abort', TAG)
        self.assertEqual({name for name in os.listdir(self.source) if name.lower() in ('lower.txt', 'other.txt')},
                         {'lower.txt', 'other.txt'})
        self.assertEqual((self.source/'lower.txt').read_text(), 'live\n')
        self.assertEqual(self.git('status', '--porcelain').stdout, '')

    def test_abort_detects_an_ignored_file_in_a_directory_it_must_replace(self):
        destination = self.source/'obstruction'
        destination.write_text('live file\n')
        self.commit('add live file')
        self.git('push', 'origin', 'main')
        self.git('checkout', '-b', 'candidate')
        destination.unlink()
        destination.mkdir()
        (destination/'page').write_text('candidate child\n')
        self.commit('change file to directory')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        (self.source/'.git'/'info'/'exclude').write_text('local.cache\n')
        (destination/'local.cache').write_text('private data\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('obstruction/local.cache blocks safe restoration', result.stderr)
        self.assertEqual((destination/'page').read_text(), 'candidate child\n')
        self.assertEqual((destination/'local.cache').read_text(), 'private data\n')
        self.assertFalse((self.source/'.git'/'index.lock').exists())
        (destination/'local.cache').unlink()
        self.inject_python('rmdir = os.rmdir\n'
                           'def add_obstruction(path, *args, **kwargs):\n'
                           '    if path == "obstruction":\n'
                           '        Path("obstruction/local.cache").write_text("late private data\\n")\n'
                           '    return rmdir(path, *args, **kwargs)\n'
                           'os.rmdir = add_obstruction\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn("'obstruction' blocks safe restoration", result.stderr)
        self.assertEqual((destination/'local.cache').read_text(), 'late private data\n')
        self.assertFalse((self.source/'.git'/'index.lock').exists())
        spool, = (self.source/'.git').glob('.agent-kit-abort-*')
        manifest = json.loads((spool/'paths.json').read_text())
        saved, = [spool/f'old-{change["slot"]}' for change in manifest if change['name'] == 'obstruction/page']
        self.assertEqual(saved.read_text(), 'candidate child\n')

    def test_abort_detects_an_ignored_file_in_a_case_aliased_directory(self):
        (self.source/'folder').mkdir()
        (self.source/'folder'/'page').write_text('live content\n')
        if not (self.source/'Folder').exists():
            self.skipTest('the fixture filesystem distinguishes directory case')
        self.commit('add lowercase directory')
        self.git('push', 'origin', 'main')
        self.git('checkout', '-b', 'candidate')
        self.git('mv', 'folder', 'intermediate-folder')
        self.git('mv', 'intermediate-folder', 'Folder')
        self.commit('change directory case')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        (self.source/'.git'/'info'/'exclude').write_text('local.cache\n')
        (self.source/'Folder'/'local.cache').write_text('private data\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('Folder/local.cache blocks safe restoration', result.stderr)
        self.assertEqual((self.source/'Folder'/'page').read_text(), 'live content\n')
        self.assertFalse((self.source/'.git'/'index.lock').exists())

    def test_abort_restores_a_tracked_unicode_name(self):
        path = self.source/unicodedata.normalize('NFD', 'café.txt')
        path.write_text('live\n')
        self.git('config', 'core.precomposeUnicode', 'true')
        self.commit('add Unicode path')
        self.git('push', 'origin', 'main')
        self.git('checkout', '-b', 'candidate')
        path.write_text('candidate\n')
        self.commit('change Unicode path')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.cli('release', 'abort', TAG)
        self.assertEqual(path.read_text(), 'live\n')
        self.assertEqual(self.git('status', '--porcelain').stdout, '')

    def test_abort_places_cross_device_recovery_outside_the_checkout(self):
        from types import SimpleNamespace
        from tools.release_abort import recovery_directory

        git_dir = self.source/'.git'
        path_stat = Path.stat

        def stat_on_other_device(path, *args, **kwargs):
            if path == git_dir:
                return SimpleNamespace(st_dev=-1)
            return path_stat(path, *args, **kwargs)

        with patch.object(Path, 'stat', stat_on_other_device):
            stash = recovery_directory(self.source, git_dir)
        self.assertEqual(stash.parent, self.source.parent)
        self.assertEqual(stat.S_IMODE(stash.stat().st_mode), 0o700)
        (stash/'old-0').write_text('private recovery bytes\n')
        self.git('add', '-A')
        self.assertEqual(self.git('diff', '--cached', '--name-only').stdout, '')

    def test_abort_places_cross_device_recovery_outside_enclosing_checkouts(self):
        from types import SimpleNamespace
        from tools.release_abort import recovery_directory

        outer = self.base/'outer'
        outer.mkdir()
        self.git('init', '--initial-branch=main', cwd=outer)
        (outer/'.gitignore').write_text('/kit/\n')
        self.commit('ignore the linked checkout only', cwd=outer)
        linked = outer/'kit'
        self.git('worktree', 'add', '--detach', linked, self.initial)
        git_dir = Path(self.git('rev-parse', '--absolute-git-dir', cwd=linked).stdout.strip())
        path_stat = Path.stat

        def stat_on_other_device(path, *args, **kwargs):
            if path == git_dir:
                return SimpleNamespace(st_dev=-1)
            return path_stat(path, *args, **kwargs)

        with patch.object(Path, 'stat', stat_on_other_device):
            stash = recovery_directory(linked, git_dir)
        self.assertEqual(stash.parent, outer.parent)
        (stash/'old-0').write_text('private recovery bytes\n')
        self.git('add', '-A', cwd=outer)
        self.assertEqual(self.git('diff', '--cached', '--name-only', cwd=outer).stdout, '')

    def test_abort_rechecks_edits_after_the_last_origin_request(self):
        self.abort_race_fixture()
        self.wrap_git('if "ls-remote" in sys.argv:\n'
                      f'    counter = Path({str(self.base / "origin-check")!r})\n'
                      '    if counter.exists():\n'
                      '        Path("VERSION").write_text("owner edit\\n")\n'
                      '    counter.touch()\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('approved release bytes', result.stderr)
        self.assertEqual((self.source/'VERSION').read_text(), 'owner edit\n')

    def test_abort_does_not_displace_a_concurrent_git_commit(self):
        self.abort_race_fixture()
        self.wrap_git('if "update-ref" in sys.argv and any(arg.startswith("Abort release") for arg in sys.argv):\n'
                      '    tree = subprocess.check_output([real_git, "rev-parse", "HEAD^{tree}"], text=True).strip()\n'
                      '    head = subprocess.check_output([real_git, "rev-parse", "HEAD"], text=True).strip()\n'
                      '    owner = subprocess.check_output([real_git, "commit-tree", tree, "-p", head,\n'
                      '                                     "-m", "owner commit"], text=True).strip()\n'
                      '    subprocess.run([real_git, "update-ref", "refs/heads/main", owner, head], check=True)\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('the new commit was preserved', result.stderr)
        self.assertEqual(self.git('log', '-1', '--format=%s', 'main').stdout.strip(), 'owner commit')
        self.assertEqual(self.git('symbolic-ref', 'HEAD').stdout.strip(), 'refs/heads/main')
        self.assertFalse((self.source/'.git'/'index.lock').exists())
        (self.source/'additional-owner-file').touch()
        self.git('add', 'additional-owner-file')
        self.assertIn('additional-owner-file', self.git('diff', '--cached', '--name-only').stdout.splitlines())
        self.git('branch', 'owner-saved', 'HEAD')
        self.git('reset', '--hard', self.initial)
        result = self.cli('release', 'abort', TAG)
        self.assertIn('Finished the local abort', result.stdout)
        self.assertEqual(self.git('log', '-1', '--format=%s', 'owner-saved').stdout.strip(), 'owner commit')
        self.assertFalse((self.source/'.git'/f'agent-kit-release-{TAG}.json').exists())

    def test_abort_releases_its_index_lock_if_a_tag_appears_before_the_ref_move(self):
        self.abort_race_fixture()
        published = self.base/'tag-created'
        self.wrap_git('if "checkout" in sys.argv and any(arg.startswith("--git-dir=") for arg in sys.argv):\n'
                      f'    marker = Path({str(published)!r})\n'
                      '    if not marker.exists():\n'
                      f'        subprocess.run([real_git, "tag", {TAG!r}], cwd={str(self.source)!r}, check=True)\n'
                      '        marker.touch()\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('the tag or origin changed during abort', result.stderr)
        self.assertEqual(self.git('rev-parse', 'main').stdout, self.git('rev-parse', 'candidate').stdout)
        self.assertFalse((self.source/'.git'/'index.lock').exists())
        spool, = (self.source/'.git').glob('.agent-kit-abort-*')
        self.assertTrue(list(spool.glob('old-*')))

    def test_abort_keeps_the_stopped_journal_if_main_moves_during_reconciliation(self):
        self.abort_race_fixture()
        self.wrap_git('if "update-ref" in sys.argv and any(arg.startswith("Abort release") for arg in sys.argv):\n'
                      '    raise SystemExit(1)\n')
        self.cli('release', 'abort', TAG, code=2)
        self.git('reset', '--hard', self.initial)
        (self.source/'README.md').write_text('owner staged bytes\n')
        self.git('add', 'README.md')
        self.wrap_git('if "symbolic-ref" in sys.argv:\n'
                      '    subprocess.run([real_git, "commit", "-m", "owner commit"],\n'
                      '                   stdout=subprocess.DEVNULL, check=True)\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('local main moved away from the abort target', result.stderr)
        self.assertEqual(self.git('log', '-1', '--format=%s', 'main').stdout.strip(), 'owner commit')
        self.assertTrue((self.source/'.git'/f'agent-kit-release-{TAG}.json').exists())

    def test_abort_keeps_main_attached_and_blocks_git_during_the_worktree_update(self):
        self.abort_race_fixture()
        attempts = self.base/'attempts'
        self.wrap_git('if "checkout" in sys.argv and any(arg.startswith("--git-dir=") for arg in sys.argv):\n'
                      '    result = subprocess.run([real_git, *sys.argv[1:]], check=False)\n'
                      '    owner = subprocess.run([real_git, "commit", "--allow-empty", "-qm", "owner"],\n'
                      f'                           cwd={str(self.source)!r}, capture_output=True)\n'
                      f'    sibling = subprocess.run([real_git, "worktree", "add", {str(self.base / "sibling")!r},\n'
                      f'                             "main"], cwd={str(self.source)!r}, capture_output=True)\n'
                      f'    Path({str(attempts)!r}).write_text(f"{{owner.returncode}} {{sibling.returncode}}")\n'
                      '    raise SystemExit(result.returncode)\n')
        self.cli('release', 'abort', TAG)
        owner, sibling = map(int, attempts.read_text().split())
        self.assertNotEqual(owner, 0)
        self.assertNotEqual(sibling, 0)
        self.assertEqual(self.git('symbolic-ref', 'HEAD').stdout.strip(), 'refs/heads/main')

    def test_abort_defers_sigterm_until_the_index_transaction_has_drained(self):
        self.abort_race_fixture()
        self.wrap_git('if "checkout" in sys.argv and any(arg.startswith("--git-dir=") for arg in sys.argv):\n'
                      '    import signal\n'
                      '    os.kill(os.getppid(), signal.SIGTERM)\n')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('interrupted after the index transaction', result.stderr)
        self.assertFalse((self.source/'.git'/'index.lock').exists())
        self.assertEqual(self.git('rev-parse', 'main').stdout.strip(), self.initial)
        upstream = self.base/'upstream'
        self.git('clone', self.origin, upstream)
        (upstream/'VERSION').write_text('0.9.4\n')
        self.commit('publish a higher version', cwd=upstream)
        self.git('tag', 'v0.9.4', cwd=upstream)
        self.git('push', 'origin', 'main', 'v0.9.4', cwd=upstream)
        self.cli('release', 'abort', TAG)
        self.assertEqual(self.git('rev-parse', 'main').stdout.strip(), self.initial)
        self.assertFalse((self.source/'.git'/f'agent-kit-release-{TAG}.json').exists())

    def test_abort_does_not_replace_an_index_modified_after_installation(self):
        self.abort_race_fixture()
        self.wrap_git('if "checkout" in sys.argv and any(arg.startswith("--git-dir=") for arg in sys.argv):\n'
                      '    import signal\n'
                      '    os.kill(os.getppid(), signal.SIGTERM)\n')
        self.cli('release', 'abort', TAG, code=2)
        (self.source/'README.md').write_text('owner staged bytes\n')
        self.git('add', 'README.md')
        self.git('restore', '--source=HEAD', '--worktree', 'README.md')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('the current index was preserved', result.stderr)
        self.assertEqual(self.git('show', ':README.md').stdout, 'owner staged bytes\n')
        self.assertFalse((self.source/'.git'/'index.lock').exists())

    def test_abort_rejects_an_unapproved_staged_mode(self):
        self.abort_race_fixture()
        self.git('update-index', '--chmod=+x', 'VERSION')
        result = self.cli('release', 'abort', TAG, code=2)
        self.assertIn('unexpected staged mode', result.stderr)
        self.assertTrue(self.git('ls-files', '--stage', 'VERSION').stdout.startswith('100755 '))

    def test_abort_resumes_from_a_pinned_target_after_origin_advances(self):
        self.abort_race_fixture()
        source = self.git('rev-parse', 'main').stdout.strip()
        upstream = self.base/'upstream'
        self.git('clone', self.origin, upstream)
        self.git('commit', '--allow-empty', '-m', 'first live advance', cwd=upstream)
        first = self.git('rev-parse', 'HEAD', cwd=upstream).stdout.strip()
        self.git('push', 'origin', 'main', cwd=upstream)
        self.git('fetch', 'origin', 'main')
        pending = self.source/'.git'/f'agent-kit-release-{TAG}.json'
        state = json.loads(pending.read_text())
        state['abort'] = {'source': source, 'target': first, 'git_dir': str(self.source/'.git')}
        pending.write_text(json.dumps(state))
        self.git('restore', '--', 'VERSION', 'CHANGELOG.md')
        self.git('read-tree', '-m', '-u', source, first)
        self.git('update-ref', 'refs/heads/main', first, source)
        self.git('commit', '--allow-empty', '-m', 'second live advance', cwd=upstream)
        second = self.git('rev-parse', 'HEAD', cwd=upstream).stdout.strip()
        self.git('push', 'origin', 'main', cwd=upstream)
        result = self.cli('release', 'abort', TAG)
        self.assertIn(second, result.stdout)
        self.assertEqual(self.git('symbolic-ref', 'HEAD').stdout.strip(), 'refs/heads/main')
        self.assertEqual(self.git('rev-parse', 'HEAD').stdout.strip(), second)
        self.assertFalse(pending.exists())

    def test_abort_can_finalize_after_the_same_tag_was_published_elsewhere(self):
        self.abort_race_fixture()
        source = self.git('rev-parse', 'main').stdout.strip()
        pending = self.source/'.git'/f'agent-kit-release-{TAG}.json'
        state = json.loads(pending.read_text())
        state['abort'] = {'source': source, 'target': self.initial, 'git_dir': str(self.source/'.git')}
        pending.write_text(json.dumps(state))
        self.git('restore', '--', 'VERSION', 'CHANGELOG.md')
        self.git('read-tree', '-m', '-u', source, self.initial)
        self.git('update-ref', 'refs/heads/main', self.initial, source)
        upstream = self.base/'upstream'
        self.git('clone', self.origin, upstream)
        (upstream/'VERSION').write_text(TAG[1:] + '\n')
        self.commit('release elsewhere', cwd=upstream)
        self.git('tag', TAG, cwd=upstream)
        self.git('push', '--atomic', 'origin', 'main', TAG, cwd=upstream)
        result = self.cli('release', 'abort', TAG)
        self.assertIn('Finished the local abort', result.stdout)
        self.assertEqual(self.git('rev-parse', 'main').stdout.strip(), self.initial)
        self.assertFalse(pending.exists())

    def test_abort_phase_is_bound_to_the_initiating_worktree(self):
        self.abort_race_fixture()
        pending = self.source/'.git'/f'agent-kit-release-{TAG}.json'
        state = json.loads(pending.read_text())
        state['abort'] = {'source': state['plan']['candidate'], 'target': self.initial,
                          'git_dir': str(self.source/'.git')}
        pending.write_text(json.dumps(state))
        sibling = self.base/'sibling'
        self.git('worktree', 'add', '--detach', sibling, self.initial)
        result = self.cli('release', 'abort', TAG, cwd=sibling, code=2)
        self.assertIn('worktree that started the transition', result.stderr)
        self.assertTrue(pending.exists())

    def prepare_fixture(self):
        self.env['TMPDIR'] = str(self.base)
        (self.source/'tests'/'test-pr-watch.sh').write_text('echo pr-watch >> "$FIXTURE_CALLS"\n')
        (self.source/'tests'/'test-work-board-clean-load.sh').write_text('echo work-board-clean-load >> "$FIXTURE_CALLS"\n')
        self.script(self.fake/'npm',
                    'printf "%s %s\n" "${PWD##*/}" "$*" >> "$FIXTURE_CALLS"\n')
        self.commit('fixture candidate gate tools')
        self.git('push', 'origin', 'main')
        return self.git('rev-parse', 'main').stdout.strip()

    def add_changelog_entry(self, entry):
        path = self.source/'CHANGELOG.md'
        current = path.read_bytes()
        path.write_bytes(current.replace(b'# Unreleased\r\n',
                                         f'# Unreleased\r\n\r\n- {entry}\r\n'.encode(), 1))
        self.commit('document candidate branch')

    def test_prepare_merges_ordered_branches_and_checks_the_combined_tree(self):
        base = self.prepare_fixture()
        self.branch('alpha', 'alpha.txt')
        self.add_changelog_entry('Alpha feature.')
        alpha = self.git('rev-parse', 'HEAD').stdout.strip()
        self.branch('beta', 'beta.txt')
        (self.source/'tests'/'test_combined.py').write_text(
            'from pathlib import Path\n'
            'assert Path("alpha.txt").is_file() and Path("beta.txt").is_file()\n')
        self.add_changelog_entry('Beta feature.')
        beta = self.git('rev-parse', 'HEAD').stdout.strip()
        self.git('checkout', 'main')
        self.scheduler('shift 8\nexec "$@"\n')
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta')
        candidate = self.git('rev-parse', 'integrate-0.9.3').stdout.strip()
        self.assertIn(candidate, result.stdout)
        self.assertIn('candidate gate passed', result.stdout)
        self.git('merge-base', '--is-ancestor', alpha, candidate)
        self.git('merge-base', '--is-ancestor', beta, candidate)
        self.assertEqual(self.git('rev-parse', 'HEAD').stdout.strip(), base)
        self.assertEqual(self.git('rev-parse', 'main', cwd=self.origin).stdout.strip(), base)
        self.assertEqual(self.seen(), ['scheduler', 'gate', 'pr-watch',
                                      'work-board ci --ignore-scripts --no-audit --no-fund',
                                      'work-board run rehearse', 'work-board run typecheck',
                                      'work-board-clean-load',
                                      'dev-insights ci --ignore-scripts --no-audit --no-fund',
                                      'dev-insights test', 'dev-insights run typecheck',
                                      'server ci --ignore-scripts --no-audit --no-fund',
                                      'server run test:gate', 'server run typecheck', 'server run drift'])

    def test_prepare_unions_three_parallel_changelogs_in_a_temporary_worktree(self):
        self.prepare_fixture()
        changelog = self.source/'CHANGELOG.md'
        history = b'# 0.9.2\r\n\r\n- Published.\r\n'
        changelog.write_bytes(history)
        self.commit('close the released changelog section')
        self.git('push', 'origin', 'main')
        for name in ('alpha', 'beta', 'gamma'):
            self.branch(name, f'{name}.txt')
            changelog.write_bytes(f'# Unreleased\r\n\r\n- {name} feature.\r\n\r\n'.encode() + history)
            self.commit(f'document {name}')
            self.git('checkout', 'main')
        config = (self.source/'.git'/'config').read_bytes()
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta', '--branch', 'gamma')
        candidate = self.git('show', 'integrate-0.9.3:CHANGELOG.md').stdout
        unreleased, released = candidate.split('# 0.9.2', 1)
        self.assertEqual(unreleased.count('# Unreleased'), 1)
        for name in ('alpha', 'beta', 'gamma'):
            self.assertEqual(unreleased.count(f'- {name} feature.'), 1)
        self.assertEqual(released, '\n\n- Published.\n')
        self.assertEqual((self.source/'.git'/'config').read_bytes(), config)
        worktree = Path(next(line.removeprefix('Worktree ') for line in result.stdout.splitlines()
                             if line.startswith('Worktree ')))
        self.assertTrue(worktree.parent.name.startswith('agent-kit-prepare-'))
        self.assertEqual(worktree.parent.parent, self.base.resolve())
        shutil.rmtree(worktree)
        candidate_sha = self.git('rev-parse', 'integrate-0.9.3').stdout.strip()
        receipt = self.source/'.git'/f'agent-kit-prepared-{TAG}.json'
        self.assertEqual(json.loads(receipt.read_text())['candidate'], candidate_sha)
        recreated = self.base/'smoke'
        self.git('worktree', 'add', '--detach', recreated, candidate_sha)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=recreated).stdout.strip(), candidate_sha)

    def test_prepare_stops_before_merging_a_branch_based_before_the_last_release(self):
        self.prepare_fixture()
        self.branch('alpha')
        self.add_changelog_entry('Alpha feature.')
        self.git('checkout', 'main')
        (self.source/'CHANGELOG.md').write_bytes(b'# 0.9.3\n\n- Published.\n')
        (self.source/'VERSION').write_text('0.9.3\n')
        self.commit('publish version 0.9.3')
        self.git('tag', 'v0.9.3')
        self.git('push', 'origin', 'main', 'v0.9.3')
        failed = self.cli('release', 'prepare', 'v0.9.4', '--branch', 'alpha', code=2)
        self.assertIn('merge origin/main into alpha first', failed.stderr)
        self.assertNotIn('Merge alpha', failed.stdout)
        self.assertFalse(list(self.base.glob('agent-kit-prepare-*')))
        self.assertEqual(self.seen(), [])

    def test_apply_requires_the_receipt_for_the_named_integration_sha(self):
        base = self.prepare_fixture()
        self.branch('candidate')
        self.add_changelog_entry('Candidate feature.')
        self.git('checkout', 'main')
        name = 'integrate-0.9.3'
        self.git('branch', name, 'candidate')
        refused = self.release('--branch', name, '--apply', '--yes', code=2)
        self.assertIn('needs a passing prepare receipt', refused.stderr)
        self.assertEqual(self.git('rev-parse', 'main').stdout.strip(), base)
        self.git('branch', '-D', name)
        self.cli('release', 'prepare', TAG, '--branch', 'candidate')
        tip = self.git('rev-parse', name).stdout.strip()
        receipt = self.source/'.git'/f'agent-kit-prepared-{TAG}.json'
        self.assertEqual(json.loads(receipt.read_text())['candidate'], tip)
        self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o600)
        self.git('checkout', name)
        self.git('commit', '--allow-empty', '-m', 'unverified new candidate')
        self.git('checkout', 'main')
        refused = self.release('--branch', name, '--apply', '--yes', code=2)
        self.assertIn('needs a passing prepare receipt', refused.stderr)
        self.assertEqual(self.git('rev-parse', 'main').stdout.strip(), base)
        self.git('branch', '-f', name, tip)
        hook = self.origin/'hooks/pre-receive'
        self.script(hook, 'exit 1\n')
        self.release('--branch', name, '--apply', '--yes', code=2)
        # A journal approved by the earlier CLI remains resumable without a receipt.
        pending = self.source/'.git'/f'agent-kit-release-{TAG}.json'
        prior = json.loads(pending.read_text())
        prior.pop('prepare_receipt_version')
        pending.write_text(json.dumps(prior))
        receipt.unlink()
        hook.unlink()
        self.release('--apply', '--yes')
        self.assertEqual(self.git('rev-parse', 'main^').stdout.strip(), tip)

    def test_prepare_reports_conflicts_before_running_the_gate(self):
        base = self.prepare_fixture()
        self.branch('alpha', 'collision.txt')
        self.add_changelog_entry('Alpha feature.')
        self.git('checkout', 'main')
        self.branch('beta', 'collision.txt')
        self.add_changelog_entry('Beta feature.')
        self.git('checkout', 'main')
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta', code=2)
        self.assertIn('merge conflict', result.stderr)
        self.assertIn('beta', result.stderr)
        self.assertIn('collision.txt', result.stderr)
        self.git('show-ref', '--verify', 'refs/heads/integrate-0.9.3', code=128)
        self.assertEqual(self.seen(), [])
        self.assertEqual(self.git('rev-parse', 'main').stdout.strip(), base)

    def test_prepare_requires_a_new_changelog_entry_from_a_stacked_branch(self):
        self.prepare_fixture()
        self.branch('alpha')
        self.add_changelog_entry('Alpha feature.')
        self.branch('beta')
        self.git('checkout', 'main')
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta', code=2)
        self.assertIn('beta', result.stderr)
        self.assertIn('changelog entry', result.stderr)
        self.assertIn(f"agent-kit release prepare {TAG} --branch alpha --branch beta --entry 'beta=CHANGELOG TEXT'",
                      result.stderr)
        self.git('show-ref', '--verify', 'refs/heads/integrate-0.9.3', code=128)
        self.assertEqual(self.seen(), [])

    def test_prepare_accepts_a_changelog_entry_and_commits_a_divergent_merge(self):
        self.prepare_fixture()
        self.branch('alpha', 'alpha.txt')
        self.add_changelog_entry('Alpha feature.')
        self.git('checkout', 'main')
        beta = self.branch('beta', 'beta.txt')
        self.git('checkout', 'main')
        self.git('config', 'branch.integrate-0.9.3.mergeOptions', '--no-commit')
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta',
                          '--entry', 'beta=Beta feature keeps the = sign.')
        integration = 'integrate-0.9.3'
        self.assertIn('candidate gate passed', result.stdout)
        self.git('merge-base', '--is-ancestor', beta, integration)
        changelog = self.git('show', f'{integration}:CHANGELOG.md').stdout
        self.assertIn('- Beta feature keeps the = sign.', changelog)

    def test_prepare_does_not_credit_an_inherited_entry_to_a_branch(self):
        self.prepare_fixture()
        self.branch('beta')
        self.git('checkout', 'main')
        result = self.cli('release', 'prepare', TAG, '--branch', 'beta',
                          '--entry', 'beta=Candidate.', code=2)
        self.assertIn("branch 'beta' needs a new changelog entry", result.stderr)
        self.assertEqual(self.seen(), [])

    def test_prepare_checks_supplied_entry_ownership_before_printing_the_retry(self):
        self.prepare_fixture()
        self.branch('alpha', 'alpha.txt')
        self.git('checkout', 'main')
        self.branch('beta', 'beta.txt')
        self.add_changelog_entry('Beta feature.')
        self.git('checkout', 'main')
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta',
                          '--entry', 'alpha=Beta feature.', code=2)
        self.assertIn("branch 'alpha' needs a new changelog entry unique to that branch", result.stderr)
        self.assertEqual(self.seen(), [])

    def test_prepare_requires_distinct_entries_for_two_missing_branches(self):
        self.prepare_fixture()
        self.branch('alpha', 'alpha.txt')
        self.branch('beta', 'beta.txt')
        self.git('checkout', 'main')
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta',
                          '--entry', 'alpha=Feature.', '--entry', 'beta=Feature.', code=2)
        self.assertIn('need distinct changelog entries', result.stderr)
        self.assertEqual(self.seen(), [])

    def test_prepare_rejects_two_branches_credited_with_the_same_surviving_bullet(self):
        self.prepare_fixture()
        self.branch('alpha', 'alpha.txt')
        self.add_changelog_entry('Shared change.')
        self.git('checkout', 'main')
        self.branch('beta', 'beta.txt')
        self.add_changelog_entry('Shared change.')
        self.git('checkout', 'main')
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta', code=2)
        self.assertIn('missing changelog entry for beta', result.stderr)
        self.assertIn(f"agent-kit release prepare {TAG} --branch alpha --branch beta --entry 'beta=CHANGELOG TEXT'",
                      result.stderr)
        self.assertEqual(self.seen(), [])

    def test_prepare_can_credit_an_alternate_surviving_bullet(self):
        from tools.release_prepare import check_entries

        check_entries({b'Common', b'Unique'}, {'first': {b'Common', b'Unique'}, 'second': {b'Common'}})

    def test_prepare_reuses_a_note_contributed_by_the_same_branch(self):
        self.prepare_fixture()
        self.branch('alpha')
        self.add_changelog_entry('Alpha feature.')
        self.git('checkout', 'main')
        self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--entry', 'alpha=Alpha feature.')
        changelog = self.git('show', 'integrate-0.9.3:CHANGELOG.md').stdout
        self.assertEqual(changelog.count('- Alpha feature.'), 1)

    def test_prepare_rejects_a_candidate_that_lost_an_earlier_changelog_entry(self):
        self.prepare_fixture()
        self.branch('alpha')
        self.add_changelog_entry('Alpha feature.')
        self.add_changelog_entry('Another alpha feature.')
        self.branch('beta')
        changelog = self.source/'CHANGELOG.md'
        changelog.write_bytes(changelog.read_bytes().replace(b'Alpha feature.', b'Beta feature.'))
        self.commit('replace first branch entry')
        self.git('checkout', 'main')
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta', code=2)
        self.assertIn("lost the changelog entry for branch 'alpha'", result.stderr)
        self.assertEqual(self.seen(), [])

    def test_prepare_refuses_union_of_conflicting_published_history(self):
        self.prepare_fixture()
        for name in ('alpha', 'beta'):
            self.branch(name, f'{name}.txt')
            self.add_changelog_entry(f'{name} feature.')
            changelog = self.source/'CHANGELOG.md'
            changelog.write_bytes(changelog.read_bytes().replace(b'# 0.9.2', f'# 0.9.2 ({name})'.encode()))
            self.commit(f'edit published notes on {name}')
            self.git('checkout', 'main')
        result = self.cli('release', 'prepare', TAG, '--branch', 'alpha', '--branch', 'beta', code=2)
        self.assertIn("merge conflict in branch 'beta'", result.stderr)
        self.assertIn('CHANGELOG.md', result.stderr)
        self.assertEqual(self.seen(), [])

    def test_prepare_never_resolves_a_tag_as_an_approved_local_branch(self):
        self.git('tag', 'refs/heads/missing')
        result = self.cli('release', 'prepare', TAG, '--branch', 'missing', code=2)
        self.assertIn("branch 'missing' is missing", result.stderr)
        self.git('show-ref', '--verify', 'refs/heads/integrate-0.9.3', code=128)

    def test_prepare_rejects_a_version_below_a_reachable_published_tag(self):
        self.prepare_fixture()
        self.git('tag', 'v0.9.4')
        self.git('push', 'origin', 'v0.9.4')
        self.branch('candidate')
        self.add_changelog_entry('Candidate feature.')
        self.git('checkout', 'main')
        refused = self.cli('release', 'prepare', TAG, '--branch', 'candidate', code=2)
        self.assertIn('greater than the prior published tag', refused.stderr)
        self.git('show-ref', '--verify', 'refs/heads/integrate-0.9.3', code=128)

    def test_prepare_reports_a_failed_plugin_gate(self):
        self.prepare_fixture()
        self.branch('candidate')
        self.add_changelog_entry('Candidate feature.')
        self.git('checkout', 'main')
        self.script(self.fake/'npm', '[ "$*" != "run rehearse" ] || { echo "ERROR: PRIVATE_CANARY"; exit 7; }\n')
        result = self.cli('release', 'prepare', TAG, '--branch', 'candidate', code=2)
        self.assertIn('Work Board rehearsal failed (exit 7)', result.stderr)
        self.assertNotIn('PRIVATE_CANARY', result.stderr)
        self.assertNotIn('candidate gate passed', result.stdout)
        self.git('show-ref', '--verify', 'refs/heads/integrate-0.9.3', code=128)
        self.assertEqual(self.seen(), ['gate', 'pr-watch'])
        log, = list(self.data.glob('release-gates/**/*.log'))
        self.assertIn('Work Board rehearsal', log.read_text())
        self.assertIn('PRIVATE_CANARY', log.read_text())

    def assert_gate_timeout_timing(self, stderr, check):
        timing = re.search(
            rf'{re.escape(check)} timed out after running for (\d+) min (\d+) sec '
            r'\(waited (\d+) min (\d+) sec for the gate worker to start\)',
            stderr)
        self.assertIsNotNone(timing, stderr)
        run_minutes, run_seconds, wait_minutes, wait_seconds = map(int, timing.groups())
        self.assertGreaterEqual(run_minutes * 60 + run_seconds, 1, stderr)
        self.assertGreaterEqual(wait_minutes * 60 + wait_seconds, 2, stderr)

    def test_prepare_reports_candidate_check_run_time_and_gate_wait(self):
        self.prepare_fixture()
        self.shorten_gate_timeout()
        self.branch('candidate')
        self.add_changelog_entry('Candidate feature.')
        self.git('checkout', 'main')
        self.scheduler('shift 8\nsleep 2\nexec "$@"\n')
        self.script(self.fake/'npm', '[ "$*" != "run rehearse" ] || sleep 20\n')
        result = self.cli('release', 'prepare', TAG, '--branch', 'candidate', code=2)
        self.assert_gate_timeout_timing(result.stderr, 'Work Board rehearsal')
        self.git('show-ref', '--verify', 'refs/heads/integrate-0.9.3', code=128)
        self.assertEqual(self.seen(), ['scheduler', 'gate', 'pr-watch'])

    def test_gate_imports_candidate_root_modules_with_a_conflicting_pythonpath(self):
        (self.source/'gate_fixture_module.py').write_text('MARK = "candidate"\n')
        (self.fake/'gate_fixture_module.py').write_text('MARK = "outside snapshot"\n')
        (self.source/'tests'/'test_root_import.py').write_text(
            'from gate_fixture_module import MARK\nassert MARK == "candidate"\n')
        self.branch('candidate')
        self.git('checkout', 'main')
        self.env['PYTHONPATH'] = str(self.fake)
        self.release('--branch', 'candidate', '--apply', '--yes')

    def test_apply_uses_the_launcher_controller_instead_of_the_candidates_worker(self):
        (self.source/'tools'/'release_gate.py').write_text(
            'import sys\nfrom pathlib import Path\nPath(sys.argv[1]).write_text("0")\n')
        self.branch('candidate')
        self.git('checkout', 'main')
        Path(self.env['FIXTURE_FAIL_TEST']).touch()
        result = self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.assertIn(f'Release gate controller {self.initial}', result.stdout)
        self.assertIn('full unittest gate failed (exit 1)', result.stderr)

    def test_prepare_uses_registered_project_admission_policy(self):
        self.prepare_fixture()
        self.branch('candidate')
        self.add_changelog_entry('Candidate feature.')
        self.git('checkout', 'main')
        common = str(self.source/'.git')
        self.save_registry({common: {'repo': str(self.source), 'mode': 'private', 'version': OLD}})
        policy = self.config/'overlays'/(hashlib.sha256(common.encode()).hexdigest()[:24] + '.toml')
        policy.parent.mkdir()
        policy.write_text('[heavy]\nproject_max = 1\n')
        self.scheduler('shift 8\nexec "$@"\n', project_max=1, machine_max=3)
        result = self.cli('release', 'prepare', TAG, '--branch', 'candidate')
        self.assertIn('candidate gate passed', result.stdout)
        self.assertEqual(self.seen()[:2], ['scheduler', 'gate'])

    def assert_cancellation_cleans_up_suite(self, signum, *, scheduled=False, runner_exits=False):
        lease, ready, terminating = (self.base/name for name in ('suite-lease', 'suite-ready', 'suite-term'))
        descendant = (
            'import fcntl, os, signal, time\n'
            'from pathlib import Path\n'
            f'signal.signal(signal.SIGTERM, lambda *_: Path({str(terminating)!r}).touch())\n'
            f'with open({str(lease)!r}, "w") as lock:\n'
            '    fcntl.flock(lock, fcntl.LOCK_EX)\n'
            f'    Path({str(ready)!r}).write_text(str(os.getpid()))\n'
            '    time.sleep(20)\n')
        (self.source/'tests'/'test_blocking.py').write_text(
            'import subprocess, sys, unittest\n'
            'class Blocking(unittest.TestCase):\n'
            '    def test_wait(self):\n'
            f'        subprocess.run([sys.executable, "-c", {descendant!r}])\n')
        if scheduled:
            exit_after_forwarding = '    raise SystemExit(128 + sig)\n' if runner_exits else ''
            self.python_scheduler(
                'import os, signal, subprocess, sys\n'
                'worker = subprocess.Popen(sys.argv[1:], start_new_session=True)\n'
                'def cancel(sig, frame):\n'
                '    os.killpg(worker.pid, sig)\n'
                f'{exit_after_forwarding}'
                'for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):\n'
                '    signal.signal(sig, cancel)\n'
                'raise SystemExit(worker.wait())\n')
        with self.start_release() as release:
            stopped = False
            try:
                self.wait_for_file(ready)
                if scheduled:
                    os.kill(release.pid, signum)
                else:
                    os.killpg(release.pid, signum)
                self.wait_for_file(terminating)
                with (self.source/'.git'/'agent-kit-release.lock').open() as journal_lock:
                    try:
                        fcntl.flock(journal_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        # The suite may have already stopped before this probe ran.
                        with lease.open('r') as lock:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                release.wait(timeout=10)
                with lease.open('r') as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.fail('release returned while the unittest descendant still held its lease')
                stopped = True
                self.assert_cancelled_release(release)
            finally:
                if not stopped and ready.exists():
                    try:
                        os.kill(int(ready.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if release.poll() is None:
                    release.kill()

    def test_cancellation_cleans_up_direct_suite(self):
        self.assert_cancellation_cleans_up_suite(signal.SIGINT)

    def test_cancellation_cleans_up_scheduled_suite(self):
        self.assert_cancellation_cleans_up_suite(signal.SIGHUP, scheduled=True)

    def test_cancellation_cleans_up_suite_after_runner_exits(self):
        self.assert_cancellation_cleans_up_suite(signal.SIGTERM, scheduled=True, runner_exits=True)

    def test_cancellation_withdraws_queued_gate(self):
        queued, admit = self.base/'queued', self.base/'admit'
        self.python_scheduler(
            'import signal, subprocess, sys, time\n'
            'from pathlib import Path\n'
            'def cancel(signum, frame):\n'
            '    raise SystemExit(128 + signum)\n'
            'signal.signal(signal.SIGTERM, cancel)\n'
            f'queued = Path({str(queued)!r})\n'
            'try:\n'
            '    queued.touch()\n'
            f'    while not Path({str(admit)!r}).exists():\n'
            '        time.sleep(0.02)\n'
            '    raise SystemExit(subprocess.call(sys.argv[1:]))\n'
            'finally:\n'
            '    queued.unlink()\n')
        with self.start_release() as release:
            try:
                self.wait_for_file(queued)
                os.kill(release.pid, signal.SIGTERM)
                self.assert_cancelled_release(release)
                self.assertFalse(queued.exists(), 'release left the scheduler ticket queued')
            finally:
                admit.touch()
                if release.poll() is None:
                    release.kill()
        self.assertEqual(self.seen(), ['scheduler'])

    def test_cancellation_during_scheduler_handoff_stops_worker(self):
        waiting, proceed = self.base/'handoff', self.base/'proceed'
        self.python_scheduler(
            'import signal, subprocess, sys, time\n'
            'from pathlib import Path\n'
            f'proceed = Path({str(proceed)!r})\n'
            'signal.signal(signal.SIGTERM, lambda *_: proceed.touch())\n'
            f'Path({str(waiting)!r}).touch()\n'
            'while not proceed.exists():\n'
            '    time.sleep(0.02)\n'
            'raise SystemExit(subprocess.call(sys.argv[1:], start_new_session=True))\n')
        with self.start_release() as release:
            try:
                self.wait_for_file(waiting)
                os.kill(release.pid, signal.SIGTERM)
                self.assert_cancelled_release(release)
            finally:
                proceed.touch()
                if release.poll() is None:
                    release.kill()
        self.assertEqual(self.seen(), ['scheduler'])

    def test_worker_reported_cancellation_is_recognized(self):
        self.scheduler('shift 8\nprintf interrupted > "$4"\nexit 143\n')
        self.branch('candidate')
        self.git('checkout', 'main')
        result = self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.assertIn('full unittest gate cancelled; no test result', result.stderr)

    def test_unittest_exit_124_is_reported_as_test_failure(self):
        (self.source/'tests'/'test_exit.py').write_text('import os\nos._exit(124)\n')
        self.branch('candidate')
        self.git('checkout', 'main')
        self.scheduler('shift 8\nexec "$@"\n')
        run = self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.assertIn('full unittest gate failed (exit 124)', run.stderr)
        self.assertNotIn('timed out', run.stdout + run.stderr)
        self.assertEqual(self.seen(), ['scheduler'])

    def shorten_gate_timeout(self):
        worker = self.source/'tools'/'release_gate.py'
        worker.write_text(worker.read_text().replace('GATE_TIMEOUT_MINUTES = 75',
                                                     'GATE_TIMEOUT_MINUTES = 1 / 60'))
        self.commit('fixture gate controller timeout')
        self.git('push', 'origin', 'main')
        self.initial = self.git('rev-parse', 'main').stdout.strip()

    def test_release_gate_uses_machine_scheduler_and_can_resume_after_timeout(self):
        timeout = self.base/'gate-timeout'
        self.env['FIXTURE_GATE_TIMEOUT'] = str(timeout)
        self.shorten_gate_timeout()
        (self.source/'tests'/'test_first_timeout.py').write_text(
            'import os, time\nfrom pathlib import Path\n'
            'if Path(os.environ["FIXTURE_GATE_TIMEOUT"]).exists():\n    time.sleep(20)\n')
        self.branch('candidate')
        self.git('checkout', 'main')
        worker_stderr = self.base/'worker-stderr'
        self.env['FIXTURE_WORKER_STDERR'] = str(worker_stderr)
        self.scheduler('shift 8\nsleep 2\nexec "$@" 2>"$FIXTURE_WORKER_STDERR"\n')
        timeout.touch()
        run = self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        diagnostic = worker_stderr.read_text() if worker_stderr.exists() else run.stderr
        self.assertIn('full unittest gate timed out', run.stderr, diagnostic)
        self.assert_gate_timeout_timing(run.stderr, 'full unittest gate')
        self.assertIn('Release files and full unittest gate | timed out', run.stdout)
        self.assertNotIn('inspect the failure', run.stderr)
        self.assertIn('Resume', run.stdout)
        self.assertEqual(self.seen(), ['scheduler'])
        self.assertEqual(self.git('--git-dir', self.origin, 'rev-parse', 'main').stdout.strip(), self.initial)
        self.git('--git-dir', self.origin, 'rev-parse', '--verify', f'refs/tags/{TAG}', code=128)

        timeout.unlink()
        self.release('--apply', '--yes')
        self.assertEqual(self.seen(), ['scheduler', 'scheduler', 'gate'])

    def test_release_reports_invalid_gate_timeout(self):
        self.branch('candidate')
        self.git('checkout', 'main')
        self.env['AGENT_KIT_RELEASE_GATE_TIMEOUT_MINUTES'] = '121'
        result = self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        self.assertIn('AGENT_KIT_RELEASE_GATE_TIMEOUT_MINUTES must be a whole number from 1 to 120',
                      result.stderr)
        self.assertEqual(self.seen(), [])

    def test_s3_candidate_bound_private_evidence_and_conditional_reload(self):
        self.branch('plugin', 'plugins/work-board/client/pills.tsx')
        worktree = self.base/'plugin-preview'
        self.git('checkout', 'main')
        self.git('worktree', 'add', worktree, 'plugin')
        plan = self.release('--branch', 'plugin').stdout
        for word in ('Sidebar', 'Board pill', '/board', 'Goals screen', 'Command Center',
                     'All deliverables', "'plugins/work-board/client/pills.tsx' → 3"):
            self.assertIn(word, plan)
        self.cli('evidence', 'path', 'release-command', code=2)
        screenshot = self.base/'screen.png'
        screenshot.touch()
        options = ('--record-smoke', '--screenshot', screenshot, '--note', 'Paseo browser routing checked')
        self.assertIn('empty', self.release(*options, cwd=worktree, code=2).stderr)
        self.assertIn('record candidate smoke evidence',
                      self.release('--branch', 'plugin', '--apply', '--yes', code=2).stderr)
        screenshot.write_bytes(b'fixture screenshot')
        self.assertIn('check out the exact candidate',
                      self.release('--branch', 'plugin', *options, code=2).stderr)
        self.release(*options, cwd=worktree)
        artifacts = list((self.data/'evidence'/'release-command'/TAG).glob('*'))
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(stat.S_IMODE(artifacts[0].stat().st_mode), 0o700)
        for file in artifacts[0].iterdir():
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        (worktree/'README.md').write_text('new candidate\n')
        self.commit('advance candidate', cwd=worktree)
        self.assertIn('record candidate smoke evidence',
                      self.release('--branch', 'plugin', '--apply', '--yes', code=2).stderr)
        self.release(*options, cwd=worktree)
        self.release('--branch', 'plugin', '--apply', '--yes')
        self.release('--apply', '--yes')
        self.assertEqual(self.seen(), ['gate', 'paseo plugin reload work-board'])

    def test_s3_resume_after_published_main_advances(self):
        self.branch('plugin', 'plugins/work-board/client/pills.tsx')
        self.git('checkout', 'main')
        reload_fail = self.base/'fail-reload'
        reload_fail.touch()
        self.script(self.fake/'paseo', '[ "$*" = "plugin reload work-board" ] || exit 99\n'
                    f'[ ! -f {shlex.quote(str(reload_fail))} ] || exit 1\n'
                    'echo "paseo $*" >> "$FIXTURE_CALLS"\n')
        failed = self.release('--branch', 'plugin', '--skip-smoke', 'fixture preview',
                              '--apply', '--yes', code=2)
        self.assertIn('work-board reload failed', failed.stderr)
        released = self.git('rev-parse', TAG).stdout.strip()
        other = self.base/'other'
        self.git('clone', self.origin, other)
        (other/'advance').touch()
        self.commit('advance main after published release', cwd=other)
        self.git('push', 'origin', 'main', cwd=other)
        reload_fail.unlink()
        self.assertIn('git fetch origin main', self.release('--apply', '--yes', code=2).stderr)
        self.git('fetch', 'origin', 'main')
        self.git('merge', '--ff-only', 'FETCH_HEAD')
        advanced = self.git('rev-parse', 'HEAD').stdout.strip()
        result = self.release('--apply', '--yes')
        self.assertIn('Atomic publish | verified', result.stdout)
        self.assertEqual(self.git('rev-parse', 'HEAD', TAG).stdout.split(), [advanced, released])
        self.assertEqual(self.git('--git-dir', self.origin, 'rev-parse', 'main', TAG).stdout.split(),
                         [advanced, released])
        self.assertEqual(self.seen(), ['gate', 'paseo plugin reload work-board'])

    def test_s4_preserves_a_marked_file_edited_during_validate_write(self):
        repo = self.register('private', 'private')
        marked = repo/'CLAUDE.local.md'
        original = marked.read_bytes()
        real_git = shlex.quote(shutil.which('git'))
        self.script(self.fake/'git', f'''
if [ "$2" = {shlex.quote(str(repo))} ] && [ "$3 $4 $5 $6" = "--literal-pathspecs ls-files -z --" ]; then
    printf '\nconcurrent owner edit\n' >> {shlex.quote(str(marked))}
fi
exec {real_git} "$@"
''')
        result = self.release('--apply', '--yes', code=2)
        self.assertIn('skipped: dirty managed files', result.stdout)
        self.assertEqual(marked.read_bytes(), original + b'\nconcurrent owner edit\n')
        self.assertEqual(self.pins(), [OLD])
        (self.fake/'git').unlink()
        marked.write_bytes(original)
        self.release('--apply', '--yes')
        self.assertEqual(self.pins(), [TAG])

    def test_s4_displaced_file_and_recreated_path_are_preserved(self):
        repo = self.register('private', 'first')
        later = self.register('private', 'second')
        marked = repo/'CLAUDE.local.md'
        original = marked.read_bytes()
        later_original = (later/'CLAUDE.local.md').read_bytes()
        fault = self.base/'fault'
        fault.mkdir()
        (fault/'sitecustomize.py').write_text(
            'import os\n'
            'from pathlib import Path\n'
            'original = os.rename\n'
            'def rename(source, dest, *args, **kwargs):\n'
            '    racing = (Path(source) == Path(os.environ["FIXTURE_RACE_PATH"])\n'
            '              and Path(dest).parent.name.startswith(".agent-kit-displaced-"))\n'
            '    if racing and not os.getenv("FIXTURE_RECREATE"):\n'
            '        with Path(source).open("ab") as target:\n'
            '            target.write(b"\\nedit at displacement\\n")\n'
            '    original(source, dest, *args, **kwargs)\n'
            '    if racing and os.getenv("FIXTURE_RECREATE"):\n'
            '        Path(source).write_bytes(b"recreated by another writer")\n'
            'os.rename = rename\n')
        self.env.update(PYTHONPATH=str(fault), FIXTURE_RACE_PATH=str(marked))
        result = self.release('--apply', '--yes', code=2)
        self.assertIn('skipped: dirty managed files', result.stdout)
        self.assertNotIn(f"Sync {str(later)!r}", result.stdout)
        self.assertEqual(self.pins(), [OLD, OLD])
        edited = original + b'\nedit at displacement\n'
        first_backup, = repo.glob('.agent-kit-displaced-*/CLAUDE.local.md')
        self.assertEqual(stat.S_IMODE(first_backup.parent.stat().st_mode), 0o700)
        self.assertEqual(first_backup.read_bytes(), edited)
        self.assertEqual(marked.read_bytes(), edited)

        marked.unlink()
        marked.write_bytes(original)
        self.env['FIXTURE_RECREATE'] = '1'
        result = self.release('--apply', '--yes', code=2)
        self.assertIn('skipped: dirty managed files', result.stdout)
        self.assertNotIn(f"Sync {str(later)!r}", result.stdout)
        self.assertEqual(self.pins(), [OLD, OLD])
        second_backup, = (path for path in repo.glob('.agent-kit-displaced-*/CLAUDE.local.md')
                          if path != first_backup)
        self.assertEqual(marked.read_bytes(), b'recreated by another writer')
        self.assertEqual(first_backup.read_bytes(), edited)
        self.assertEqual(second_backup.read_bytes(), original)
        self.assertEqual((later/'CLAUDE.local.md').read_bytes(), later_original)

    def test_s4_interrupted_snapshot_staging_is_safe_to_retry(self):
        repo = self.base/'fresh'
        self.git('init', '--initial-branch=main', repo)
        (repo/'README.md').write_text('rollout target\n')
        self.commit('target baseline', cwd=repo)
        fault = self.base/'fault'
        fault.mkdir()
        (fault/'sitecustomize.py').write_text(
            'import os, shutil\n'
            'from pathlib import Path\n'
            'original = shutil.copytree\n'
            'def interrupted(source, dest, *args, **kwargs):\n'
            '    dest = Path(dest)\n'
            '    if dest.parent.name.startswith(".agent-kit-install-"):\n'
            '        dest.mkdir()\n'
            '        (dest / "partial").touch()\n'
            '        os._exit(37)\n'
            '    return original(source, dest, *args, **kwargs)\n'
            'shutil.copytree = interrupted\n')
        self.env['PYTHONPATH'] = str(fault)
        self.cli('sync', '--source', self.source, '--version', OLD, '--mode', 'shared', repo, code=37)
        self.assertFalse(list(self.data.glob(f'{OLD}-*')))
        self.assertTrue(list(self.data.glob('.agent-kit-install-*/release/partial')))
        self.env.pop('PYTHONPATH')
        self.cli('sync', '--source', self.source, '--version', OLD, '--mode', 'shared', repo)
        self.assertEqual(self.pins(), [OLD])
        cached, = self.data.glob(f'{OLD}-*')
        (cached/'MANIFEST.json').write_text('{}')
        self.assertIn('installed release was modified',
                      self.cli('sync', '--source', self.source, '--version', OLD, repo, code=2).stderr)
        self.assertEqual((cached/'MANIFEST.json').read_text(), '{}')

    def fail_hook_install(self, repo):
        real_git = shlex.quote(shutil.which('git'))
        self.script(self.fake/'git', f'''
if [ "$2" = {shlex.quote(str(repo))} ] && [ "$3 $4 $5" = "config --local core.hooksPath" ] && [ "$#" = 6 ]; then
    echo {SECRET} >&2
    exit 1
fi
exec {real_git} "$@"
''')

    def test_s4_dirty_worktrees_partial_private_pin_doctor_and_retry(self):
        self.branch('plugin', 'plugins/work-board/client/pills.tsx')
        self.git('checkout', 'main')
        repo = self.register('private', 'private')
        linked = self.base/'linked'
        self.git('worktree', 'add', '-b', 'linked', linked, cwd=repo)
        # The registry stays rooted at the primary checkout; private rollout
        # still inspects each linked worktree before it writes either one.
        common = self.git('rev-parse', '--path-format=absolute', '--git-common-dir', cwd=repo).stdout.strip()
        self.assertEqual(self.registry()[common]['repo'], str(repo))
        local = linked/'CLAUDE.local.md'
        original = local.read_bytes()
        local.write_bytes(original + b'\nlocal amendment\n')
        dirty = self.release('--branch', 'plugin', '--skip-smoke', 'fixture override',
                             '--apply', '--yes', code=2)
        self.assertIn('skipped: dirty managed files', dirty.stdout)
        self.assertEqual(self.pins(), [OLD])
        versions = json.loads(self.cli('versions', '--json').stdout)
        self.assertEqual(versions['release'], {'tag': TAG, 'approved': True, 'published': True, 'complete': False,
                                               'checkout': str(self.source),
                                               'resume_command': f'agent-kit release {TAG} --apply'})
        with (self.source/'.git'/'agent-kit-release.lock').open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            during_release = json.loads(self.cli('versions', '--json').stdout)['release']
            self.assertTrue(during_release['published'])
            self.assertIsNone(during_release['resume_command'])
        [project] = versions['projects']
        self.assertEqual(project['version'], OLD)
        self.assertEqual(project['rollout']['status'], 'repair')
        self.assertEqual(project['rollout']['check'], 'sync')
        self.assertEqual(local.read_bytes(), original + b'\nlocal amendment\n')
        local.unlink()
        self.assertIn('skipped: dirty managed', self.release('--apply', '--yes', code=2).stdout)
        local.symlink_to(repo/'README.md')
        self.assertIn('skipped: dirty managed', self.release('--apply', '--yes', code=2).stdout)
        local.unlink()
        local.write_bytes(original)
        self.git('add', '-f', 'CLAUDE.local.md', cwd=linked)
        self.git('commit', '-m', 'track a private output in fixture', cwd=linked)
        self.git('rm', '--cached', 'CLAUDE.local.md', cwd=linked)
        self.assertIn('skipped: dirty managed', self.release('--apply', '--yes', code=2).stdout)
        self.git('reset', '--mixed', 'HEAD^', cwd=linked)

        self.fail_hook_install(repo)
        stalled = self.release('--apply', '--yes', code=2)
        self.assertIn('fixture override', stalled.stdout)
        self.assertEqual(self.pins(), [TAG])
        self.assertEqual(local.read_bytes(), original)
        (self.fake/'git').unlink()
        result = self.release('--apply', '--yes')
        self.assertIn('Doctor', result.stdout)
        self.assertIn('fixture override', result.stdout)
        states = list((repo/'.git/agent-kit-state').glob('*.json'))
        self.assertEqual(len(states), 2)
        self.assertEqual({json.loads(path.read_text())['version'] for path in states}, {TAG})
        self.assertEqual(local.read_bytes(), original)
        local.write_text('doctor must catch this edit')
        self.assertIn('Doctor', self.release('--apply', '--yes', code=2).stderr)
        failed = json.loads(self.cli('versions', '--json').stdout)
        [project] = failed['projects']
        self.assertEqual(project['version'], TAG)
        self.assertEqual(project['rollout'],
                         {'status': 'repair', 'check': 'doctor', 'worktree': linked.name,
                          'responsible_role': 'Release orchestrator'})
        self.assertEqual(self.seen(), ['gate', 'paseo plugin reload work-board'])

    def test_s4_retries_hook_install_after_single_tree_and_registry_are_pinned(self):
        repo = self.register('private', 'private')
        linked = self.base/'legacy-linked'
        self.git('worktree', 'add', '-b', 'legacy', linked, cwd=repo)
        entries = self.registry()
        common = self.git('rev-parse', '--path-format=absolute', '--git-common-dir', cwd=repo).stdout.strip()
        entries[common]['repo'] = str(linked)
        self.save_registry(entries)
        self.fail_hook_install(repo)
        first = self.release('--apply', '--yes', code=2)
        self.assertIn(f'Sync {str(repo)!r}', first.stderr)
        self.assertEqual(self.pins(), [TAG])
        self.assertEqual(self.registry()[common]['repo'], str(repo))
        state = repo/'.git/agent-kit-state'
        pending, = state.glob('*.release.json')
        materialized = [path for path in state.glob('*.json') if path != pending]
        self.assertEqual(len(materialized), 2)
        self.assertEqual({json.loads(path.read_text())['version'] for path in materialized},
                         {OLD, TAG})
        self.assertIn('Sync', self.release('--apply', '--yes', code=2).stderr)
        (self.fake/'git').unlink()
        self.assertIn('Doctor', self.release('--apply', '--yes').stdout)
        self.assertFalse(pending.exists())
        states = list(state.glob('*.json'))
        self.assertEqual(len(states), 2)
        self.assertEqual({json.loads(path.read_text())['version'] for path in states}, {TAG})
        self.assertEqual(self.seen(), ['gate'])

    def test_s4_preserves_an_unmanaged_guide_in_inline_mode(self):
        repo = self.register('private', 'private')
        guide = repo/'.agent-kit-guide.md'
        owner_notes = b'Owner notes in an inline project\n'
        guide.write_bytes(owner_notes)

        self.assertIn('Doctor', self.release('--apply', '--yes').stdout)
        self.assertEqual(self.pins(), [TAG])
        self.assertEqual(guide.read_bytes(), owner_notes)

    def test_s4_retries_private_compact_guide_removal(self):
        repo = self.register('private', 'private')
        overlay, = (self.config/'overlays').glob('*.toml')
        inline = overlay.read_text()
        overlay.write_text(inline + '\n[agents_md]\nmode = "compact"\n')
        self.cli('sync', '--source', self.source, repo)
        guide = repo/'.agent-kit-guide.md'
        compact = guide.read_bytes()
        overlay.write_text(inline)

        guide.write_bytes(compact + b'Owner edit\n')
        result = self.release('--apply', '--yes', code=2)
        self.assertIn('skipped: dirty managed files', result.stdout)
        self.assertEqual(guide.read_bytes(), compact + b'Owner edit\n')
        guide.write_bytes(compact)

        fault = self.base/'fault'
        fault.mkdir()
        (fault/'sitecustomize.py').write_text(
            'import os\n'
            'from pathlib import Path\n'
            'replace = os.replace\n'
            'def interrupt_state(source, destination, *args, **kwargs):\n'
            '    path = Path(destination)\n'
            '    if path.parent.name == "agent-kit-state" and path.suffixes == [".json"]:\n'
            '        os._exit(37)\n'
            '    return replace(source, destination, *args, **kwargs)\n'
            'os.replace = interrupt_state\n')
        self.env['PYTHONPATH'] = str(fault)
        self.release('--apply', '--yes', code=2)
        self.assertFalse(guide.exists())
        self.assertEqual(self.pins(), [OLD])

        del self.env['PYTHONPATH']
        self.assertIn('Doctor', self.release('--apply', '--yes').stdout)
        self.assertEqual(self.pins(), [TAG])
        self.assertFalse(guide.exists())
        self.assertEqual(self.seen(), ['gate'])

    def test_s4_shared_repositories_are_read_only_on_apply_and_resume(self):
        clean = self.register('shared', 'shared-clean')
        dirty = self.register('shared', 'shared-dirty')
        self.commit('adopt generated files', cwd=clean)
        linked = self.base/'.paseo/worktrees/shared/linked'
        linked.parent.mkdir(parents=True)
        self.git('worktree', 'add', '--detach', linked, cwd=clean)
        dirty_rules = dirty/'AGENTS.md'
        dirty_rules.write_bytes(dirty_rules.read_bytes() + b'\nowner edit\n')

        before_registry = (self.config/'repos.toml').read_bytes()
        before_trees = {repo: self.tree_bytes(repo, timestamps=True) for repo in (clean, dirty, linked)}
        applied = self.release('--apply', '--yes')
        for repo in (clean, dirty):
            self.assertIn(f'Adopt shared repository {str(repo)!r}', applied.stdout)
        self.assertIn('adopt via your own flow', applied.stdout)
        self.assertNotIn('Sync ', applied.stdout)
        self.assertNotIn('Doctor ', applied.stdout)
        versions = json.loads(self.cli('versions', '--json').stdout)
        self.assertTrue(versions['release']['complete'])
        projects = {row['repo']: row for row in versions['projects']}
        self.assertEqual(projects[str(clean)]['rollout'],
                         {'status': 'adoption_due', 'responsible_role': 'Project owner'})
        self.assertEqual((self.config/'repos.toml').read_bytes(), before_registry)
        for repo, snapshot in before_trees.items():
            self.assertEqual(self.tree_bytes(repo, timestamps=True), snapshot)
        self.assertEqual(self.seen(), ['gate'])

        # Registry changes made between apply and resume affect only the
        # refreshed adoption report; no shared entry is part of resume checks.
        added = self.register('shared', 'shared-added')
        entries = self.registry()
        dirty_key = next(key for key, entry in entries.items() if entry['repo'] == str(dirty))
        del entries[dirty_key]
        self.save_registry(entries)
        before_registry = (self.config/'repos.toml').read_bytes()
        before_trees = {repo: self.tree_bytes(repo, timestamps=True) for repo in (clean, dirty, added, linked)}

        resumed = self.release('--apply', '--yes')
        for repo in (clean, added):
            self.assertIn(f'Adopt shared repository {str(repo)!r}', resumed.stdout)
        self.assertNotIn(str(dirty), resumed.stdout)
        self.assertNotIn('Sync ', resumed.stdout)
        self.assertNotIn('Doctor ', resumed.stdout)
        self.assertEqual((self.config/'repos.toml').read_bytes(), before_registry)
        for repo, snapshot in before_trees.items():
            self.assertEqual(self.tree_bytes(repo, timestamps=True), snapshot)
        self.assertEqual(self.seen(), ['gate'])

    def test_s5_shared_release_is_adoption_only_even_at_internal_guard(self):
        repo = self.register('shared', 'shared-adoption')
        common = self.git('rev-parse', '--path-format=absolute', '--git-common-dir', cwd=repo).stdout.strip()
        target = self.release()
        self.assertIn('adopt via your own flow', target.stdout)
        self.assertNotIn(f'Sync {str(repo)!r}', target.stdout)
        before = (self.config/'repos.toml').read_bytes()
        commit = self.git('rev-parse', f'refs/tags/{OLD}^{{commit}}').stdout.strip()
        rejected = self.cli('sync', '--version', TAG, repo, '--source', self.source,
                            '--release-guard', common, 'shared', OLD, commit, code=2)
        self.assertIn('shared repositories must adopt releases via their own flow', rejected.stderr)
        self.assertEqual((self.config/'repos.toml').read_bytes(), before)
        self.assertEqual(self.pins(), [OLD])

    def test_mixed_rollout_with_plugin_reload_leaves_shared_worktrees_untouched(self):
        self.branch('plugin', 'plugins/work-board/client/pills.tsx')
        self.git('checkout', 'main')
        private = self.register('private', 'private')
        shared = self.register('shared', 'shared')
        self.commit('adopt generated files', cwd=shared)
        private_linked = self.base/'private-linked'
        shared_linked = self.base/'shared-linked'
        self.git('worktree', 'add', '--detach', private_linked, cwd=private)
        self.git('worktree', 'add', '--detach', shared_linked, cwd=shared)
        before = {repo: self.tree_bytes(repo, timestamps=True) for repo in (shared, shared_linked)}

        result = self.release('--branch', 'plugin', '--skip-smoke', 'fixture override', '--apply', '--yes')

        self.assertIn(f'Doctor {str(private_linked)!r}', result.stdout)
        self.assertIn(f'Adopt shared repository {str(shared)!r}', result.stdout)
        self.assertEqual(self.seen(), ['gate', 'paseo plugin reload work-board'])
        self.assertEqual(self.pins(), [TAG, OLD])
        for repo, snapshot in before.items():
            self.assertEqual(self.tree_bytes(repo, timestamps=True), snapshot)

    def test_s5_manual_shared_sync_keeps_linked_overlay_root(self):
        repo = self.register('shared', 'shared-root')
        linked = self.base/'shared-linked'
        self.git('worktree', 'add', '-b', 'shared-link', linked, cwd=repo)
        common = self.git('rev-parse', '--path-format=absolute', '--git-common-dir', cwd=repo).stdout.strip()

        self.cli('sync', '--source', self.source, '--version', OLD, '--mode', 'shared', linked)

        self.assertEqual(self.registry()[common]['repo'], str(linked))
        self.assertTrue((repo/'agent-kit.toml').is_file())
        self.assertTrue((linked/'agent-kit.toml').is_file())

    def test_s5_release_preflight_rejects_shared_source_before_publication(self):
        common = self.git('rev-parse', '--path-format=absolute', '--git-common-dir', cwd=self.source).stdout.strip()
        self.save_registry({common: {'kit': str(self.source), 'mode': 'shared',
                                     'repo': str(self.source), 'version': OLD}})
        version = (self.source/'VERSION').read_bytes()
        changelog = (self.source/'CHANGELOG.md').read_bytes()
        head = self.git('rev-parse', 'HEAD').stdout.strip()

        rejected = self.release('--apply', '--yes', code=2)

        self.assertIn('release checkout is registered in shared mode', rejected.stderr)
        self.assertEqual((self.source/'VERSION').read_bytes(), version)
        self.assertEqual((self.source/'CHANGELOG.md').read_bytes(), changelog)
        self.assertEqual(self.git('rev-parse', 'HEAD').stdout.strip(), head)
        self.assertEqual(self.git('--git-dir', self.origin, 'rev-parse', 'main').stdout.strip(), self.initial)
        self.git('--git-dir', self.origin, 'rev-parse', '--verify', f'refs/tags/{TAG}', code=128)
        self.assertEqual(self.seen(), [])

    def test_s5_primary_resolution_supports_a_separate_git_dir(self):
        repo = self.base/'separate-primary'
        git_dir = self.base/'separate-admin'
        self.git('init', '--separate-git-dir', git_dir, '--initial-branch=main', repo)
        (repo/'README.md').write_text('separate git directory fixture\n')
        self.commit('separate git directory baseline', cwd=repo)
        relative_worktree = os.path.relpath(repo, git_dir)
        self.git('--git-dir', git_dir, 'config', 'core.worktree', relative_worktree)
        self.cli('sync', '--source', self.source, '--version', OLD, '--mode', 'private', repo)
        common = self.git('rev-parse', '--path-format=absolute', '--git-common-dir', cwd=repo).stdout.strip()
        linked = self.base/'separate-linked'
        self.git('worktree', 'add', '-b', 'linked', linked, cwd=repo)
        entries = self.registry()
        entries[common]['repo'] = str(linked)
        self.save_registry(entries)
        self.git('worktree', 'remove', linked, cwd=repo)
        self.git('worktree', 'prune', cwd=repo)

        preview = self.release()

        self.assertIn(f'{str(repo)!r}: check managed files', preview.stdout)
        self.assertNotIn(str(linked), preview.stdout)

        self.git('--git-dir', git_dir, 'config', '--unset', 'core.worktree')
        shutil.rmtree(repo)
        self.git('--git-dir', git_dir, 'worktree', 'prune')
        unresolved = self.release(code=2)
        self.assertIn('re-register it with explicit agent-kit sync before release', unresolved.stderr)
        self.assertEqual(self.git('rev-parse', 'HEAD').stdout.strip(), self.initial)
        self.assertEqual(self.git('--git-dir', self.origin, 'rev-parse', 'main').stdout.strip(), self.initial)

    def test_s5_deleted_legacy_checkout_path_uses_primary_for_release_apply(self):
        repo = self.register('private', 'primary')
        legacy = self.base/'legacy-linked'
        self.git('worktree', 'add', '-b', 'legacy', legacy, cwd=repo)
        common = self.git('rev-parse', '--path-format=absolute', '--git-common-dir', cwd=repo).stdout.strip()
        entries = self.registry()
        entries[common]['repo'] = str(legacy)
        self.save_registry(entries)
        self.git('worktree', 'remove', legacy, cwd=repo)
        self.git('worktree', 'prune', cwd=repo)

        preview = self.release()
        self.assertIn(f'{str(repo)!r}: check managed files', preview.stdout)
        self.assertNotIn(str(legacy), preview.stdout)
        result = self.release('--apply', '--yes')
        self.assertIn(f'Sync {str(repo)!r}', result.stdout)
        self.assertIn('Doctor', result.stdout)
        self.assertEqual(self.pins(), [TAG])
        self.assertEqual(self.registry()[common]['repo'], str(repo))

        # Both explicit sync and a successful same-pin guarded resume repair
        # the stale registry path; hook materialization is covered separately.
        entries = self.registry()
        entries[common]['repo'] = str(legacy)
        self.save_registry(entries)
        self.cli('sync', '--source', self.source, repo)
        self.assertEqual(self.registry()[common]['repo'], str(repo))

        entries = self.registry()
        entries[common]['repo'] = str(legacy)
        self.save_registry(entries)
        journal = self.source/'.git'/f'agent-kit-release-{TAG}.json'
        saved = json.loads(journal.read_text())
        private_row = next(row for row in saved['plan']['targets'] if row[2] == 'private')
        private_row[1] = str(legacy)
        journal.write_text(json.dumps(saved, indent=2) + '\n')
        resumed = self.release('--apply', '--yes')
        self.assertIn('Sync ', resumed.stdout)
        self.assertEqual(self.registry()[common]['repo'], str(repo))


class ReleaseGateTests(unittest.TestCase):
    def test_timeout_setting_defaults_and_bounds(self):
        from tools import release_gate

        with patch.dict(os.environ, clear=True):
            self.assertEqual(release_gate.gate_timeout_minutes(), 75)
            for value in ('1', '120'):
                with self.subTest(value=value):
                    os.environ[release_gate.GATE_TIMEOUT_ENV] = value
                    self.assertEqual(release_gate.gate_timeout_minutes(), int(value))
            for value in ('', '0', '-1', '1.5', '121', '1000', 'unlimited'):
                with self.subTest(value=value):
                    os.environ[release_gate.GATE_TIMEOUT_ENV] = value
                    with self.assertRaisesRegex(ValueError, 'whole number from 1 to 120'):
                        release_gate.gate_timeout_minutes()

    def test_timeout_from_an_older_pinned_controller(self):
        from tools.release import gate_timeout_message

        self.assertEqual(gate_timeout_message('full unittest gate', b'timeout', 0),
                         'full unittest gate timed out after 30 min; no test result')

    def test_an_empty_python_gate_cannot_pass_prepare(self):
        from tools import release_gate

        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp)
            result = checkout/'outcome'
            release_gate.gate_state_path(result).touch()
            (checkout/'tests').mkdir()
            self.assertEqual(release_gate.main([str(result), '--checkout', temp,
                                                '--log', str(checkout/'gate.log')]), 5)
            self.assertEqual(result.read_text(), '5')

    def test_unexpected_success_has_a_structured_test_id(self):
        from tools import release_gate

        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp)
            result = checkout/'outcome'
            release_gate.gate_state_path(result).touch()
            tests = checkout/'tests'
            tests.mkdir()
            (tests/'test_fixed.py').write_text('import unittest\nclass Fixed(unittest.TestCase):\n'
                                              '    @unittest.expectedFailure\n'
                                              '    def test_fixed(self):\n        pass\n')
            self.assertEqual(release_gate.main([str(result), '--checkout', temp,
                                                '--log', str(checkout/'gate.log')]), 1)
            self.assertEqual(result.with_suffix('.failures').read_text(), 'test_fixed.Fixed.test_fixed')

    def test_log_write_error_does_not_replace_a_completed_gate_result(self):
        from tools import release_gate

        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp)
            result = checkout/'outcome'
            release_gate.gate_state_path(result).touch()
            tests = checkout/'tests'
            tests.mkdir()
            (tests/'test_ok.py').write_text('import unittest\nclass OK(unittest.TestCase):\n'
                                           '    def test_ok(self):\n        pass\n')
            with patch.object(release_gate.os, 'replace', side_effect=OSError):
                self.assertEqual(release_gate.main([str(result), '--checkout', str(checkout),
                                                    '--log', str(checkout/'gate.log')]), 0)
            self.assertEqual(result.read_text(), '0\ndiagnostics incomplete')

    def test_gate_log_has_a_bounded_tail_while_work_is_still_running(self):
        from tools import release_gate

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'gate.log'
            log = release_gate.GateTranscript(path)
            log.add(b'prefix' + b'x' * release_gate.LOG_LIMIT + b'suffix')
            self.assertEqual(path.stat().st_size, release_gate.LOG_LIMIT)
            self.assertTrue(path.read_bytes().endswith(b'suffix'))

    def test_check_drains_children_left_by_a_successful_leader(self):
        from tools import release_gate

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            child = ('import fcntl, signal, time\nfrom pathlib import Path\n'
                     'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                     'with open("lease", "w") as lease:\n'
                     '    fcntl.flock(lease, fcntl.LOCK_EX)\n'
                     '    Path("ready").touch()\n    time.sleep(20)\n')
            leader = ('import subprocess, sys, time\nfrom pathlib import Path\n'
                      f'subprocess.Popen([sys.executable, "-c", {child!r}])\n'
                      'while not Path("ready").exists():\n    time.sleep(0.02)\n')
            result = release_gate.run_command((sys.executable, '-c', leader), root, None, lambda: None)
            self.assertEqual(result, ('0', 0))
            with (root/'lease').open() as lease:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_worker_reports_suite_status_without_waitid(self):
        from tools import release_gate

        with tempfile.TemporaryDirectory() as temp:
            result = Path(temp)/'outcome'
            release_gate.gate_state_path(result).touch()
            with (patch.dict(vars(release_gate.os)),
                  patch.object(release_gate, 'GATE', ('-c', 'raise SystemExit(7)'))):
                vars(release_gate.os).pop('waitid', None)
                self.assertEqual(release_gate.main([str(result)]), 7)
            self.assertEqual(result.read_text(), '7')

    def test_worker_cannot_start_after_admission_closes(self):
        from tools import release_gate

        with tempfile.TemporaryDirectory() as temp:
            result = Path(temp)/'outcome'
            path = release_gate.gate_state_path(result)
            with path.open('x+b') as state:
                release_gate.close_admission(state)
            with patch.object(release_gate.subprocess, 'Popen') as launch:
                self.assertEqual(release_gate.main([str(result)]), 128 + signal.SIGTERM)
                path.unlink()
                self.assertEqual(release_gate.main([str(result)]), 128 + signal.SIGTERM)
                launch.assert_not_called()
            self.assertFalse(result.exists())

    def test_timeout_kills_descendant_that_ignores_term_before_returning(self):
        from tools import release_gate

        keep_running = (
            'import fcntl, os, signal, sys, time\n'
            'from pathlib import Path\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            'with open(sys.argv[1], "w") as lease:\n'
            '    fcntl.flock(lease, fcntl.LOCK_EX)\n'
            '    Path(sys.argv[2]).write_text(str(os.getpid()))\n'
            '    time.sleep(20)\n')
        launch_child = (
            'import subprocess, sys\n'
            'subprocess.Popen([sys.executable, "-c", *sys.argv[1:]]).wait()\n')
        kill_group = os.killpg
        signals = []

        def delayed_kill(group, signum):
            # Model SIGKILL returning before the descendant has stopped. Its
            # leader has already exited on TERM, so waiting on that PID is insufficient.
            signals.append(signum)
            if signum != signal.SIGKILL or signals.count(signal.SIGKILL) > 1:
                kill_group(group, signum)

        with tempfile.TemporaryDirectory() as temp:
            lease, ready, result = (Path(temp)/name for name in ('lease', 'ready', 'outcome'))
            release_gate.gate_state_path(result).touch()
            command = ('-c', launch_child, keep_running, str(lease), str(ready))
            stopped = False
            try:
                with (patch.object(release_gate, 'GATE', command),
                      patch.object(release_gate, 'gate_timeout_minutes', return_value=1 / 60),
                      patch.object(release_gate.os, 'killpg', side_effect=delayed_kill),
                      patch.object(sys, 'argv', [str(ROOT/'tools/release_gate.py'), str(result)])):
                    self.assertEqual(release_gate.main(), 124)
                self.assertTrue(ready.is_file(), 'descendant failed to start before fixture timed out')
                self.assertEqual(signals[0], signal.SIGTERM)
                with lease.open('r') as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.fail('unittest descendant still holds its lease after timeout')
                stopped = True
            finally:
                if not stopped and ready.exists():
                    try:
                        os.kill(int(ready.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
