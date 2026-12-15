"""Release acceptance scenarios through real CLI commands and isolated Git repositories."""
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
OLD = 'v0.9.2'
TAG = 'v0.9.3'
SECRET = 'fixture-credential-never-echo'


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='agent-kit-release-test-')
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
                    'HEAVY_STATE_DIR': str(self.base/'heavy'), 'FIXTURE_CALLS': str(self.calls),
                    'FIXTURE_FAIL_TEST': str(self.base/'fail-test')}
        self.env.pop('HEAVY_SCHEDULER', None)
        self.env.pop('HEAVY_JOB_CLASS', None)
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

    def register(self, mode, name):
        repo = self.base/name
        self.git('init', '--initial-branch=main', repo)
        (repo/'README.md').write_text('rollout target\n')
        self.commit('target baseline', cwd=repo)
        self.cli('sync', '--source', self.source, '--version', OLD, '--mode', mode, repo)
        return repo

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
    def tree_bytes(root):
        result = {}
        for path in sorted(root.rglob('*')):
            relative = str(path.relative_to(root))
            mode = stat.S_IMODE(path.lstat().st_mode)
            if path.is_symlink():
                result[relative] = ('symlink', mode, os.readlink(path))
            elif path.is_dir():
                result[relative] = ('directory', mode)
            elif path.is_file():
                result[relative] = ('file', mode, path.read_bytes())
        return result

    def seen(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def scheduler(self, body, *, project_max=0):
        scheduler = self.fake/'scheduler'
        self.config.mkdir()
        (self.config/'machine.toml').write_text(
            f'heavy_scheduler = {json.dumps(str(scheduler))}\n[heavy]\nproject_max = {project_max}\n')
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
        self.scheduler('shift 8\nprintf interrupted > "$3"\nexit 143\n')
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

    def test_release_gate_uses_machine_scheduler_and_can_resume_after_timeout(self):
        timeout = self.base/'gate-timeout'
        self.env['FIXTURE_GATE_TIMEOUT'] = str(timeout)
        (self.source/'tests'/'test_first_timeout.py').write_text(
            'import os, time\nfrom pathlib import Path\n'
            'if Path(os.environ["FIXTURE_GATE_TIMEOUT"]).exists():\n    time.sleep(20)\n')
        worker = self.source/'tools'/'release_gate.py'
        worker.write_text(worker.read_text().replace('GATE_TIMEOUT_MINUTES = 30',
                                                     'GATE_TIMEOUT_MINUTES = 1 / 60'))
        self.branch('candidate')
        self.git('checkout', 'main')
        worker_stderr = self.base/'worker-stderr'
        self.env['FIXTURE_WORKER_STDERR'] = str(worker_stderr)
        self.scheduler('shift 8\nexec "$@" 2>"$FIXTURE_WORKER_STDERR"\n')
        timeout.touch()
        run = self.release('--branch', 'candidate', '--apply', '--yes', code=2)
        diagnostic = worker_stderr.read_text() if worker_stderr.exists() else run.stderr
        self.assertIn('full unittest gate timed out', run.stderr, diagnostic)
        self.assertIn('Release files and full unittest gate | timed out', run.stdout)
        self.assertNotIn('inspect the failure', run.stderr)
        self.assertIn('Resume', run.stdout)
        self.assertEqual(self.seen(), ['scheduler'])
        self.assertEqual(self.git('--git-dir', self.origin, 'rev-parse', 'main').stdout.strip(), self.initial)
        self.git('--git-dir', self.origin, 'rev-parse', '--verify', f'refs/tags/{TAG}', code=128)

        timeout.unlink()
        self.release('--apply', '--yes')
        self.assertEqual(self.seen(), ['scheduler', 'scheduler', 'gate'])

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
        dirty_rules = dirty/'AGENTS.md'
        dirty_rules.write_bytes(dirty_rules.read_bytes() + b'\nowner edit\n')

        before_registry = (self.config/'repos.toml').read_bytes()
        before_trees = {repo: self.tree_bytes(repo) for repo in (clean, dirty)}
        applied = self.release('--apply', '--yes')
        for repo in (clean, dirty):
            self.assertIn(f'Adopt shared repository {str(repo)!r}', applied.stdout)
        self.assertIn('adopt via your own flow', applied.stdout)
        self.assertNotIn('Sync ', applied.stdout)
        self.assertNotIn('Doctor ', applied.stdout)
        self.assertEqual((self.config/'repos.toml').read_bytes(), before_registry)
        for repo in (clean, dirty):
            self.assertEqual(self.tree_bytes(repo), before_trees[repo])
        self.assertEqual(self.seen(), ['gate'])

        # Registry changes made between apply and resume affect only the
        # refreshed adoption report; no shared entry is part of resume checks.
        added = self.register('shared', 'shared-added')
        entries = self.registry()
        dirty_key = next(key for key, entry in entries.items() if entry['repo'] == str(dirty))
        del entries[dirty_key]
        self.save_registry(entries)
        before_registry = (self.config/'repos.toml').read_bytes()
        before_trees = {repo: self.tree_bytes(repo) for repo in (clean, dirty, added)}

        resumed = self.release('--apply', '--yes')
        for repo in (clean, added):
            self.assertIn(f'Adopt shared repository {str(repo)!r}', resumed.stdout)
        self.assertNotIn(str(dirty), resumed.stdout)
        self.assertNotIn('Sync ', resumed.stdout)
        self.assertNotIn('Doctor ', resumed.stdout)
        self.assertEqual((self.config/'repos.toml').read_bytes(), before_registry)
        for repo in (clean, dirty, added):
            self.assertEqual(self.tree_bytes(repo), before_trees[repo])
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
                      patch.object(release_gate, 'GATE_TIMEOUT_MINUTES', 1 / 60),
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
