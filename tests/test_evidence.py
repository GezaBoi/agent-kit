import contextlib
import io
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import test_worktrees as wt
from test_isolation import IsolatedTestCase
from tools.machine import evidence_directory
from tools import evacuate as ev
from tools import evidence


class EvidenceTests(IsolatedTestCase):
    setUp = wt.WorktreeTests.setUp
    binary = wt.WorktreeTests.binary
    worktree = wt.WorktreeTests.worktree
    agent = wt.WorktreeTests.agent
    cli = wt.WorktreeTests.cli
    scan = wt.WorktreeTests.scan
    rows = wt.WorktreeTests.rows
    def overlay(self, **values):
        data = {'evidence_dir': str(self.base/'evidence'), **values}
        (self.repo/'agent-kit.toml').write_text('\n'.join(k+' = '+json.dumps(v) for k,v in data.items())+'\n')
        return data

    def logs(self, tree):
        (tree/'logs').mkdir(exist_ok=True)
        (tree/'logs/run.txt').write_text('proof')

    def test_expansion_validation(self):
        with patch.dict(os.environ, {'EVIDENCE_TEST': str(self.base)}):
            self.assertEqual(evidence_directory({'evidence_dir':'${EVIDENCE_TEST}/out'}, self.repo), self.base/'out')
        for value in ('relative', '${MISSING_EVIDENCE_TEST}/out', str(self.repo/'logs')):
            with self.assertRaises(ValueError):
                evidence_directory({'evidence_dir':value}, self.repo)
        tree = self.worktree('other')
        with self.assertRaises(ValueError):
            evidence_directory({'evidence_dir':str(tree/'out')}, self.repo)

    def test_evidence_command(self):
        data = self.overlay()
        with patch('tools.evidence.project_context', return_value={'overlay':data}), patch('tools.evidence.Path.cwd', return_value=self.repo):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                evidence.main(['path','delivery','--run','test','--create'])
            target = Path(out.getvalue().strip())
            for directory in (target, target.parent, target.parent.parent):
                self.assertEqual(directory.stat().st_mode & 0o7777, 0o700)
            with self.assertRaises(ValueError):
                evidence.main(['path','../escape'])
        with self.assertRaises(ValueError):
            evidence_directory({}, self.repo)

    def test_existing_evidence_directories_are_private(self):
        parent = self.base/'public-parent'
        root = parent/'evidence'
        target = root/'delivery'/'test'
        target.mkdir(parents=True)
        for directory in (parent, root, target.parent, target):
            directory.chmod(0o755)
        data = self.overlay(evidence_dir=str(root))
        with patch('tools.evidence.project_context', return_value={'overlay': data}), patch('tools.evidence.Path.cwd', return_value=self.repo), contextlib.redirect_stdout(io.StringIO()):
            evidence.main(['path', 'delivery', '--run', 'test', '--create'])
        for directory in (root, target.parent, target):
            self.assertEqual(directory.stat().st_mode & 0o7777, 0o700)
        self.assertEqual(parent.stat().st_mode & 0o7777, 0o755)
        target.rmdir()
        target.symlink_to(parent, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            evidence.private_dirs(target, root)
        self.assertEqual(parent.stat().st_mode & 0o7777, 0o755)

    def test_evacuated_permissions_for_rename_and_copy(self):
        data = self.overlay()
        external = self.base/'external'
        external.mkdir()
        external.chmod(0o755)
        referent = external/'proof.txt'
        referent.write_text('outside')
        referent.chmod(0o644)
        for cross in (False, True):
            with self.subTest(cross=cross):
                tree = self.worktree('permissions-'+str(cross))
                self.logs(tree)
                nested = tree/'logs/nested'
                nested.mkdir()
                (nested/'empty').mkdir()
                (nested/'executable').write_text('proof')
                (nested/'executable').chmod(0o777)
                (tree/'logs/run.txt').chmod(0o644)
                (tree/'logs').chmod(0o755)
                (nested/'link').symlink_to(external, target_is_directory=True)
                before = ev.inventory(tree, ['logs/'], ())
                with patch.dict(os.environ, self.env), patch.object(ev, 'same_device', return_value=not cross):
                    info = self.direct(tree, data)
                destination = Path(info['evidence'])
                self.assertEqual(ev.inventory(destination, ['logs/'], ()), before)
                for path in (destination, *destination.rglob('*')):
                    if not path.is_symlink():
                        self.assertEqual(path.stat().st_mode & 0o7777,
                                         0o700 if path.is_dir() else 0o600)
                self.assertEqual(os.readlink(destination/'logs/nested/link'), str(external))
                self.assertEqual(external.stat().st_mode & 0o7777, 0o755)
                self.assertEqual(referent.stat().st_mode & 0o7777, 0o644)

    def test_rename_manifest_symlink_dry_run(self):
        self.overlay()
        tree = self.worktree('rename')
        self.logs(tree)
        (tree/'logs/link').symlink_to('/nonexistent/external')
        out = self.cli('evacuate', tree, '--dry-run').stdout
        self.assertIn('would evacuate 2 files', out)
        self.assertTrue((tree/'logs/run.txt').exists())
        destination = Path(self.cli('evacuate', tree, '--audit-log', self.audit).stdout.strip())
        self.assertFalse((tree/'logs/run.txt').exists())
        self.assertTrue((destination/'logs/link').is_symlink())
        self.assertIn(' 5 "logs/run.txt"', (destination/'MANIFEST.sha256').read_text())

    def direct(self, tree, data, **options):
        import argparse
        from tools import worktrees as w
        return ev.evacuate(self.repo, w.linked_row(self.repo, tree),
            argparse.Namespace(dry_run=False, audit_log=self.audit, reason='test'), data,
            base='origin/main',kit=set(),prs=[],extra=[],cwds=None, **options)

    def test_copy_and_failure(self):
        data = self.overlay()
        tree = self.worktree('copy')
        self.logs(tree)
        with patch.dict(os.environ,self.env), patch.object(ev,'same_device',return_value=False):
            info = self.direct(tree,data)
        self.assertEqual((Path(info['evidence'])/'logs/run.txt').read_text(),'proof')
        self.assertFalse((tree/'logs/run.txt').exists())
        self.logs(tree)
        original = ev.shutil.copy2
        def corrupt(source,target,**kw):
            original(source,target,**kw)
            Path(target).write_text('corrupt')
        with patch.dict(os.environ,self.env), patch.object(ev,'same_device',return_value=False), patch.object(ev.shutil,'copy2',side_effect=corrupt):
            with self.assertRaisesRegex(ValueError,'verification failed'):
                self.direct(tree,data)
        self.assertEqual((tree/'logs/run.txt').read_text(),'proof')

    def test_secret_and_blockers(self):
        self.overlay()
        tree = self.worktree('secret')
        self.logs(tree)
        (tree/'logs/credentials.json').write_text('sensitive')
        self.assertIn('secret-like',self.cli('evacuate',tree,ok=False).stderr)
        self.assertTrue((tree/'logs/run.txt').exists())
        (tree/'logs/credentials.json').unlink()
        self.agent('active',tree,status='running')
        self.assertIn('blocked',self.cli('evacuate',tree,ok=False).stderr)

    def test_archive_evacuates_unknown_ignored_data_with_manifest(self):
        self.overlay()
        tree = self.worktree('evacuate-and-archive')
        self.logs(tree)
        (tree/'.venv').mkdir()
        (tree/'.venv/module').write_text('regenerable')
        args = ('archive', tree, '--abandoned', '--reason', 'retain evidence',
                '--evacuate', '--audit-log', self.audit, '--json')
        row, = json.loads(self.cli(*args, '--dry-run').stdout)['worktrees']
        self.assertEqual(row['action'], 'would-archive')
        self.assertEqual(row['evacuated_files'], 1)
        self.assertTrue((tree/'logs/run.txt').exists())
        self.assertFalse(self.audit.exists())
        self.assertFalse((self.base/'evidence').exists())

        row, = json.loads(self.cli(*args).stdout)['worktrees']
        destination = Path(row['evidence'])
        self.assertFalse(tree.exists())
        self.assertEqual((destination/'logs/run.txt').read_text(), 'proof')
        self.assertIn('logs/run.txt', (destination/'MANIFEST.sha256').read_text())
        self.assertFalse((destination/'.venv').exists())

    def test_evacuation_refuses_changed_archive_identity_before_moving(self):
        from tools import worktrees as w
        tree = self.worktree('changed-identity')
        self.logs(tree)
        data = self.overlay()
        with patch.dict(os.environ, self.env):
            row = w.linked_row(self.repo, tree)
            with self.assertRaisesRegex(ValueError, 'changed before evacuation'):
                self.direct(tree, data, expected=(row['HEAD'], 'previous-branch', None))
        self.assertTrue((tree/'logs/run.txt').exists())
        self.assertFalse((self.base/'evidence').exists())

    def test_auto_only_never_evacuates_review_candidates(self):
        self.overlay(auto_evacuate=True)
        tree = self.worktree('ignored-evidence')
        self.logs(tree)
        row = self.rows('--archive', '--auto-only', '--audit-log', self.audit)[tree.name]
        self.assertEqual(row['verdict'], 'review')
        self.assertNotIn('action', row)
        self.assertTrue((tree/'logs/run.txt').exists())
        self.assertFalse((self.base/'evidence').exists())
        self.assertFalse(self.audit.exists())

    def test_legacy_auto_evacuate_setting_never_moves_ignored_data(self):
        tree = self.worktree('review-data')
        self.logs(tree)
        self.overlay(auto_evacuate=True)
        for flags in ((), ('--auto-only',)):
            row = self.rows('--archive', '--audit-log', self.audit, *flags)[tree.name]
            self.assertEqual(row['verdict'], 'review')
            self.assertNotIn('action', row)
            self.assertTrue((tree/'logs/run.txt').exists())
            self.assertFalse(self.audit.exists())

    def test_secret_basenames_and_overlay(self):
        tree = self.worktree('nested')
        self.logs(tree)
        for name in ('.env', '.env.production', 'id_rsa', 'certificate.pem'):
            target=tree/'logs'/name
            target.write_text('private')
            with self.assertRaisesRegex(ValueError,'secret-like'):
                ev.inventory(tree,['logs/'],[])
            target.unlink()
        with self.assertRaisesRegex(ValueError,'secret-like'):
            ev.inventory(tree,['logs/'],['logs/run.txt'])

    def test_blocker_recheck_and_space(self):
        data=self.overlay()
        tree=self.worktree('recheck')
        self.logs(tree)
        from tools import worktrees as w
        original=w.discover
        calls=0
        def discovery(**kw):
            nonlocal calls
            calls+=1
            if calls==2:
                return {},{},['new blocker']
            return original(**kw)
        with patch.dict(os.environ,self.env), patch.object(w,'discover',side_effect=discovery):
            with self.assertRaisesRegex(ValueError,'new blocker'):
                self.direct(tree,data)
        self.assertEqual((tree/'logs/run.txt').read_text(),'proof')
        import collections
        usage=collections.namedtuple('Usage','total used free')(100,100,0)
        with patch.dict(os.environ,self.env), patch.object(ev,'same_device',return_value=False), patch.object(ev.shutil,'disk_usage',return_value=usage):
            with self.assertRaisesRegex(ValueError,'insufficient free space'):
                self.direct(tree,data)
        self.assertTrue((tree/'logs/run.txt').exists())

    def test_disposable_environments_and_provenance(self):
        from tools import worktrees as w
        data=self.overlay()
        tree=self.worktree('envs')
        self.logs(tree)
        for component in ('uv-cache','.uv-cache','site-packages','__pypackages__','.venv','venv'):
            target=tree/'logs'/component
            target.mkdir()
            (target/'module.so').write_bytes(b'x'*100)
            self.assertTrue(w.is_disposable('logs/'+component+'/module.so',[]))
        (tree/'uv.lock').write_text('locked')
        git = wt.git
        git(tree,'add','uv.lock')
        git(tree,'commit','-qm','lock')
        with patch.dict(os.environ,self.env):
            info=self.direct(tree,data)
        self.assertEqual(info['evacuated_bytes'],5)
        self.assertEqual(info['discarded_bytes'],600)
        manifest=(Path(info['evidence'])/'MANIFEST.sha256').read_text()
        self.assertIn('discarded: reproducible environment',manifest)
        self.assertIn('"lockfile": "uv.lock"',manifest)
        self.assertTrue((tree/'logs/.venv/module.so').exists())
        remaining=w.ignored_paths(tree,['logs/'],set(),[],preserve=['logs/.venv/**'])
        self.assertTrue(any('.venv' in name for name in remaining[0]))

    def test_blocked_dry_run_reports_sizes_and_explicit_archive(self):
        self.overlay(auto_evacuate=True)
        tree=self.worktree('blocked-plan')
        self.logs(tree)
        (tree/'logs/.env.production').write_text('private')
        result=self.cli('evacuate',tree,'--dry-run',ok=False)
        self.assertNotEqual(result.returncode,0)
        self.assertIn('blocked:',result.stdout)
        self.assertIn('would evacuate 2 files',result.stdout)
        self.assertTrue((tree/'logs/.env.production').exists())
        (tree/'logs/.env.production').unlink()
        result=self.cli('archive',tree,'--abandoned','--reason','retain evidence','--evacuate','--json',
                        '--audit-log', self.audit)
        row=json.loads(result.stdout)['worktrees'][0]
        self.assertEqual(row['action'],'archived')
        self.assertFalse(tree.exists())
        self.assertEqual((Path(row['evidence'])/'logs/run.txt').read_text(),'proof')


    def test_secret_templates_and_ssh_names(self):
        tree=self.worktree('templates')
        self.logs(tree)
        for name in ('.env.example','.env.sample','.env.template','id_transition.py'):
            (tree/'logs'/name).write_text('code')
        self.assertEqual(len(ev.inventory(tree,['logs/'],[])),5)
        for name in ('id_rsa','id_dsa.pub','id_ecdsa_backup','id_ed25519','.env.local'):
            target=tree/'logs'/name
            target.write_text('key')
            with self.assertRaisesRegex(ValueError,'secret-like'):
                ev.inventory(tree,['logs/'],[])
            target.unlink()
        with self.assertRaisesRegex(ValueError,'secret-like'):
            ev.inventory(tree,['logs/'],['logs/.env.example'])


    def test_secret_patterns_only_file_and_link_basenames(self):
        tree=self.worktree('secret-dirs')
        self.logs(tree)
        directory=tree/'logs/test_secrets_are_redacted_befo0'
        directory.mkdir()
        (directory/'proof.json').write_text('safe')
        self.assertEqual(len(ev.inventory(tree,['logs/'],[])),2)
        for name in ('secret.json','credentials.yaml'):
            target=directory/name
            target.write_text('sensitive')
            with self.assertRaisesRegex(ValueError,'secret-like'):
                ev.inventory(tree,['logs/'],[])
            target.unlink()
        (directory/'secret-link').symlink_to('proof.json')
        (directory/'credentials-link').symlink_to('/outside/.env')
        self.assertEqual(len(ev.inventory(tree,['logs/'],[])),4)
        with self.assertRaisesRegex(ValueError,'secret-like'):
            ev.inventory(tree,['logs/'],['logs/**/secret-link'])
