import datetime as dt
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_isolation import IsolatedTestCase

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def git(cwd, *args, env=None):
    result = subprocess.run(['git', '-c', 'user.name=T', '-c', 'user.email=t@example.test', *args],
                            cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class WorktreeTests(IsolatedTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='agent-kit-worktrees-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        origin, self.repo = self.base/'origin.git', self.base/'repo'
        self.old_env = {**os.environ, 'GIT_AUTHOR_DATE': '2026-01-01T00:00:00Z',
                        'GIT_COMMITTER_DATE': '2026-01-01T00:00:00Z'}
        git(self.base, 'init', '-q', '--bare', '-b', 'main', str(origin))
        git(self.base, 'clone', '-q', str(origin), str(self.repo))
        (self.repo/'.gitignore').write_text('logs/\n.venv/\n.env*\nqa-artifacts/\n*.tsbuildinfo\n')
        (self.repo/'tracked.txt').write_text('original\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'init', env=self.old_env)
        git(self.repo, 'push', '-q', 'origin', 'HEAD:main')
        git(self.repo, 'remote', 'set-head', 'origin', 'main')
        (self.repo/'.git/info/exclude').write_text('# agent-kit local instruction files\n/CLAUDE.local.md\n/.claude/skills/agent-kit-lead/SKILL.md\n')
        self.paseo = self.base/'paseo'
        (self.paseo/'agents').mkdir(parents=True)
        self.bin = self.base/'bin'
        self.bin.mkdir()
        self.prs = self.base/'prs.json'; self.prs.write_text('[]')
        self.spaces = self.base/'spaces.json'; self.spaces.write_text('[]')
        self.terminals = self.base/'terminals.json'; self.terminals.write_text('[]')
        self.live_overrides = self.base/'live-overrides.json'; self.live_overrides.write_text('{}')
        self.calls = self.base/'calls.jsonl'
        self.gh_targets = self.base/'gh-targets.jsonl'
        self.binary('gh', """import os, pathlib
p=pathlib.Path(os.environ['FAKE_CALLS'])
with p.open('a') as f: f.write('gh\\n')
import json, sys
rows=json.loads(pathlib.Path(os.environ['FAKE_PRS']).read_text())
if '--head' in sys.argv:
    branch=sys.argv[sys.argv.index('--head')+1]
    with pathlib.Path(os.environ['FAKE_GH_TARGETS']).open('a') as f: f.write(branch+'\\n')
    rows=[row for row in rows if row.get('headRefName')==branch][:5]
else:
    rows=rows[:int(sys.argv[sys.argv.index('--limit')+1])]
print(json.dumps(rows))
""")
        self.binary('paseo', """import json, os, pathlib, sys
with pathlib.Path(os.environ['FAKE_CALLS']).open('a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')
if sys.argv[1:3]==['workspace','ls']: print(pathlib.Path(os.environ['FAKE_SPACES']).read_text())
elif sys.argv[1:] == ['terminal', 'ls', '--all', '--json']:
    print(pathlib.Path(os.environ['FAKE_TERMINALS']).read_text())
elif sys.argv[1:] == ['ls', '--global', '--background', '--json']:
    homes = pathlib.Path(os.environ['PASEO_HOME'])/'agents'
    owners = json.loads(pathlib.Path(os.environ['FAKE_SPACES']).read_text())
    overrides = json.loads(pathlib.Path(os.environ['FAKE_LIVE_OVERRIDES']).read_text())
    rows = []
    for path in homes.rglob('*.json'):
        record = json.loads(path.read_text())
        if any(record.get(key) for key in ('archived', 'archivedAt', 'archived_at')):
            continue
        cwd = pathlib.Path(record['cwd'])
        mapped = next((w['workspaceId'] for w in owners if cwd.is_relative_to(w['cwd'])), None)
        rows.append(dict(record, status=record.get('lastStatus'), workspaceId=record.get('workspaceId', mapped)))
        rows[-1].update(overrides.get(record['id'], {}))
    print(json.dumps(list({row['id']: row for row in rows}.values())))
else: raise SystemExit(0)
""")
        self.binary('mount', "print("+repr('/dev/local on / (apfs, local)' if sys.platform == 'darwin'
                                         else '/dev/local on / type ext4 (rw)')+")")
        self.binary('lsof', "import sys; sys.exit(1) if '+D' in sys.argv else print('p1\\0\\nfcwd\\0n/\\0')")
        self.env = {**os.environ, 'PASEO_HOME': str(self.paseo), 'PATH': f'{self.bin}:{os.environ["PATH"]}',
                    'FAKE_PRS': str(self.prs), 'FAKE_SPACES': str(self.spaces), 'FAKE_CALLS': str(self.calls),
                    'FAKE_TERMINALS': str(self.terminals), 'FAKE_LIVE_OVERRIDES': str(self.live_overrides),
                    'FAKE_GH_TARGETS': str(self.gh_targets),
                    'AGENT_KIT_CONFIG_HOME': str(self.base/'config'), 'PASEO_AGENT_ID': 'test-actor',
                    'AGENT_KIT_DATA_HOME': str(self.base/'data'), 'XDG_STATE_HOME': str(self.base/'state'),
                    'GIT_AUTHOR_NAME': 'T', 'GIT_AUTHOR_EMAIL': 't@example.test',
                    'GIT_COMMITTER_NAME': 'T', 'GIT_COMMITTER_EMAIL': 't@example.test'}
        self.env.pop('PASEO_HOST', None)
        self.audit = self.base/'audit.jsonl'

    def binary(self, name, source):
        path = self.bin/name
        path.write_text(f'#!{sys.executable}\n'+source); path.chmod(0o755)

    def worktree(self, name, detached=False):
        path = self.base/name
        args = ['--detach'] if detached else ['-b', name]
        git(self.repo, 'worktree', 'add', '-q', *args, str(path), 'origin/main')
        return path

    def commit(self, path, text='work', old=True):
        (path/'tracked.txt').write_text(text)
        git(path, 'add', 'tracked.txt')
        git(path, 'commit', '-qm', text, env=self.old_env if old else None)
        return git(path, 'rev-parse', 'HEAD')

    def agent(self, identifier, path, status='closed', hours_ago=48, *, workspace=None, **labels):
        seen = (dt.datetime.now(dt.timezone.utc)-dt.timedelta(hours=hours_ago)).isoformat()
        (self.paseo/f'agents/{identifier}.json').write_text(json.dumps(
            {'id': identifier, 'cwd': str(path), 'lastStatus': status, 'lastActivityAt': seen,
             'title': identifier, 'labels': labels, **({'workspaceId': workspace} if workspace else {})}))

    def cli(self, *args, ok=True, cwd=None):
        result = subprocess.run([sys.executable, str(ROOT/'sync.py'), 'worktrees', *map(str, args)],
                                env=self.env, cwd=cwd, capture_output=True, text=True)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr+'\n'+result.stdout)
        return result

    def scan(self, *args):
        return json.loads(self.cli(self.repo, '--json', *args).stdout)

    def rows(self, *args):
        return {Path(r['path']).name: r for r in self.scan(*args)['worktrees']}

    def pr(self, path, state, sha=None):
        rows = json.loads(self.prs.read_text())
        rows.append({'headRefName': path.name, 'headRefOid': sha or git(path, 'rev-parse', 'HEAD'), 'state': state})
        self.prs.write_text(json.dumps(rows))

    def abandon(self, path, *args, ok=True, cwd=None):
        return self.cli('archive', path, '--abandoned', '--reason', 'superseded', '--audit-log', self.audit,
                        *args, ok=ok, cwd=cwd)

    def board(self, *args):
        result = subprocess.run([sys.executable, str(ROOT/'sync.py'), 'board', *args], cwd=self.repo,
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr+result.stdout)

    def marker(self, tree):
        return Path(git(tree, 'rev-parse', '--absolute-git-dir'))/'agent-kit-keep-until.json'

    def record_sync(self, tree, names, **metadata):
        from sync import state_path
        path = state_path(self.repo/'.git', tree)
        path.parent.mkdir(exist_ok=True)
        outputs = {name: hashlib.sha256((tree/name).read_bytes()).hexdigest() for name in names}
        path.write_text(json.dumps(dict(metadata, outputs=outputs)))

    def vendor_receipt(self, tree, version):
        from sync import hashes
        vendor = tree/'.agent-kit'
        files = hashes(vendor)
        digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        manifest = {'version': version, 'commit': 'a'*40, 'hash': digest, 'files': files}
        receipt = vendor/'MANIFEST.json'
        receipt.write_text(json.dumps(manifest, indent=2)+'\n')
        installed = self.base/'data'/f'{version}-{digest[:16]}'
        installed.mkdir(parents=True)
        shutil.copyfile(receipt, installed/receipt.name)
        return manifest

    def test_keep_until_date_is_local_to_linked_worktree(self):
        held = self.worktree('held')
        other = self.worktree('other')
        future = dt.datetime.now(dt.timezone.utc).date()+dt.timedelta(days=2)
        self.cli('keep-until', held, future)
        marker = self.marker(held)
        self.assertEqual(json.loads(marker.read_text()), {'date': str(future)})
        self.assertFalse((held/marker.name).exists())
        self.assertEqual(set(self.rows()), {other.name})
        self.assertEqual(set(self.rows('--auto-only')), {other.name})
        self.assertNotEqual(self.abandon(held, '--dry-run', ok=False).returncode, 0)
        row = self.rows('--archive', '--only-worktree', held)[held.name]
        self.assertEqual(row['action'], 'skipped')
        self.assertTrue(held.exists())
        self.assertNotEqual(self.cli('keep-until', self.repo, future, ok=False).returncode, 0)
        self.assertNotEqual(self.cli('keep-until', held, '2026-02-30', ok=False).returncode, 0)
        marker.write_text(json.dumps({'date': str(future-dt.timedelta(days=2))}))
        self.assertIn(held.name, self.rows())
        self.cli('keep-until', held, '--clear')
        self.assertFalse(marker.exists())

    def test_keep_until_board_answer_and_closure_release_hold(self):
        tree = self.worktree('board-hold')
        self.board('add', 'Cleanup decision', '--deliverable', 'cleanup')
        self.board('ask', 'cleanup', 'Keep the worktree?', '--id', 'q-keep')
        self.assertNotEqual(self.cli('keep-until', tree, 'cleanup/q-missing', ok=False).returncode, 0)
        self.cli('keep-until', tree, 'cleanup/q-keep')
        self.assertNotIn(tree.name, self.rows())
        self.board('answer', 'cleanup', 'q-keep', '--text', 'Done')
        self.assertIn(tree.name, self.rows())
        self.assertNotEqual(self.cli('keep-until', tree, 'cleanup/q-keep', ok=False).returncode, 0)
        self.board('ask', 'cleanup', 'Keep it for the other decision?', '--id', 'q-other')
        self.cli('keep-until', tree, 'cleanup/q-other')
        self.assertNotIn(tree.name, self.rows())
        self.board('withdraw', 'cleanup', 'q-other', '--reason', 'Decision withdrawn')
        self.assertIn(tree.name, self.rows())
        self.board('ask', 'cleanup', 'An independent question?', '--id', 'q-independent')
        self.cli('keep-until', tree, 'cleanup/q-independent')
        self.board('done', 'cleanup')
        self.assertNotIn(tree.name, self.rows())

    def test_invalid_keep_until_marker_is_visible_and_blocks_archive(self):
        tree = self.worktree('broken-hold')
        marker = self.marker(tree)
        for data in ('{', '{"question":"missing/q-1"}'):
            with self.subTest(data=data):
                marker.write_text(data)
                self.assertEqual(self.rows()[tree.name]['verdict'], 'error')
                result = self.cli(self.repo, '--archive', '--json', '--audit-log', self.audit, ok=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn('cannot evaluate worktree keep-until marker', result.stdout)
                self.assertTrue(tree.exists())
                self.assertFalse(self.audit.exists())

    def test_auto_archive_rechecks_hold_created_after_recovery_ref(self):
        tree = self.worktree('late-hold')
        marker = self.marker(tree)
        future = dt.datetime.now(dt.timezone.utc).date()+dt.timedelta(days=2)
        real_git = shutil.which('git')
        self.binary('git', f"""import os, pathlib, sys
args = sys.argv[1:]
if 'update-ref' in args and any(a.startswith('refs/agent-kit/auto/') for a in args):
    pathlib.Path({str(marker)!r}).write_text({json.dumps({'date': str(future)})!r})
os.execv({real_git!r}, [{real_git!r}]+args)
""")
        result = self.cli(self.repo, '--archive', '--json', '--audit-log', self.audit, ok=False)
        self.assertEqual(result.returncode, 1, result.stdout+result.stderr)
        self.assertIn('active keep-until hold', result.stdout)
        self.assertTrue(tree.exists())
        self.assertTrue(marker.exists())

    def test_verdicts_and_ignored_defaults(self):
        from generate import section
        self.worktree('clean')
        kit = self.worktree('kit-only')
        (kit/'CLAUDE.local.md').write_text(section('', 'rules'))
        (kit/'.claude/skills/agent-kit-lead').mkdir(parents=True)
        (kit/'.claude/skills/agent-kit-lead/SKILL.md').write_text('x')
        self.record_sync(kit, ['CLAUDE.local.md', '.claude/skills/agent-kit-lead/SKILL.md'], mode='private')
        (kit/'.venv').mkdir(); (kit/'.venv/lib').write_text('x')
        dirty = self.worktree('dirty'); (dirty/'notes.txt').write_text('x')
        logs = self.worktree('logs'); (logs/'logs').mkdir(); (logs/'logs/run.log').write_text('x')
        env = self.worktree('env'); (env/'.env.local').write_text('secret fixture')
        self.agent('idle', self.worktree('idle-agent'), status='idle', hours_ago=240)
        self.agent('run', self.worktree('running'), status='running', hours_ago=240)
        self.agent('init', self.worktree('initializing'), status='initializing', hours_ago=240)
        self.agent('orch', self.worktree('orchestrator'), role='Orchestrator', hours_ago=240)
        self.agent('parent', self.worktree('parent'), hours_ago=240)
        self.agent('child', self.base/'elsewhere', status='running', hours_ago=240, **{'paseo.parent-agent-id': 'parent'})
        self.agent('recent', self.worktree('recent'), hours_ago=2)
        self.agent('review', self.worktree('review'), hours_ago=96)
        v = self.rows()
        for name in ('clean', 'kit-only', 'idle-agent'):
            self.assertEqual(v[name]['verdict'], 'auto', (name,v[name]))
        for name in ('dirty', 'logs', 'env', 'running', 'initializing', 'orchestrator', 'parent', 'review'):
            self.assertEqual(v[name]['verdict'], 'review', (name,v[name]))
        self.assertEqual(v['recent']['verdict'], 'keep')
        self.assertTrue(v['env']['ignored_data'])
        self.assertFalse(v['kit-only']['ignored_data'])

    def test_disposable_output_is_summarized_without_synced_files(self):
        from generate import section
        tree = self.worktree('quiet')
        (tree/'CLAUDE.local.md').write_text(section('', 'synced instructions'))
        self.record_sync(tree, ['CLAUDE.local.md'], mode='private')
        (tree/'.venv').mkdir()
        (tree/'.venv/module').write_text('regenerable')
        row = self.rows()[tree.name]
        self.assertEqual(row['disposable_ignored_count'], 1)
        self.assertNotIn('disposable_ignored', row)
        self.assertNotIn('CLAUDE.local.md', json.dumps(row))
        self.assertEqual(self.rows('--disposable-details')[tree.name]['disposable_ignored'], ['.venv/'])

    def test_shared_sync_filter_preserves_authored_staged_and_unverified_files(self):
        from generate import section
        tree = self.worktree('shared-sync')
        instructions = tree/'AGENTS.md'
        instructions.write_text(section('Project notes', 'Old rules'))
        git(tree, 'add', instructions.name)
        git(tree, 'commit', '-qm', 'project instructions', env=self.old_env)
        git(tree, 'push', '-q', 'origin', 'HEAD:main')
        instructions.write_text(section(instructions.read_text(), 'New rules'))
        (tree/'CLAUDE.md').write_text(section('', '@AGENTS.md'))
        vendor = tree/'.agent-kit'
        vendor.mkdir()
        (vendor/'generated').write_text('release contents')
        digest = self.vendor_receipt(tree, 'v1')['hash']
        self.record_sync(tree, [instructions.name, 'CLAUDE.md'], mode='shared', version='v1', hash=digest)

        self.assertEqual(self.rows()[tree.name]['verdict'], 'auto')
        strict = self.rows('--archive', '--audit-log', self.audit)[tree.name]
        self.assertEqual(strict['verdict'], 'keep')
        self.assertFalse(self.audit.exists())
        self.assertTrue(tree.exists())

        git(tree, 'add', 'CLAUDE.md')
        (vendor/'generated').write_text('local edit')
        (vendor/'personal').write_text('authored file')
        instructions.write_text(instructions.read_text().replace('Project notes', 'Updated project notes'))
        self.record_sync(tree, [instructions.name, 'CLAUDE.md'], mode='shared', version='v1', hash=digest)
        row = self.rows()[tree.name]
        self.assertIn('4 uncommitted or untracked files', row['reasons'])

    def test_shared_sync_filter_hides_only_proven_unstaged_vendor_deletions(self):
        tree = self.worktree('shared-upgrade')
        vendor = tree/'.agent-kit'
        vendor.mkdir()
        (vendor/'obsolete').write_text('v1 release file')
        self.vendor_receipt(tree, 'v1')
        (vendor/'authored').write_text('authored content')
        git(tree, 'add', '.agent-kit')
        git(tree, 'commit', '-qm', 'previous release and authored content', env=self.old_env)
        git(tree, 'push', '-q', 'origin', 'HEAD:main')
        (vendor/'obsolete').unlink()
        (vendor/'authored').unlink()
        digest = self.vendor_receipt(tree, 'v2')['hash']
        self.record_sync(tree, [], mode='shared', version='v2', hash=digest)

        self.assertIn('1 uncommitted or untracked files', self.rows()[tree.name]['reasons'])
        self.assertEqual(self.rows('--auto-only')[tree.name]['verdict'], 'review')
        (vendor/'authored').write_text('authored content')
        self.assertEqual(self.rows()[tree.name]['verdict'], 'auto')
        self.assertIn('sync output changes block automatic archive', self.rows('--auto-only')[tree.name]['reasons'])
        git(tree, 'add', '-u', '.agent-kit/obsolete')
        self.assertIn('1 uncommitted or untracked files', self.rows()[tree.name]['reasons'])

    def test_shared_sync_filter_requires_indexed_digest_for_removed_guide(self):
        from generate import GUIDE, GUIDE_HEADER
        tree = self.worktree('shared-guide-upgrade')
        guide = tree/GUIDE
        guide.write_text(GUIDE_HEADER+'# Agent-kit guide\n')
        digest = hashlib.sha256(guide.read_bytes()).hexdigest()
        git(tree, 'add', GUIDE)
        git(tree, 'commit', '-qm', 'previous generated guide', env=self.old_env)
        git(tree, 'push', '-q', 'origin', 'HEAD:main')
        guide.unlink()

        self.record_sync(tree, [], mode='shared', removed_guide='0'*64)
        self.assertIn('1 uncommitted or untracked files', self.rows()[tree.name]['reasons'])
        self.record_sync(tree, [], mode='shared', removed_guide=digest)
        self.assertEqual(self.rows()[tree.name]['verdict'], 'auto')
        self.assertEqual(self.rows('--auto-only')[tree.name]['verdict'], 'keep')
        git(tree, 'add', '-u', GUIDE)
        self.assertIn('1 uncommitted or untracked files', self.rows()[tree.name]['reasons'])

    def test_unverified_private_output_remains_ignored_data(self):
        from generate import section
        tree = self.worktree('unverified-private')
        output = tree/'CLAUDE.local.md'
        output.write_text(section('', 'synced instructions'))
        self.record_sync(tree, [output.name], mode='private')
        output.write_text(section('private notes', 'synced instructions'))
        row = self.rows('--disposable-details')[tree.name]
        self.assertIn(output.name, row['ignored_data'])
        self.assertNotEqual(row['verdict'], 'auto')

    def test_worktree_lock_reasons_are_available_without_bypassing_git_locks(self):
        held = self.worktree('held')
        reasonless = self.worktree('reasonless')
        unlocked = self.worktree('unlocked')
        git(self.repo, 'worktree', 'lock', '--reason', 'keep until 2030-01-02', str(held))
        git(self.repo, 'worktree', 'lock', str(reasonless))
        rows = self.rows('--archive', '--auto-only', '--dry-run')
        self.assertEqual(rows[held.name]['lock_reason'], 'keep until 2030-01-02')
        self.assertEqual(rows[reasonless.name]['lock_reason'], '')
        self.assertIsNone(rows[unlocked.name]['lock_reason'])
        self.assertNotIn('action', rows[held.name])
        self.assertNotIn('action', rows[reasonless.name])

    def test_auto_only_archives_positively_integrated_and_selected_worktree(self):
        tree = self.worktree('integrated')
        other = self.worktree('also-integrated')
        pushed = self.worktree('pushed-only')
        self.commit(pushed)
        git(pushed, 'push', '-q', 'origin', 'HEAD:pushed-only')
        detached = self.worktree('detached', detached=True)
        claimed = self.worktree('claimed-merged')
        self.pr(claimed, 'MERGED', self.commit(claimed, 'unique work'))
        running = self.worktree('running')
        self.agent('active', running, status='running')
        head = git(tree, 'rev-parse', 'HEAD')
        flags = ('--archive', '--auto-only', '--only-worktree', str(tree), '--audit-log', self.audit)
        rows = self.rows(*flags, '--dry-run')
        self.assertEqual(rows[tree.name]['action'], 'would-archive')
        self.assertNotIn('action', rows[other.name])
        for path in (pushed, claimed, running, detached):
            self.assertNotEqual(rows[path.name]['verdict'], 'auto')
        self.assertFalse(self.audit.exists())
        self.assertEqual(git(self.repo, 'for-each-ref', 'refs/agent-kit/auto/'), '')

        archived = self.rows(*flags)[tree.name]
        self.assertEqual(archived['action'], 'archived')
        self.assertEqual(git(self.repo, 'rev-parse', archived['recovery_ref']), head)
        self.assertFalse(tree.exists())
        for path in (other, pushed, claimed, running, detached):
            self.assertTrue(path.is_dir())

    def test_auto_only_does_not_treat_whitespace_blind_patch_match_as_merge(self):
        tree = self.worktree('different-indentation')
        head = self.commit(tree, 'if enabled:\n    run()\nnotify()')
        git(tree, 'push', '-q', 'origin', 'HEAD:different-indentation')
        self.commit(self.repo, 'if enabled:\n    run()\n    notify()')
        git(self.repo, 'push', '-q', 'origin', 'HEAD:main')
        self.assertEqual(git(tree, 'cherry', 'origin/main', 'HEAD'), '- '+head)
        rows = self.rows('--archive', '--auto-only', '--dry-run')
        self.assertNotEqual(rows[tree.name]['verdict'], 'auto')
        self.assertNotIn('action', rows[tree.name])

    def test_project_cleanup_modes_gate_automatic_work(self):
        tree = self.worktree('policy')
        overlay = self.repo/'agent-kit.toml'
        overlay.write_text('[worktree_cleanup]\nmode = "off"\n')
        report = self.scan('--archive')
        self.assertEqual(report['cleanup_mode'], 'off')
        self.assertEqual(report['worktrees'], [])
        self.assertFalse(self.calls.exists())
        self.assertTrue(tree.is_dir())
        overlay.write_text('[worktree_cleanup]\nmode = "report-only"\n')
        report = self.scan('--archive')
        self.assertEqual(report['cleanup_mode'], 'report-only')
        row, = report['worktrees']
        self.assertEqual(row['verdict'], 'auto')
        self.assertNotIn('action', row)
        self.assertTrue(tree.is_dir())
        self.assertFalse(self.audit.exists())
        self.assertEqual(self.abandon(tree, '--dry-run').returncode, 0)
        overlay.write_text('[worktree_cleanup]\nmode = "invalid"\n')
        self.assertNotEqual(self.cli(self.repo, '--json', ok=False).returncode, 0)

    def test_live_archive_rejects_preview_identity_mismatch(self):
        tree = self.worktree('preview-changed')
        row = self.rows('--archive', '--dry-run')[tree.name]
        expected = {key: row[key] for key in ('path', 'head', 'branch', 'workspace')}
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_new_owner'}]))
        result = self.cli(self.repo, '--archive', '--json', '--audit-log', self.audit,
                          '--expect-worktree', json.dumps(expected), ok=False)
        row, = json.loads(result.stdout)['worktrees']
        self.assertIn('preview identity', ' '.join(row['reasons']))
        self.assertNotIn('recovery_ref', row)
        self.assertFalse(self.audit.exists())
        self.assertTrue(tree.is_dir())
        self.assertNotIn('["workspace", "archive", "wks_new_owner"]', self.calls.read_text())

    def test_live_archive_rejects_preview_agent_set_change(self):
        tree = self.worktree('preview-agents')
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_agents'}]))
        self.agent('previous', tree, status='idle', hours_ago=240, workspace='wks_agents')
        row = self.rows('--archive', '--dry-run')[tree.name]
        expected = {key: row[key] for key in ('path', 'head', 'branch', 'workspace')}
        expected['agent_ids'] = [agent['id'] for agent in row['archive_agents']]
        self.agent('new', tree, status='idle', hours_ago=240, workspace='wks_agents')
        result = self.cli(self.repo, '--archive', '--json', '--audit-log', self.audit,
                          '--expect-worktree', json.dumps(expected), ok=False)
        row, = json.loads(result.stdout)['worktrees']
        self.assertIn('preview identity', ' '.join(row['reasons']))
        self.assertTrue(tree.is_dir())
        self.assertFalse(self.audit.exists())
        self.assertNotIn('["workspace", "archive", "wks_agents"]', self.calls.read_text())

    def test_bare_repository_honors_registered_private_cleanup_policy(self):
        import hashlib
        bare = self.base/'origin.git'
        tree = self.base/'bare-linked'
        git(bare, 'worktree', 'add', '-q', '-b', 'bare-topic', str(tree), 'HEAD')
        config = self.base/'config'
        config.mkdir()
        (config/'repos.toml').write_text(f'[repos.{json.dumps(str(bare))}]\nmode = "private"\n')
        directory = config/'overlays'
        directory.mkdir()
        name = hashlib.sha256(str(bare).encode()).hexdigest()[:24]+'.toml'
        (directory/name).write_text('[worktree_cleanup]\nmode = "off"\n')
        report = json.loads(self.cli(bare, '--archive', '--json').stdout)
        self.assertEqual(report['cleanup_mode'], 'off')
        self.assertEqual(report['worktrees'], [])
        self.assertFalse(self.calls.exists())
        self.assertTrue(tree.is_dir())

    def test_linked_checkout_cannot_override_primary_cleanup_policy(self):
        tree = self.worktree('linked-policy')
        (self.repo/'agent-kit.toml').write_text('[worktree_cleanup]\nmode = "off"\n')
        (tree/'agent-kit.toml').write_text('[worktree_cleanup]\nmode = "auto"\n')
        report = json.loads(self.cli(tree, '--archive', '--json').stdout)
        self.assertEqual(report['cleanup_mode'], 'off')
        self.assertEqual(report['worktrees'], [])
        self.assertFalse(self.calls.exists())
        self.assertTrue(tree.is_dir())

    def test_auto_refuses_registered_shared_policy_from_linked_checkout(self):
        tree = self.worktree('unavailable-policy')
        (tree/'agent-kit.toml').write_text('[worktree_cleanup]\nmode = "auto"\n')
        config = self.base/'config'
        config.mkdir()
        (config/'repos.toml').write_text(
            f'[repos.{json.dumps(str(self.repo/".git"))}]\nmode = "shared"\nrepo = {json.dumps(str(tree))}\n')
        result = self.cli(tree, '--archive', '--json', ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('primary shared project overlay is missing', result.stderr)
        failure = json.loads(result.stdout)
        self.assertIn('primary shared project overlay is missing', failure['error'])
        self.assertEqual(failure['worktrees'], [])
        self.assertEqual(failure['warnings'], [])
        self.assertFalse(self.calls.exists())
        self.assertTrue(tree.is_dir())

    def test_json_inventory_reports_missing_repository(self):
        missing = self.base/'missing-checkout'
        result = self.cli(missing, '--json', ok=False)
        self.assertEqual(result.returncode, 2)
        failure = json.loads(result.stdout)
        self.assertIn('checkout is missing', failure['error'])
        self.assertIn(str(missing), failure['error'])
        self.assertEqual(failure['worktrees'], [])
        self.assertEqual(failure['warnings'], [])

    def test_auto_blocks_nested_paseo_workspace_without_exact_owner(self):
        tree = self.worktree('nested-workspace')
        child = tree/'subdirectory'
        child.mkdir()
        self.spaces.write_text(json.dumps([{'cwd': str(child), 'workspaceId': 'wks_nested'}]))
        row = self.rows('--archive', '--audit-log', self.audit)[tree.name]
        self.assertNotEqual(row['verdict'], 'auto')
        self.assertTrue(any('workspace' in reason for reason in row['reasons']))
        self.assertFalse(self.audit.exists())
        self.assertTrue(tree.is_dir())

    def test_auto_preserves_local_text_inside_a_synced_instruction_file(self):
        import hashlib
        from generate import section
        from sync import state_path
        tree = self.worktree('local-instructions')
        state = state_path(self.repo/'.git', tree)
        state.parent.mkdir()
        path = tree/'CLAUDE.local.md'
        for local, disposition in (('', 'auto'), ('Local research notes', 'review')):
            path.write_text(section(local, 'Generated rules'))
            outputs = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()}
            state.write_text(json.dumps({'outputs': outputs}))
            row = self.rows('--auto-only')[tree.name]
            self.assertEqual(row['verdict'], disposition)

    def test_auto_keeps_custom_disposable_and_identical_data_for_review(self):
        tree = self.worktree('custom-disposal')
        config = self.repo/'agent-kit.toml'
        config.write_text('disposable = ["logs/**"]\ndisposable_if_identical = [".env.local"]\n')
        (tree/'logs').mkdir()
        (tree/'logs/run.log').write_text('only copy')
        for path in (tree, self.repo):
            (path/'.env.local').write_text('matching fixture')
        row = self.rows()[tree.name]
        self.assertEqual(row['verdict'], 'auto', row['reasons'])
        for flags in (('--auto-only',), ('--archive', '--dry-run')):
            row = self.rows(*flags)[tree.name]
            self.assertEqual(row['verdict'], 'review')
            self.assertEqual(row['ignored_data'], ['.env.local', 'logs/run.log'])
            self.assertNotIn('action', row)
        self.abandon(tree, '--dry-run')
        self.assertTrue((tree/'logs/run.log').exists())

    def test_auto_proves_real_remote_default_instead_of_local_tracking_ref(self):
        tree = self.worktree('remote-default')
        origin = git(self.repo, 'remote', 'get-url', 'origin')
        git(self.repo, 'push', '-q', 'origin', 'HEAD:release')
        git(origin, 'symbolic-ref', 'HEAD', 'refs/heads/release')
        self.commit(self.repo, 'only in obsolete main')
        git(self.repo, 'push', '-q', 'origin', 'HEAD:main')
        git(tree, 'reset', '--hard', 'origin/main')
        report = self.scan('--archive', '--dry-run')
        self.assertEqual(report['base'], 'origin/release')
        row, = report['worktrees']
        self.assertNotEqual(row['verdict'], 'auto')

    def test_auto_accepts_pushed_verbatim_patch_match_only(self):
        tree = self.worktree('equivalent')
        self.commit(tree, 'if enabled:\n    run()')
        self.commit(self.repo, 'if enabled:\n    run()')
        git(self.repo, 'commit', '--amend', '-qm', 'rebased with different metadata', env=self.old_env)
        git(self.repo, 'push', '-q', 'origin', 'HEAD:main')
        self.assertNotEqual(self.rows('--archive', '--dry-run')[tree.name]['verdict'], 'auto')
        git(tree, 'push', '-q', 'origin', 'HEAD:equivalent')
        self.assertEqual(self.rows('--archive', '--dry-run')[tree.name]['action'], 'would-archive')
        git(tree, 'push', '-q', 'origin', ':equivalent')
        git(tree, 'update-ref', 'refs/remotes/origin/equivalent', 'HEAD')
        # The stale local tracking ref does not prove the branch still exists remotely.
        self.assertNotEqual(self.rows('--archive', '--dry-run')[tree.name]['verdict'], 'auto')

    def test_auto_refuses_terminal_by_workspace_id_or_cwd_and_unknown_proof(self):
        tree = self.worktree('terminal')
        other = self.worktree('elsewhere')
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_terminal'}]))
        for terminal in ({'id': 'term1', 'workspaceId': 'wks_terminal', 'cwd': str(other)},
                         {'id': 'term2', 'workspaceId': 'wks_foreign', 'cwd': str(tree/'nested')},
                         {'id': 'term3'}):
            with self.subTest(terminal=terminal['id']):
                self.terminals.write_text(json.dumps([terminal]))
                row = self.rows('--archive', '--dry-run')[tree.name]
                self.assertNotEqual(row['verdict'], 'auto')
                self.assertTrue(any('terminal' in reason for reason in row['reasons']))
                self.assertNotIn('action', row)
        self.assertTrue(tree.is_dir())

    def test_auto_accepts_owned_idle_agent_and_refuses_foreign_or_unknown_agents(self):
        tree = self.worktree('idle-agents')
        other = self.worktree('foreign-agents')
        both = [{'cwd': str(tree), 'workspaceId': 'wks_owned'},
                {'cwd': str(other), 'workspaceId': 'wks_other'}]
        self.spaces.write_text(json.dumps(both))
        self.agent('agent-one', tree, status='idle', hours_ago=240, workspace='wks_owned')
        self.assertEqual(self.rows('--archive', '--dry-run')[tree.name]['action'], 'would-archive')
        self.agent('agent-one', tree, status='idle', hours_ago=240, workspace='wks_other')
        self.assertNotEqual(self.rows('--archive', '--dry-run')[tree.name]['verdict'], 'auto')
        self.agent('agent-one', tree, status='unknown', hours_ago=240, workspace='wks_owned')
        self.assertNotEqual(self.rows('--archive', '--dry-run')[tree.name]['verdict'], 'auto')

    def test_auto_protects_orchestrator_identified_only_by_live_agent_record(self):
        tree = self.worktree('live-orchestrator')
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_live'}]))
        self.agent('agent-one', tree, status='idle', hours_ago=240, workspace='wks_live')
        for fields in ({'labels': {'role': 'orchestrator'}}, {'name': 'Project Orchestrator'}):
            with self.subTest(fields=fields):
                self.live_overrides.write_text(json.dumps({'agent-one': fields}))
                row = self.rows('--archive', '--audit-log', self.audit)[tree.name]
                self.assertIn('orchestrator', row['blockers'])
                self.assertNotIn('["workspace", "archive", "wks_live"]', self.calls.read_text())
                self.assertFalse(self.audit.exists())
                self.assertTrue(tree.is_dir())

    def test_auto_preserves_old_idle_or_closed_children_in_other_workspaces(self):
        tree = self.worktree('archive-parent')
        foreign = self.base/'external-workspace'
        foreign.mkdir()
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_parent'},
                                          {'cwd': str(foreign), 'workspaceId': 'wks_foreign'}]))
        self.agent('parent-agent', tree, status='idle', hours_ago=240, workspace='wks_parent')
        for status in ('idle', 'closed'):
            with self.subTest(status=status):
                labels = {'paseo.parent-agent-id': 'parent-agent'}
                active_labels = {'child-agent': {'labels': labels}} if status == 'closed' else {}
                self.live_overrides.write_text(json.dumps(active_labels))
                self.agent('child-agent', foreign, status=status, hours_ago=240, workspace='wks_foreign',
                           **(labels if status == 'idle' else {}))
                row = self.rows('--archive', '--audit-log', self.audit)[tree.name]
                self.assertIn('children outside the archive workspace', ' '.join(row['reasons']))
                self.assertNotIn('["workspace", "archive", "wks_parent"]', self.calls.read_text())
                self.assertTrue(tree.is_dir())
                self.assertFalse(self.audit.exists())
        result = json.loads(self.abandon(tree, '--dry-run', '--json').stdout)
        self.assertEqual(result['worktrees'][0]['action'], 'would-archive')

    def test_auto_only_reports_when_workspace_archive_leaves_directory(self):
        tree = self.worktree('left-behind')
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_local'}]))
        head = git(tree, 'rev-parse', 'HEAD')
        result = self.cli(self.repo, '--archive', '--auto-only', '--json', '--audit-log', self.audit, ok=False)
        self.assertEqual(result.returncode, 1)
        row, = json.loads(result.stdout)['worktrees']
        self.assertEqual(row['action'], 'error')
        self.assertIn('worktree directory remains', ' '.join(row['reasons']))
        self.assertEqual(git(self.repo, 'rev-parse', row['recovery_ref']), head)
        self.assertTrue(tree.is_dir())

    def test_auto_refuses_process_with_file_open_and_external_cwd(self):
        tree = self.worktree('open-file')
        self.binary('lsof', f"""
import sys
if '+D' in sys.argv:
    print('p123\\0\\nn' + {str(tree/'tracked.txt')!r} +'\\0')
else:
    print('p123\\0\\nfcwd\\0n/\\0')
""")
        inventory = self.rows('--auto-only')[tree.name]
        self.assertIn('open file', ' '.join(inventory['reasons']))
        preview = self.rows('--archive', '--dry-run')[tree.name]
        self.assertIn('open file', ' '.join(preview['reasons']))
        self.assertNotEqual(preview.get('action'), 'would-archive')
        result = self.cli(self.repo, '--archive', '--json', '--audit-log', self.audit, ok=False)
        self.assertIn('open file', result.stdout)
        self.assertTrue(tree.is_dir())

    def test_auto_refuses_local_mount_inside_regenerable_cache(self):
        tree = self.worktree('nested-mount')
        mount = tree/'.venv'
        mount.mkdir()
        rows = (f'/dev/root on / (apfs, local)\n/dev/volume on {mount} (apfs, local)' if sys.platform == 'darwin'
                else f'/dev/root on / type ext4 (rw)\n/dev/volume on {mount} type ext4 (rw)')
        self.binary('mount', f'print({rows!r})')
        row = self.rows('--archive', '--dry-run')[tree.name]
        self.assertIn('mounted filesystem', ' '.join(row['reasons']))
        self.assertNotEqual(row.get('action'), 'would-archive')
        self.assertTrue(mount.is_dir())

    def test_auto_checks_new_lock_after_final_runtime_queries(self):
        tree = self.worktree('last-minute-lock')
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_locked'}]))
        counter = self.base/'cwd-count'
        self.binary('lsof', f"""
import pathlib, subprocess, sys
if '+D' in sys.argv:
    raise SystemExit(1)
counter = pathlib.Path({str(counter)!r})
if counter.exists():
    subprocess.run(['git', '-C', {str(self.repo)!r}, 'worktree', 'lock', {str(tree)!r}], check=True)
else:
    counter.touch()
print('p1\\0\\nfcwd\\0n/\\0')
""")
        result = self.cli(self.repo, '--archive', '--json', '--audit-log', self.audit, ok=False)
        self.assertEqual(result.returncode, 1)
        row, = json.loads(result.stdout)['worktrees']
        self.assertIn('became locked', ' '.join(row['reasons']))
        self.assertEqual(git(self.repo, 'rev-parse', row['recovery_ref']), row['head'])
        self.assertNotIn('["workspace", "archive", "wks_locked"]', self.calls.read_text())
        self.assertTrue(tree.is_dir())

    def test_auto_refuses_ambiguous_persisted_agent_id(self):
        tree = self.worktree('ambiguous-agent')
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_agents'}]))
        self.agent('agent-one', tree, status='idle', hours_ago=240, workspace='wks_agents')
        other = self.paseo/'agents/duplicate'
        other.mkdir()
        (other/'agent-one.json').write_bytes((other.parent/'agent-one.json').read_bytes())
        row = self.rows('--archive', '--dry-run')[tree.name]
        self.assertNotEqual(row['verdict'], 'auto')
        self.assertTrue(any('agent discovery failed' in reason for reason in row['reasons']))

    def test_auto_rechecks_terminals_after_writing_recovery_ref(self):
        tree = self.worktree('late-terminal')
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_late'}]))
        real_git = shutil.which('git')
        self.binary('git', f"""
import json, pathlib, subprocess, sys
result = subprocess.run([{real_git!r}, *sys.argv[1:]])
if result.returncode == 0 and 'update-ref' in sys.argv and any('refs/agent-kit/auto/' in a for a in sys.argv):
    pathlib.Path({str(self.terminals)!r}).write_text(json.dumps([
        {{'id': 'term_late', 'workspaceId': 'wks_late', 'cwd': {str(tree)!r}}}
    ]))
raise SystemExit(result.returncode)
""")
        result = self.cli(self.repo, '--archive', '--json', '--audit-log', self.audit, ok=False)
        self.assertEqual(result.returncode, 1)
        row, = json.loads(result.stdout)['worktrees']
        self.assertIn('open Paseo terminal', ' '.join(row['reasons']))
        self.assertEqual(git(self.repo, 'rev-parse', row['recovery_ref']), row['head'])
        self.assertNotIn('["workspace", "archive", "wks_late"]', self.calls.read_text())
        self.assertTrue(tree.is_dir())

    def test_auto_refuses_tracked_submodule_with_private_branch(self):
        source = self.base/'submodule-source'
        git(self.base, 'init', '-q', str(source))
        (source/'tracked.txt').write_text('baseline')
        git(source, 'add', 'tracked.txt')
        git(source, 'commit', '-qm', 'submodule baseline', env=self.old_env)
        baseline = git(source, 'rev-parse', 'HEAD')
        git(self.repo, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(source), 'subproject')
        git(self.repo, 'commit', '-qm', 'track submodule', env=self.old_env)
        git(self.repo, 'push', '-q', 'origin', 'main')
        tree = self.worktree('submodule-checkout')
        child = tree/'subproject'
        git(tree, 'clone', '-q', '--no-hardlinks', str(source), str(child))
        git(child, 'checkout', '-qb', 'private-submodule')
        private = self.commit(child, 'submodule private work')
        git(child, 'checkout', '-q', '--detach', baseline)
        self.assertEqual(git(tree, 'status', '--porcelain', '--ignore-submodules=none'), '')
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_submodule'}]))
        row = self.rows('--archive', '--audit-log', self.audit)[tree.name]
        self.assertIn('tracked submodule', ' '.join(row['reasons']))
        self.assertNotIn('["workspace", "archive", "wks_submodule"]', self.calls.read_text())
        self.assertEqual(git(child, 'rev-parse', 'private-submodule'), private)
        self.assertFalse(self.audit.exists())

    def test_auto_archive_protects_nested_git_inside_disposable_cache(self):
        tree = self.worktree('nested-git')
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_nested'}]))
        with (self.repo/'.git/info/exclude').open('a') as exclude:
            exclude.write('/.cache/\n')
        nested = tree/'.cache/prototype'
        git(tree, 'init', '-q', str(nested))
        (nested/'unique.txt').write_text('only copy')
        git(nested, 'add', '.')
        git(nested, 'commit', '-qm', 'unique work', env=self.old_env)
        for flags in (('--dry-run',), ()):
            row = self.rows('--archive', '--auto-only', '--audit-log', self.audit, *flags)[tree.name]
            self.assertNotEqual(row['verdict'], 'auto')
            self.assertTrue(any('nested Git repository' in reason for reason in row['reasons']))
        self.assertNotIn('["workspace", "archive", "wks_nested"]', self.calls.read_text())
        self.assertEqual((nested/'unique.txt').read_text(), 'only copy')
        self.assertFalse(self.audit.exists())

    def test_archive_discard_defaults_can_be_disabled(self):
        with (self.repo/'.git/info/exclude').open('a') as exclude:
            exclude.write('/.husky/\n')
        tree = self.worktree('generated-tool-state')
        (tree/'.husky/_').mkdir(parents=True)
        (tree/'.husky/_/generated').write_text('regenerable')
        self.assertNotEqual(self.abandon(tree, '--no-default-discard', '--dry-run', ok=False).returncode, 0)
        hook = tree/'.husky/custom-hook'
        hook.write_text('custom')
        self.assertNotEqual(self.abandon(tree, '--dry-run', ok=False).returncode, 0)
        self.assertTrue(hook.exists())
        hook.unlink()
        self.abandon(tree)
        self.assertFalse(tree.exists())

    def test_archive_dry_run_names_workspace_agents_without_archiving(self):
        tree = self.worktree('named-agents')
        (tree/'nested').mkdir()
        self.spaces.write_text(json.dumps([{'cwd': str(tree), 'workspaceId': 'wks_example'}]))
        self.agent('worker-one', tree/'nested', hours_ago=240)
        self.agent('worker-two', tree, hours_ago=240)
        report = self.abandon(tree, '--dry-run', '--json')
        row, = json.loads(report.stdout)['worktrees']
        self.assertEqual([agent['title'] for agent in row['archive_agents']], ['worker-one', 'worker-two'])
        self.assertIn('worker-one', self.abandon(tree, '--dry-run').stdout)
        self.assertTrue(tree.is_dir())
        self.assertNotIn('["workspace", "archive", "wks_example"]', self.calls.read_text())

    def test_prunable_worktree_is_reported_and_left_in_place(self):
        path = self.worktree('stale')
        leftover = path/'notes.txt'
        leftover.write_text('keep this')
        (path/'.git').unlink()

        for flags in ((), ('--archive',)):
            with self.subTest(flags=flags):
                row = self.rows(*flags)['stale']
                self.assertEqual(row['verdict'], 'prunable')
                self.assertEqual(row['reasons'], ['prunable: gitdir file points to non-existent location'])
                self.assertEqual(leftover.read_text(), 'keep this')
        self.assertIn(str(path), git(self.repo, 'worktree', 'list', '--porcelain'))

    def test_child_blockers_use_workspace_status_and_activity(self):
        same=self.worktree('same-workspace')
        self.agent('same-parent',same,hours_ago=240)
        self.agent('same-child',same,status='idle',hours_ago=240,**{'paseo.parent-agent-id':'same-parent'})
        old=self.worktree('old-cross-workspace')
        self.agent('old-parent',old,hours_ago=240)
        self.agent('old-child',self.base/'other-old',status='closed',hours_ago=240,
                   **{'paseo.parent-agent-id':'old-parent'})
        recent=self.worktree('recent-cross-workspace')
        self.agent('recent-parent',recent,hours_ago=240)
        self.agent('recent-child',self.base/'other-recent',status='idle',hours_ago=2,
                   **{'paseo.parent-agent-id':'recent-parent'})
        running=self.worktree('running-cross-workspace')
        self.agent('running-parent',running,hours_ago=240)
        self.agent('running-child',self.base/'other-running',status='running',hours_ago=240,
                   **{'paseo.parent-agent-id':'running-parent'})
        v=self.rows()
        for name in (same.name,old.name):
            self.assertEqual(v[name]['verdict'],'auto',v[name])
            self.assertFalse(any('children' in s for s in v[name]['blockers']))
        for name in (recent.name,running.name):
            self.assertNotEqual(v[name]['verdict'],'auto')
            self.assertTrue(any('children' in s for s in v[name]['blockers']))
        self.agent('same-recent',same,status='idle',hours_ago=2,**{'paseo.parent-agent-id':'same-parent'})
        row=self.rows()[same.name]
        self.assertEqual(row['verdict'],'keep')
        self.assertFalse(any('children' in s for s in row['blockers']))

    def test_quiet_uses_head_and_latest_agent(self):
        fresh = self.worktree('fresh'); self.commit(fresh, old=False)
        self.agent('old', fresh, hours_ago=240)
        self.assertEqual(self.rows()['fresh']['verdict'], 'keep')
        old = self.worktree('older'); self.agent('one', old, hours_ago=240); self.agent('two', old, hours_ago=2)
        self.assertEqual(self.rows()['older']['verdict'], 'keep')

    def test_pr_states_squash_merge_and_head_identity(self):
        for state in ('MERGED', 'CLOSED', 'OPEN'):
            wt = self.worktree(state.lower()); self.commit(wt, state); self.pr(wt, state)
        # A branch name reused after its PR must not inherit its old merged evidence.
        reused = self.worktree('reused'); old = git(reused, 'rev-parse', 'HEAD')
        self.commit(reused, 'new work'); self.pr(reused, 'MERGED', old)
        ancestor = self.worktree('ancestor'); head = git(ancestor, 'rev-parse', 'HEAD')
        future = self.commit(ancestor, 'future'); self.pr(ancestor, 'MERGED', future)
        git(ancestor, 'reset', '--hard', head)
        v = self.rows('--no-pr-days', '99999')
        self.assertEqual(v['merged']['verdict'], 'auto')
        self.assertEqual(v['closed']['verdict'], 'auto')
        self.assertEqual(v['open']['verdict'], 'review')
        self.assertNotEqual(v['reused']['verdict'], 'auto')
        self.assertEqual(v['ancestor']['verdict'], 'auto')
        self.assertEqual(self.calls.read_text().splitlines().count('gh'), 1)

    def test_gh_failure_falls_back_to_git_with_warning(self):
        self.binary('gh', 'raise SystemExit(1)\n')
        self.worktree('merged'); unmerged = self.worktree('unmerged'); self.commit(unmerged)
        data = self.scan()
        self.assertTrue(data['warnings'])
        v={Path(r['path']).name:r for r in data['worktrees']}
        self.assertEqual(v['merged']['verdict'], 'auto')
        self.assertNotEqual(v['unmerged']['verdict'], 'auto')

    def test_truncated_pr_results_keep_matches_without_claiming_no_pr(self):
        merged=self.worktree('bounded-merged'); sha=self.commit(merged,'squash merge')
        unmatched=self.worktree('bounded-unmatched'); self.commit(unmatched,'unpublished')
        self.agent('recent-merged',merged,hours_ago=48)
        prs=[{'headRefName':'other-'+str(i),'headRefOid':sha,'state':'CLOSED'} for i in range(999)]
        prs.append({'headRefName':merged.name,'headRefOid':sha,'state':'MERGED'})
        self.prs.write_text(json.dumps(prs))
        report=self.scan(); rows={Path(r['path']).name:r for r in report['worktrees']}
        self.assertTrue(report['warnings'])
        self.assertEqual(rows[merged.name]['verdict'],'auto')
        self.assertNotEqual(rows[unmatched.name]['verdict'],'auto')

    def test_truncated_pr_targeted_lookup_classifies_unmatched_branch(self):
        merged=self.worktree('target-merged'); sha=self.commit(merged,'squash merge')
        prs=[{'headRefName':'other-'+str(i),'headRefOid':sha,'state':'CLOSED'} for i in range(1000)]
        prs.append({'headRefName':merged.name,'headRefOid':sha,'state':'MERGED'})
        self.prs.write_text(json.dumps(prs))
        report=self.scan('--no-pr-days','99999')
        row={Path(r['path']).name:r for r in report['worktrees']}[merged.name]
        self.assertEqual(row['verdict'],'auto')
        self.assertIn('resolved 1 unmatched branches', ' '.join(report['warnings']))
        self.assertEqual(self.gh_targets.read_text().splitlines(),[merged.name])

    def test_targeted_pr_failure_uses_git_only_with_warning(self):
        merged=self.worktree('target-fail'); sha=self.commit(merged,'squash merge')
        prs=[{'headRefName':'other-'+str(i),'headRefOid':sha,'state':'CLOSED'} for i in range(1000)]
        self.prs.write_text(json.dumps(prs))
        self.binary('gh', """import os, pathlib, sys
with pathlib.Path(os.environ['FAKE_CALLS']).open('a') as f: f.write('gh\\n')
if '--head' in sys.argv: raise SystemExit(1)
print(pathlib.Path(os.environ['FAKE_PRS']).read_text())
""")
        report=self.scan('--no-pr-days','99999')
        row={Path(r['path']).name:r for r in report['worktrees']}[merged.name]
        self.assertNotEqual(row['verdict'],'auto')
        self.assertTrue(any('targeted PR lookup failed' in warning for warning in report['warnings']))

    def test_targeted_pr_lookup_cap_is_50(self):
        trees=[self.worktree('cap-'+str(i)) for i in range(51)]
        sha=git(trees[0],'rev-parse','HEAD')
        self.prs.write_text(json.dumps([{'headRefName':'other-'+str(i),'headRefOid':sha,'state':'CLOSED'} for i in range(1000)]))
        report=self.scan()
        self.assertEqual(len(self.gh_targets.read_text().splitlines()),50)
        self.assertTrue(any('cap reached at 50' in warning for warning in report['warnings']))

    def test_complete_pr_results_do_not_make_targeted_calls(self):
        self.worktree('complete')
        self.scan()
        self.assertFalse(self.gh_targets.exists())

    def test_disposable_overlay_and_path_matching(self):
        # Overlay lives on the canonical checkout; shared configuration follows repo entry.
        (self.repo/'agent-kit.toml').write_text('project="fixture"\ndisposable=["qa-artifacts/**", ".env.local"]\n')
        wt = self.worktree('disposable')
        (wt/'qa-artifacts').mkdir(); (wt/'qa-artifacts/run.txt').write_text('cache')
        (wt/'.env.local').write_text('fixture')
        self.assertEqual(self.rows()['disposable']['verdict'], 'auto')
        (wt/'.env.production').write_text('fixture')
        self.assertNotEqual(self.rows()['disposable']['verdict'], 'auto')

    def test_preserve_overrides_nested_defaults_and_disposable(self):
        (self.repo/'agent-kit.toml').write_text(
            'preserve=["apple/build/releases/**", "CLAUDE.local.md", "keep.tsbuildinfo"]\n'
            'disposable=["apple", "CLAUDE.local.md"]\n')
        wt = self.worktree('preserved')
        with (self.repo/'.git/info/exclude').open('a') as exclude:
            exclude.write('apple/\n')
        (wt/'apple/build/releases').mkdir(parents=True)
        for name in ('apple/build/releases/evidence', 'apple/build/cache', 'CLAUDE.local.md', 'keep.tsbuildinfo'):
            (wt/name).write_text('fixture')
        row = self.rows('--disposable-details')[wt.name]
        self.assertEqual(row['ignored_data'], ['CLAUDE.local.md', 'apple/build/releases/evidence', 'keep.tsbuildinfo'])
        self.assertIn('apple/build/cache', row['disposable_ignored'])

    def test_no_pr_requires_durable_commits(self):
        wt = self.worktree('local-only')
        self.commit(wt)
        row = self.rows()[wt.name]
        self.assertEqual(row['verdict'], 'review')
        self.assertIn('unpushed commits without PR', row['reasons'])
        git(wt, 'push', '-q', 'origin', 'HEAD:local-only')
        self.assertEqual(self.rows()[wt.name]['verdict'], 'auto')

    def test_conditional_disposal_hashes_without_outputting_contents(self):
        (self.repo/'agent-kit.toml').write_text(
            'disposable_if_identical=[".env.local"]\ndisposable=[".env*"]\n')
        wt = self.worktree('env-copy')
        (self.repo/'.env.local').write_bytes(b'private-main\x00')
        (wt/'.env.local').write_bytes(b'private-main\x00')
        self.assertEqual(self.rows()[wt.name]['verdict'], 'auto')
        (wt/'.env.local').write_bytes(b'private-copy\x00')
        result = self.cli(self.repo, '--json')
        self.assertNotIn('private-', result.stdout+result.stderr)
        row = json.loads(result.stdout)['worktrees'][0]
        self.assertEqual(row['ignored_data'], ['.env.local'])
        self.assertEqual(row['verdict'], 'review')

    def test_process_cwd_and_lookup_failure_block_abandonment(self):
        wt = self.worktree('process-cwd')
        (wt/'logs').mkdir()
        record = 'p1\x00\nfcwd\x00n'+str(wt/'logs')+'\x00'
        self.binary('lsof', f'print({record!r})')
        self.assertIn('process cwd inside worktree', self.rows()[wt.name]['blockers'])
        self.assertNotEqual(self.abandon(wt, '--dry-run', ok=False).returncode, 0)
        self.binary('lsof', 'raise SystemExit(1)')
        self.assertIn('cannot verify processes', self.rows()[wt.name]['blockers'])
        self.assertNotEqual(self.abandon(wt, '--dry-run', ok=False).returncode, 0)

    def test_no_pr_local_merge_can_contain_unique_work(self):
        wt = self.worktree('local-merge')
        local_head = self.commit(wt, 'equivalent patch')
        base_head = self.commit(self.repo, 'equivalent patch', old=False)
        git(self.repo, 'push', '-q', 'origin', 'main')
        self.assertEqual(self.rows()[wt.name]['verdict'], 'auto')
        tree = git(wt, 'rev-parse', 'HEAD^{tree}')
        merge = git(wt, 'commit-tree', tree, '-p', local_head, '-p', base_head,
                    '-m', 'local merge', env=self.old_env)
        git(wt, 'reset', '--hard', merge)
        self.assertIn('unpushed commits without PR', self.rows()[wt.name]['reasons'])

    def test_remote_mounts_are_excluded_and_block_only_affected_worktrees(self):
        local = self.worktree('local')
        remote = self.worktree('remote with spaces', detached=True)
        mount_row = (f'server on {remote} (smbfs, nobrowse)' if sys.platform == 'darwin'
                     else f'server on {remote} type smbfs (rw)')
        self.binary('mount', f'print({mount_row!r})')
        warning = (f"lsof: WARNING: can't stat() smbfs file system {remote}\n"
                   '      Output information may be incomplete.\n'
                   '      assuming "dev=123" from mount table\n')
        def lsof(cwd='/', diagnostic=warning):
            record = 'p1\x00\nfcwd\x00n'+str(cwd)+'\x00'
            self.binary('lsof', f"""import sys
assert '-b' in sys.argv or sys.argv[sys.argv.index('-e')+1] == {str(remote)!r}
print({record!r})
sys.stderr.write({diagnostic!r})
""")

        lsof()
        rows = self.rows()
        self.assertEqual(rows[local.name]['verdict'], 'auto')
        self.assertIn('cannot verify processes', rows[remote.name]['blockers'])
        self.assertNotEqual(self.abandon(remote, '--dry-run', ok=False).returncode, 0)
        lsof(local)
        self.assertIn('process cwd inside worktree', self.rows()[local.name]['blockers'])
        lsof(diagnostic=warning+'lsof: unexpected lookup failure\n')
        self.assertIn('cannot verify processes', self.rows()[local.name]['blockers'])
        self.binary('mount', 'raise SystemExit(1)')
        self.assertIn('cannot verify processes', self.rows()[local.name]['blockers'])

    def test_process_lookup_rejects_warnings_and_incomplete_records(self):
        wt = self.worktree('unknown-processes')
        for script in (
            "print('p1')",
            "import sys; print('p1\\0\\nfcwd\\0n/\\0'); print('incomplete', file=sys.stderr)",
        ):
            with self.subTest(script=script):
                self.binary('lsof', script)
                self.assertIn('cannot verify processes', self.rows()[wt.name]['blockers'])

    def test_process_rechecks_block_immediately_before_archive(self):
        wt = self.worktree('late-process')
        self.spaces.write_text(json.dumps([{'workspaceId': 'wks_late', 'cwd': str(wt)}]))
        counter = self.base/'lsof-count'
        for abandoned, late in ((False, 2), (True, 2), (True, 3)):
            with self.subTest(abandoned=abandoned, late=late):
                counter.unlink(missing_ok=True)
                self.binary('lsof', f"""from pathlib import Path
import sys
if '+D' in sys.argv:
    sys.exit(1)
p = Path({str(counter)!r})
count = int(p.read_text()) + 1 if p.exists() else 1
p.write_text(str(count))
cwd = {str(wt)!r} if count >= {late} else '/'
print('p1\\0\\nfcwd\\0n'+cwd+'\\0')
""")
                result = (self.abandon(wt, '--json', ok=False) if abandoned else
                          self.cli(self.repo, '--archive', '--audit-log', self.audit, '--json', ok=False))
                self.assertEqual(result.returncode, 1, result.stdout+result.stderr)
                self.assertIn('process cwd inside worktree', result.stdout)
                self.assertTrue(wt.is_dir())
                self.assertNotIn('["workspace", "archive", "wks_late"]', self.calls.read_text())

    def test_abandoned_does_not_snapshot_ignored_conditional_copy_of_staged_deletion(self):
        wt = self.worktree('ignored-secret')
        (self.repo/'agent-kit.toml').write_text('disposable_if_identical=[".env.local"]\n')
        secret = wt/'.env.local'
        secret.write_text('old tracked fixture')
        git(wt, 'add', '-f', '.env.local')
        git(wt, 'commit', '-qm', 'track fixture', env=self.old_env)
        git(wt, 'rm', '--cached', '.env.local')
        secret.write_text('private copy')
        result = self.abandon(wt, '--discard', '.env.local', '--json', ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn('cannot snapshot conditionally disposable ignored file: .env.local', result.stdout)
        self.assertNotIn('private copy', result.stdout+result.stderr+self.audit.read_text())
        self.assertEqual(git(wt, 'for-each-ref', 'refs/agent-kit/abandoned'), '')

    def test_error_isolation_and_detached_reachability(self):
        good = self.worktree('good'); bad = self.worktree('bad')
        (bad/'.git').write_text('gitdir: /missing/janitor-test-git\n')
        detached = self.worktree('detached', detached=True); self.commit(detached)
        result=self.cli(self.repo,'--json',ok=False)
        self.assertEqual(result.returncode,0)
        v={Path(r['path']).name:r for r in json.loads(result.stdout)['worktrees']}
        self.assertEqual(v['good']['verdict'], 'auto')
        self.assertEqual(v['bad']['verdict'], 'error')
        self.assertNotEqual(v['detached']['verdict'], 'auto')

    def test_dry_run_and_cap_with_no_force(self):
        for n in range(3): self.worktree(f'clean{n}')
        self.scan('--archive', '--dry-run', '--limit', '1', '--audit-log', self.audit)
        self.assertTrue(all((self.base/f'clean{n}').exists() for n in range(3)))
        self.assertFalse(self.audit.exists())
        self.scan('--archive', '--limit', '1', '--audit-log', self.audit)
        self.assertEqual(sum((self.base/f'clean{n}').exists() for n in range(3)), 2)
        records=[json.loads(s) for s in self.audit.read_text().splitlines()]
        self.assertEqual(sum(r['outcome']=='archived' for r in records),1)
        self.assertIn('test-actor', json.dumps(records))

    def test_workspace_uses_paseo_and_audits(self):
        wt=self.worktree('owned')
        self.spaces.write_text(json.dumps([{'cwd':str(wt),'workspaceId':'wks_fixture'}]))
        self.agent('idle-worker', wt, status='idle', hours_ago=240, workspace='wks_fixture')
        result = self.cli(self.repo, '--archive', '--json', '--audit-log', self.audit, ok=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn('["workspace", "archive", "wks_fixture"]', self.calls.read_text(), result.stdout)
        self.assertTrue(wt.exists())  # Fake archive records argv, deliberately never deletes.
        action = json.loads(self.audit.read_text().splitlines()[-1])
        self.assertEqual(action['archive_agents'], [{'id': 'idle-worker', 'title': 'idle-worker'}])
        self.assertIn(action['recovery_ref'], action['recovery'])

    def test_abandoned_snapshot_recovers_staged_unstaged_untracked_without_head_move(self):
        wt=self.worktree('snapshot'); before=git(wt,'rev-parse','HEAD')
        (wt/'tracked.txt').write_text('staged\n'); git(wt,'add','tracked.txt')
        (wt/'tracked.txt').write_text('latest\n'); (wt/'new.txt').write_text('untracked\n')
        self.abandon(wt)
        refs=git(self.repo,'for-each-ref','--format=%(refname)','refs/agent-kit/abandoned/').splitlines()
        self.assertEqual(len(refs),1)
        self.assertEqual(git(self.repo,'rev-parse','snapshot'), before)
        self.assertEqual(git(self.repo,'show',refs[0]+':tracked.txt'),'latest')
        self.assertEqual(git(self.repo,'show',refs[0]+':new.txt'),'untracked')
        self.assertEqual(git(self.repo,'show',refs[0]+'^:tracked.txt'),'staged')
        recovered=self.base/'recovered'; git(self.repo,'worktree','add','-b','rescue',str(recovered),refs[0])
        self.assertEqual((recovered/'new.txt').read_text(),'untracked\n')
        self.assertFalse(wt.exists())

    def test_snapshot_preserves_new_ignored_force_added_file_latest_content(self):
        wt=self.worktree('ignored-staged')
        (wt/'.env.local').write_text('staged fixture')
        git(wt,'add','-f','.env.local')
        (wt/'.env.local').write_text('latest fixture')
        self.abandon(wt)
        ref=git(self.repo,'for-each-ref','--format=%(refname)','refs/agent-kit/abandoned/')
        self.assertEqual(git(self.repo,'show',ref+':.env.local'),'latest fixture')
        self.assertEqual(git(self.repo,'show',ref+'^:.env.local'),'staged fixture')

    def test_same_branch_open_pr_blocks_local_ahead_head(self):
        wt=self.worktree('open-ahead'); self.pr(wt,'OPEN'); self.commit(wt,'not yet pushed')
        row=self.rows()['open-ahead']
        self.assertNotEqual(row['verdict'],'auto')
        self.assertTrue(any('open' in s.lower() for s in row['reasons']))

    def test_abandoned_detached_gets_recovery_ref(self):
        wt=self.worktree('detached', detached=True); head=self.commit(wt)
        out=self.abandon(wt).stdout
        refs=git(self.repo,'for-each-ref','--format=%(refname)','refs/agent-kit/abandoned/').splitlines()
        self.assertEqual(len(refs),1)
        git(self.repo,'merge-base','--is-ancestor',head,refs[0])
        self.assertIn(refs[0],out)

    def test_abandoned_does_not_prune_other_broken_worktrees(self):
        selected = self.worktree('alpha')
        broken = self.worktree('beta', detached=True)
        head = self.commit(broken)
        git(self.repo, 'update-ref', 'refs/agent-kit/abandoned/beta-retained', head)
        metadata = self.marker(broken).parent
        before = (metadata/'HEAD').read_bytes()
        (broken/'.git').unlink()
        git(self.repo, 'config', 'gc.worktreePruneExpire', 'now')

        self.abandon(selected)

        self.assertFalse(selected.exists())
        self.assertIn(str(broken), git(self.repo, 'worktree', 'list', '--porcelain'))
        self.assertEqual((metadata/'HEAD').read_bytes(), before)
        self.assertEqual(git(self.repo, 'rev-parse', 'refs/agent-kit/abandoned/beta-retained'), head)

    def test_abandoned_recovers_missing_git_link_and_discards_verified_untracked_output(self):
        from generate import section
        tree = self.worktree('missing-link', detached=True)
        self.commit(tree)
        metadata = self.marker(tree).parent
        output = tree/'CLAUDE.local.md'
        output.write_text(section('', 'synced instructions'))
        replaced = tree/'AGENTS.override.md'
        replaced.write_text('committed override')
        git(tree, 'add', replaced.name)
        git(tree, 'commit', '-qm', 'track the previous override')
        head = git(tree, 'rev-parse', 'HEAD')
        git(tree, 'rm', replaced.name)
        replaced.write_text(section('', 'synced replacement'))
        self.record_sync(tree, [output.name, replaced.name], mode='private')
        (self.repo/'.git/info/exclude').write_text('')
        self.assertIn('?? CLAUDE.local.md', git(tree, 'status', '--porcelain'))
        (tree/'notes.txt').write_text('user notes')
        (tree/'.git').unlink()

        registry = self.base/'config'/'repos.toml'
        registry.parent.mkdir()
        registry.write_text(f'[repos.{json.dumps(str(self.repo/".git"))}]\n'
                            f'repo = {json.dumps(str(self.repo))}\nmode = "shared"\n')
        (self.repo/'agent-kit.toml').write_text('project = "alpha"\n')
        preview = self.abandon(tree, '--dry-run', '--json')
        self.assertEqual(json.loads(preview.stdout)['worktrees'][0]['action'], 'would-archive')
        self.assertFalse((tree/'.git').exists())
        self.assertEqual(git(self.repo, 'for-each-ref', 'refs/agent-kit/abandoned'), '')
        result = self.abandon(tree, '--repo', self.repo, '--json')
        row = json.loads(result.stdout)['worktrees'][0]
        self.assertEqual(row['action'], 'archived')
        self.assertFalse(tree.exists())
        self.assertFalse(metadata.exists())
        self.assertEqual(git(self.repo, 'rev-parse', row['recorded_head_ref']), head)
        self.assertEqual(git(self.repo, 'show', row['recovery_ref']+':notes.txt'), 'user notes')
        recovered = git(self.repo, 'ls-tree', '--name-only', row['recovery_ref']).splitlines()
        self.assertNotIn(output.name, recovered)
        self.assertNotIn(replaced.name, recovered)

    def test_missing_link_archive_respects_primary_preservation_policy_and_board_hold(self):
        (self.repo/'agent-kit.toml').write_text('preserve = [".venv/keep.txt"]\n')
        tree = self.worktree('held-broken')
        self.board('add', 'Cleanup decision', '--deliverable', 'cleanup')
        self.board('ask', 'cleanup', 'Keep the worktree?', '--id', 'q-keep')
        self.cli('keep-until', tree, 'cleanup/q-keep')
        (tree/'.venv').mkdir()
        keep = tree/'.venv'/'keep.txt'
        keep.write_text('preserved')
        (tree/'.git').unlink()

        blocked = self.abandon(tree, '--repo', self.repo/'.git', ok=False)
        self.assertIn('active keep-until hold', blocked.stdout)
        self.board('answer', 'cleanup', 'q-keep', '--text', 'Done')
        blocked = self.abandon(tree, '--repo', self.repo/'.git', ok=False)
        self.assertIn('ignored data requires', blocked.stdout)
        self.assertEqual(keep.read_text(), 'preserved')
        self.assertFalse((tree/'.git').exists())
        self.abandon(tree, '--repo', self.repo/'.git', '--discard', '.venv/keep.txt')
        self.assertFalse(tree.exists())

    def test_missing_link_archive_rejects_a_redirected_registration(self):
        tree = self.worktree('redirected')
        unrelated = self.base/'unrelated'
        unrelated.mkdir()
        (unrelated/'notes.txt').write_text('preserve unrelated files')
        (tree/'.git').unlink()
        tree.rename(self.base/'original')
        tree.symlink_to(unrelated, target_is_directory=True)

        result = self.abandon(tree, '--repo', self.repo, ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('redirected through a symlink', result.stdout+result.stderr)
        self.assertEqual((unrelated/'notes.txt').read_text(), 'preserve unrelated files')
        self.assertFalse((unrelated/'.git').exists())

    def test_missing_link_archive_requires_repo_when_registrations_disagree(self):
        tree = self.worktree('reused')
        (tree/'.git').unlink()
        tree.rename(self.base/'old-checkout')
        beta = self.base/'beta'
        git(self.base, 'clone', '-q', str(self.repo), str(beta))
        git(beta, 'worktree', 'add', '--detach', str(tree), 'HEAD')
        (tree/'notes.txt').write_text('keep the second checkout')
        (tree/'.git').unlink()
        registry = self.base/'config'/'repos.toml'
        registry.parent.mkdir()
        registry.write_text(f'[repos.{json.dumps(str(beta/".git"))}]\n'
                            f'repo = {json.dumps(str(beta))}\nmode = "shared"\n')
        (beta/'agent-kit.toml').write_text('project = "beta"\n')
        repositories = (self.repo, beta)
        registrations = [git(repo, 'worktree', 'list', '--porcelain') for repo in repositories]

        rejected = self.abandon(tree, '--json', cwd=self.repo, ok=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn('multiple repositories register this worktree path; pass --repo', rejected.stdout)
        self.assertFalse((tree/'.git').exists())
        self.assertFalse(self.audit.exists())
        self.assertEqual((tree/'notes.txt').read_text(), 'keep the second checkout')
        for repo, registration in zip(repositories, registrations):
            self.assertEqual(git(repo, 'worktree', 'list', '--porcelain'), registration)
            self.assertEqual(git(repo, 'for-each-ref', 'refs/agent-kit/abandoned'), '')
        self.abandon(tree, '--repo', beta, '--dry-run', cwd=self.repo)

    def test_abandoned_refuses_blockers_and_unknown_ignored_unless_discarded(self):
        busy=self.worktree('busy'); self.agent('busy',busy,status='running')
        self.assertNotEqual(self.abandon(busy,ok=False).returncode,0)
        unknown=self.worktree('unknown'); (unknown/'logs').mkdir(); (unknown/'logs/run.log').write_text('fixture')
        self.assertNotEqual(self.abandon(unknown,ok=False).returncode,0)
        self.assertTrue(unknown.exists())
        self.assertNotEqual(self.abandon(unknown,'--discard','other/**',ok=False).returncode,0)
        # Git remove without --force refuses ignored files; owned removal is fake here.
        self.spaces.write_text(json.dumps([{'cwd':str(unknown),'workspaceId':'wks_discard'}]))
        self.abandon(unknown,'--discard','logs/**')
        self.assertIn('wks_discard',self.calls.read_text())

    def test_abandoned_dry_run_does_not_create_snapshot(self):
        wt=self.worktree('dry'); (wt/'notes').write_text('fixture')
        self.abandon(wt,'--dry-run')
        self.assertTrue(wt.exists())
        self.assertEqual(git(self.repo,'for-each-ref','refs/agent-kit/abandoned/'),'')
        self.assertFalse(self.audit.exists())

    def test_snapshot_recheck_detects_same_path_content_change(self):
        wt=self.worktree('snapshot-race'); (wt/'tracked.txt').write_text('snapshot content')
        self.spaces.write_text(json.dumps([{'cwd':str(wt),'workspaceId':'wks_race'}]))
        real_git=shutil.which('git')
        self.binary('git', f"""import pathlib, subprocess, sys
result=subprocess.run([{real_git!r}]+sys.argv[1:])
if 'update-ref' in sys.argv and any('refs/agent-kit/abandoned/' in a for a in sys.argv):
    pathlib.Path({str(wt/'tracked.txt')!r}).write_text('new content during snapshot')
raise SystemExit(result.returncode)
""")
        self.assertNotEqual(self.abandon(wt,ok=False).returncode,0)
        self.assertEqual((wt/'tracked.txt').read_text(),'new content during snapshot')
        self.assertNotIn('["workspace", "archive", "wks_race"]',self.calls.read_text())

    def test_hidden_index_changes_block_archive(self):
        wt=self.worktree('assume-unchanged')
        git(wt,'update-index','--assume-unchanged','tracked.txt')
        (wt/'tracked.txt').write_text('hidden change')
        self.assertNotEqual(self.rows()['assume-unchanged']['verdict'],'auto')
        self.assertNotEqual(self.abandon(wt,ok=False).returncode,0)
        self.assertEqual((wt/'tracked.txt').read_text(),'hidden change')

    def test_refused_abandoned_dry_run_does_not_audit(self):
        wt=self.worktree('refused-preview'); (wt/'.env.local').write_text('fixture')
        self.assertNotEqual(self.abandon(wt,'--dry-run',ok=False).returncode,0)
        self.assertFalse(self.audit.exists())

    def test_abandoned_refuses_untracked_nested_repository(self):
        wt=self.worktree('embedded'); nested=wt/'nested'; nested.mkdir()
        git(nested,'init','-q','-b','main')
        (nested/'inner.txt').write_text('inner original'); git(nested,'add','.')
        git(nested,'commit','-qm','inner')
        (nested/'inner.txt').write_text('valuable inner modification')
        self.spaces.write_text(json.dumps([{'cwd':str(wt),'workspaceId':'wks_nested'}]))
        self.assertNotEqual(self.abandon(wt,ok=False).returncode,0)
        self.assertEqual((nested/'inner.txt').read_text(),'valuable inner modification')
        self.assertNotIn('["workspace", "archive", "wks_nested"]',self.calls.read_text())

    def test_pr_and_no_pr_quiet_thresholds(self):
        merged=self.worktree('threshold-merged'); self.pr(merged,'MERGED')
        no_pr=self.worktree('threshold-no-pr')
        self.agent('m',merged,hours_ago=48); self.agent('n',no_pr,hours_ago=48)
        v=self.rows()
        self.assertEqual(v['threshold-merged']['verdict'],'auto')
        self.assertEqual(v['threshold-no-pr']['verdict'],'keep')
        v=self.rows('--auto-hours','72','--no-pr-days','1','--review-days','1')
        self.assertEqual(v['threshold-merged']['verdict'],'review')
        self.assertEqual(v['threshold-no-pr']['verdict'],'auto')

    def test_refuses_main_checkout_and_unknown_path(self):
        self.assertNotEqual(self.abandon(self.repo,ok=False).returncode,0)
        self.assertNotEqual(self.abandon(self.base,ok=False).returncode,0)

    def test_auto_rechecks_dirty_state_immediately_before_action(self):
        wt=self.worktree('changed-during-scan')
        real_git=shutil.which('git')
        counter=self.base/'status-count'
        self.binary('git', f"""import os, pathlib, sys
args=sys.argv[1:]
if 'status' in args and {str(wt)!r} in args:
    p=pathlib.Path({str(counter)!r})
    count=int(p.read_text())+1 if p.exists() else 1
    p.write_text(str(count))
    if count>=2: pathlib.Path({str(wt/'late-work.txt')!r}).write_text('new work')
os.execv({real_git!r}, [{real_git!r}]+args)
""")
        self.scan('--archive','--audit-log',self.audit)
        self.assertTrue((wt/'late-work.txt').exists())
        self.assertFalse(self.audit.exists())

    def test_abandoned_audit_failure_preserves_original_work(self):
        wt=self.worktree('audit-failure'); (wt/'notes').write_text('save me')
        self.audit.mkdir()
        self.assertNotEqual(self.abandon(wt,ok=False).returncode,0)
        self.assertEqual((wt/'notes').read_text(),'save me')

    def test_kit_directory_does_not_mask_unknown_ignored_data(self):
        with (self.repo/'.git/info/exclude').open('a') as f: f.write('/.claude/\n')
        wt=self.worktree('mixed-kit')
        (wt/'.claude/skills/agent-kit-lead').mkdir(parents=True)
        (wt/'.claude/skills/agent-kit-lead/SKILL.md').write_text('generated')
        (wt/'.claude/personal-notes').write_text('valuable')
        row=self.rows()['mixed-kit']
        self.assertNotEqual(row['verdict'],'auto')
        self.assertTrue(any('personal-notes' in path for path in row['ignored_data']))

    def test_user_excludes_after_kit_marker_are_not_kit_outputs(self):
        from generate import GUIDE, GUIDE_HEADER
        with (self.repo/'.git/info/exclude').open('a') as f:
            f.write(f'/valuable-private-data\n/{GUIDE}\n')
        wt=self.worktree('custom-exclude'); (wt/'valuable-private-data').write_text('valuable')
        guide = wt/GUIDE
        guide.write_text('Project notes')
        row=self.rows()['custom-exclude']
        self.assertNotEqual(row['verdict'],'auto')
        self.assertIn('valuable-private-data',row['ignored_data'])
        self.assertIn(GUIDE,row['ignored_data'])
        guide.write_text(GUIDE_HEADER+'# Agent-kit guide\n')
        self.assertIn(GUIDE, self.rows('--disposable-details')['custom-exclude']['ignored_data'])
        self.record_sync(wt, [GUIDE], mode='private')
        self.assertNotIn(GUIDE, json.dumps(self.rows('--disposable-details')['custom-exclude']))

    def test_detached_head_with_surviving_ref_requires_remote_ref(self):
        wt=self.worktree('referenced',detached=True); head=self.commit(wt)
        git(self.repo,'update-ref','refs/agent-kit/recoverable',head)
        self.assertEqual(self.rows()['referenced']['verdict'],'review')
        git(wt, 'push', '-q', 'origin', 'HEAD:refs/heads/referenced')
        self.assertEqual(self.rows()['referenced']['verdict'],'auto')

    def test_ownership_discovery_failure_prevents_archive(self):
        wt=self.worktree('safe'); self.binary('paseo','raise SystemExit(1)\n')
        self.scan('--archive','--audit-log',self.audit)
        self.assertTrue(wt.exists())
        self.assertFalse(self.audit.exists())


if __name__ == '__main__':
    unittest.main()
