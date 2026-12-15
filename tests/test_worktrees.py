import datetime as dt
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def git(cwd, *args, env=None):
    result = subprocess.run(['git', '-c', 'user.name=T', '-c', 'user.email=t@example.test', *args],
                            cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class WorktreeTests(unittest.TestCase):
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
else: raise SystemExit(0)
""")
        self.binary('mount', "print("+repr('/dev/local on / (apfs, local)' if sys.platform == 'darwin'
                                         else '/dev/local on / type ext4 (rw)')+")")
        self.binary('lsof', "print('p1\\0\\nfcwd\\0n/\\0')")
        self.env = {**os.environ, 'PASEO_HOME': str(self.paseo), 'PATH': f'{self.bin}:{os.environ["PATH"]}',
                    'FAKE_PRS': str(self.prs), 'FAKE_SPACES': str(self.spaces), 'FAKE_CALLS': str(self.calls),
                    'FAKE_GH_TARGETS': str(self.gh_targets),
                    'AGENT_KIT_CONFIG_HOME': str(self.base/'config'), 'PASEO_AGENT_ID': 'test-actor',
                    'GIT_AUTHOR_NAME': 'T', 'GIT_AUTHOR_EMAIL': 't@example.test',
                    'GIT_COMMITTER_NAME': 'T', 'GIT_COMMITTER_EMAIL': 't@example.test'}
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

    def agent(self, identifier, path, status='closed', hours_ago=48, **labels):
        seen = (dt.datetime.now(dt.timezone.utc)-dt.timedelta(hours=hours_ago)).isoformat()
        (self.paseo/f'agents/{identifier}.json').write_text(json.dumps(
            {'id': identifier, 'cwd': str(path), 'lastStatus': status, 'lastActivityAt': seen,
             'title': identifier, 'labels': labels}))

    def cli(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(ROOT/'sync.py'), 'worktrees', *map(str, args)],
                                env=self.env, capture_output=True, text=True)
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

    def abandon(self, path, *args, ok=True):
        return self.cli('archive', path, '--abandoned', '--reason', 'superseded', '--audit-log', self.audit, *args, ok=ok)

    def test_verdicts_and_ignored_defaults(self):
        self.worktree('clean')
        kit = self.worktree('kit-only')
        (kit/'CLAUDE.local.md').write_text('rules')
        (kit/'.claude/skills/agent-kit-lead').mkdir(parents=True)
        (kit/'.claude/skills/agent-kit-lead/SKILL.md').write_text('x')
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
        tree = self.worktree('quiet')
        (tree/'CLAUDE.local.md').write_text('synced instructions')
        (tree/'.venv').mkdir()
        (tree/'.venv/module').write_text('regenerable')
        row = self.rows()[tree.name]
        self.assertEqual(row['disposable_ignored_count'], 1)
        self.assertNotIn('disposable_ignored', row)
        self.assertNotIn('CLAUDE.local.md', json.dumps(row))
        self.assertIn('.venv/', self.rows('--disposable-details')[tree.name]['disposable_ignored'])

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
        tree = self.worktree('integrated', detached=True)
        other = self.worktree('also-integrated')
        pushed = self.worktree('pushed-only')
        self.commit(pushed)
        git(pushed, 'push', '-q', 'origin', 'HEAD:pushed-only')
        claimed = self.worktree('claimed-merged')
        self.pr(claimed, 'MERGED', self.commit(claimed, 'unique work'))
        running = self.worktree('running')
        self.agent('active', running, status='running')
        head = git(tree, 'rev-parse', 'HEAD')
        flags = ('--archive', '--auto-only', '--only-worktree', str(tree), '--audit-log', self.audit)
        rows = self.rows(*flags, '--dry-run')
        self.assertEqual(rows[tree.name]['action'], 'would-archive')
        self.assertNotIn('action', rows[other.name])
        for path in (pushed, claimed, running):
            self.assertNotEqual(rows[path.name]['verdict'], 'auto')
        self.assertFalse(self.audit.exists())
        self.assertEqual(git(self.repo, 'for-each-ref', 'refs/agent-kit/auto/'), '')

        archived = self.rows(*flags)[tree.name]
        self.assertEqual(archived['action'], 'archived')
        self.assertEqual(git(self.repo, 'rev-parse', archived['recovery_ref']), head)
        self.assertFalse(tree.exists())
        for path in (other, pushed, claimed, running):
            self.assertTrue(path.is_dir())

    def test_auto_only_does_not_treat_whitespace_blind_patch_match_as_merge(self):
        tree = self.worktree('different-indentation')
        head = self.commit(tree, 'if enabled:\n    run()\nnotify()')
        self.commit(self.repo, 'if enabled:\n    run()\n    notify()')
        git(self.repo, 'push', '-q', 'origin', 'HEAD:main')
        self.assertEqual(git(tree, 'cherry', 'origin/main', 'HEAD'), '- '+head)
        rows = self.rows('--archive', '--auto-only', '--dry-run')
        self.assertNotEqual(rows[tree.name]['verdict'], 'auto')
        self.assertNotIn('action', rows[tree.name])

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
        self.scan('--archive','--audit-log',self.audit)
        calls=self.calls.read_text()
        self.assertIn('["workspace", "archive", "wks_fixture"]',calls)
        self.assertTrue(wt.exists())  # Fake archive records argv, deliberately never deletes.
        self.assertTrue(self.audit.exists())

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
        self.assertIn(GUIDE,self.rows('--disposable-details')['custom-exclude']['disposable_ignored'])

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
