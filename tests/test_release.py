"""Release acceptance scenarios through real CLI commands and isolated Git repositories."""
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest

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
                    'AGENT_KIT_CONFIG_HOME': str(self.config), 'AGENT_KIT_DATA_HOME': str(self.data),
                    'HEAVY_STATE_DIR': str(self.base/'heavy'), 'FIXTURE_CALLS': str(self.calls),
                    'FIXTURE_FAIL_TEST': str(self.base/'fail-test')}
        self.env.pop('HEAVY_SCHEDULER', None)
        self.script(self.fake/'paseo', '[ "$*" = "plugin reload work-board" ] || exit 99\n'
                    'echo "paseo $*" >> "$FIXTURE_CALLS"\n')
        self.script(self.fake/'gh', 'echo gh >> "$FIXTURE_CALLS"\nexit 99\n')
        shutil.copytree(ROOT, self.source, ignore=shutil.ignore_patterns(
            '.git', '__pycache__', 'tests', 'node_modules', '.DS_Store'))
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

    def seen(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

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
        older = self.base/'linked'
        self.git('worktree', 'add', '-b', 'linked', older, cwd=repo)
        # The checkout hook records the newest worktree as the registry
        # destination, so rollout writes it before the original checkout.
        repo, older = older, repo
        local = older/'CLAUDE.local.md'
        original = local.read_bytes()
        local.write_bytes(original + b'\nlocal amendment\n')
        dirty = self.release('--branch', 'plugin', '--skip-smoke', 'fixture override',
                             '--apply', '--yes', code=2)
        self.assertIn('skipped: dirty managed files', dirty.stdout)
        self.assertEqual(self.pins(), [OLD])
        self.assertEqual(local.read_bytes(), original + b'\nlocal amendment\n')
        local.unlink()
        self.assertIn('skipped: dirty managed', self.release('--apply', '--yes', code=2).stdout)
        local.symlink_to(older/'README.md')
        self.assertIn('skipped: dirty managed', self.release('--apply', '--yes', code=2).stdout)
        local.unlink()
        local.write_bytes(original)
        self.git('add', '-f', 'CLAUDE.local.md', cwd=older)
        self.git('commit', '-m', 'track a private output in fixture', cwd=older)
        self.git('rm', '--cached', 'CLAUDE.local.md', cwd=older)
        self.assertIn('skipped: dirty managed', self.release('--apply', '--yes', code=2).stdout)
        self.git('reset', '--mixed', 'HEAD^', cwd=older)

        self.fail_hook_install(repo)
        stalled = self.release('--apply', '--yes', code=2)
        self.assertIn('fixture override', stalled.stdout)
        self.assertEqual(self.pins(), [TAG])
        self.assertEqual(local.read_bytes(), original)
        (self.fake/'git').unlink()
        result = self.release('--apply', '--yes')
        self.assertIn('Doctor', result.stdout)
        self.assertIn('fixture override', result.stdout)
        states = list((older/'.git/agent-kit-state').glob('*.json'))
        self.assertEqual(len(states), 2)
        self.assertEqual({json.loads(path.read_text())['version'] for path in states}, {TAG})
        self.assertEqual(local.read_bytes(), original)
        local.write_text('doctor must catch this edit')
        self.assertIn('Doctor', self.release('--apply', '--yes', code=2).stderr)
        self.assertEqual(self.seen(), ['gate', 'paseo plugin reload work-board'])

    def test_s4_retries_hook_install_after_single_tree_and_registry_are_pinned(self):
        repo = self.register('private', 'private')
        self.fail_hook_install(repo)
        self.release('--apply', '--yes', code=2)
        self.assertEqual(self.pins(), [TAG])
        state = repo/'.git/agent-kit-state'
        pending, = state.glob('*.release.json')
        materialized, = (path for path in state.glob('*.json') if path != pending)
        self.assertEqual(json.loads(materialized.read_text())['version'], TAG)
        self.assertIn('Sync', self.release('--apply', '--yes', code=2).stderr)
        (self.fake/'git').unlink()
        self.assertIn('Doctor', self.release('--apply', '--yes').stdout)
        self.assertFalse(pending.exists())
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

    def test_s4_shared_pinned_sync_doctor_and_retry(self):
        repo = self.register('shared', 'first')
        later = self.register('shared', 'second')
        self.commit('adopt generated files', cwd=repo)
        self.commit('adopt generated files', cwd=later)
        rules = repo/'AGENTS.md'
        clean = rules.read_bytes()
        rules.write_bytes(clean + b'\nowner edit\n')
        result = self.release('--apply', '--yes', code=2)
        self.assertIn('skipped: dirty managed files', result.stdout)
        self.assertEqual(self.pins(), [OLD, OLD])
        self.assertNotIn(f"Sync {str(later)!r}", result.stdout)
        self.assertEqual(rules.read_bytes(), clean + b'\nowner edit\n')
        rules.write_bytes(clean)
        self.assertIn('Doctor', self.release('--apply', '--yes').stdout)
        self.assertEqual(self.pins(), [TAG, TAG])
        self.assertEqual(json.loads((repo/'.agent-kit/MANIFEST.json').read_text())['version'], TAG)
        self.release('--apply', '--yes')
        self.assertEqual(self.seen(), ['gate'])
