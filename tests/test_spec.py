import json, sys, os
from unittest.mock import patch
from test_kit import KitTests as _Fixture, run, ROOT, generate
from test_isolation import IsolatedTestCase
from tools import machine


class SpecTests(IsolatedTestCase):
    setUpClass = _Fixture.setUpClass
    tearDownClass = _Fixture.tearDownClass
    setUp = _Fixture.setUp
    def spec(self, *args, ok=True):
        return run(sys.executable, ROOT/'sync.py', 'spec-hygiene', *args,
                   cwd=self.repo, env=self.env, ok=ok)

    def commit(self, message='Changes'):
        run('git', 'add', '.', cwd=self.repo)
        run('git', '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
            'commit', '-m', message, cwd=self.repo)

    def test_spec_overlay_validation(self):
        self.assertEqual(machine.spec({})['changes_dir'], 'openspec/changes')
        self.assertEqual(machine.spec({'spec': {'tool': 'openspec'}})['archive_dir'],
                         'openspec/changes/archive')
        self.assertEqual(machine.spec({'spec': {'tool': 'toolx', 'changes_dir': 'specs', 'tasks_file': 'work.md'}}),
                         {'tool': 'toolx', 'changes_dir': 'specs', 'archive_dir': 'specs/archive',
                          'tasks_file': 'work.md', 'delivery_actions': machine.DEFAULT_DELIVERY_ACTIONS})
        for value in (False, [], {'unknown': 1}, {'tool': 2}, {'changes_dir': '../specs'},
                      {'tool': 'x', 'delivery_actions': 'deploy'}, {'tool': 'x', 'delivery_actions': ['']},
                      {'tool': 'x', 'delivery_actions': [2]}, {'tool': 'x', 'archive_dir': '/archive'}, {'tool': 'x', 'tasks_file': ''}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                machine.spec({'spec': value})

    def test_classes_and_delivery_detection(self):
        from tools.spec_hygiene import classify, delivery_step
        self.assertEqual(classify(0, 0), 'no-tasks')
        self.assertEqual(classify(0, 3), 'not-started')
        self.assertEqual(classify(2, 0), 'complete-unarchived')
        self.assertEqual(classify(1, 2, 2), 'delivery-only')
        self.assertEqual(classify(4, 1), 'mostly-done')
        self.assertEqual(classify(3, 2), 'partial')
        for text in machine.DEFAULT_DELIVERY_ACTIONS + ['Create pull request', 'Run CI', 'Deploy to prod']:
            self.assertTrue(delivery_step(text), text)
        for text in ('Implement deploy retries', 'Test push notification delivery',
                     'Add merge conflict handling', 'Implement endpoint', 'merger logic', 'deployment tests'):
            self.assertFalse(delivery_step(text), text)
        self.assertTrue(delivery_step('Publish package', ['publish']))
        self.assertFalse(delivery_step('Deploy to prod', ['publish']))

    def test_ref_reading_and_archive_exclusion(self):
        changes = self.repo/'openspec/changes'
        for name, body in {'done':'- [x] finished\n', 'active':'- [ ] Implement\n',
                           'archive/old':'- [ ] archived\n'}.items():
            directory = changes/name
            directory.mkdir(parents=True)
            (directory/'tasks.md').write_text(body)
        self.commit('Initial changes')
        (changes/'active'/'tasks.md').write_text('- [x] Implement\n')
        result = json.loads(self.spec('--json').stdout)
        self.assertNotIn('archive', [item['name'] for item in result['changes']])
        self.assertEqual(next(item for item in result['changes'] if item['name']=='active')['class'],
                         'complete-unarchived')
        historical = json.loads(self.spec('--json', '--ref', 'HEAD').stdout)
        self.assertEqual(next(item for item in historical['changes'] if item['name']=='active')['unticked'], 1)

    def test_cli_errors_and_human_summary(self):
        self.assertEqual(self.spec('--ref', 'missing-ref', ok=False).returncode, 2)
        self.assertIn('no [spec] table', self.spec().stdout)

    def test_rendering_general_and_opt_in_rules(self):
        config = self.repo/'agent-kit.toml'
        config.write_text((ROOT/'core/templates/agent-kit.toml').read_text())
        before = generate.outputs(self.repo, ROOT, config)
        roles = ('lead', 'implementer', 'reviewer', 'risk-reviewer')
        config.write_text(config.read_text()+'\n[spec]\ntool="openspec"\n')
        after = generate.outputs(self.repo, ROOT, config)
        for tool in generate.SKILL_DIRS:
            for role in roles:
                with self.subTest(tool=tool, role=role):
                    skill = generate.skill_path(tool, role)
                    self.assertNotIn('Spec tool', before[skill])
                    self.assertIn('openspec' if role in ('lead', 'implementer') else 'Spec scenarios', after[skill])
                    if role == 'lead':
                        self.assertIn('scenario', before[skill].lower())
                        self.assertIn('Patch', before[skill])
                        self.assertIn('Given/When/Then', after[skill])
                    else:
                        self.assertNotIn('scenario IDs', before[skill])
                        self.assertNotIn('missing scenario', before[skill])
                        self.assertIn('For Change and Project work with named scenarios:', after[skill])
                        self.assertIn('Patch work is exempt from scenario-ID requirements.', after[skill])
        self.assertNotIn('Given/When/Then', after['AGENTS.md'])

    def test_mixed_markers_fences_and_malformed_rows(self):
        folder = self.repo/'openspec/changes/mixed'
        folder.mkdir(parents=True)
        tasks = folder/'tasks.md'
        tasks.write_text('- [x] finished\n* [ ] unfinished\n+ [X] done\n1. [ ] another\n2) [x] done\n```md\n- [ ] example\n```\n~~~\n* [x] example\n~~~\n')
        item = json.loads(self.spec('--json').stdout)['changes'][0]
        self.assertEqual((item['ticked'], item['unticked'], item['class']), (3, 2, 'partial'))
        for row in ('- [/] unfinished', '* [] unfinished', '1. [yes] bad', '- [ ]missing space', '[ ] no marker'):
            tasks.write_text('- [x] finished\n'+row+'\n')
            result = self.spec('--json', ok=False)
            self.assertEqual(result.returncode, 2, row)
            self.assertIn('mixed/tasks.md: malformed or unsupported task row at line 2', result.stderr)

    def test_delivery_classification_and_custom_actions(self):
        folder = self.repo/'openspec/changes/test'
        folder.mkdir(parents=True)
        tasks = folder/'tasks.md'
        for action in ('Implement deploy retries', 'Test push notification delivery', 'Add merge conflict handling'):
            tasks.write_text('- [x] done\n'*5+'- [ ] '+action+'\n')
            self.assertEqual(json.loads(self.spec('--json').stdout)['changes'][0]['class'], 'mostly-done')
        for action in ('Create pull request', 'Run CI'):
            tasks.write_text('- [x] done\n'*5+'- [ ] '+action+'\n')
            self.assertEqual(json.loads(self.spec('--json').stdout)['changes'][0]['class'], 'delivery-only')
        (self.repo/'agent-kit.toml').write_text('[spec]\ntool="custom"\ndelivery_actions=["Publish artifact"]\n')
        tasks.write_text('- [ ] Publish artifact\n')
        self.assertEqual(json.loads(self.spec('--json').stdout)['changes'][0]['class'], 'delivery-only')

    def test_private_and_linked_overlay_discovery(self):
        import hashlib
        for private in (False, True):
            with self.subTest(private=private):
                common = run('git', 'rev-parse', '--path-format=absolute', '--git-common-dir', cwd=self.repo).stdout.strip()
                configdir = self.base/'config'
                configdir.mkdir(exist_ok=True)
                config = self.repo/'agent-kit.toml'
                if private:
                    config.unlink(missing_ok=True)
                    (configdir/'repos.toml').write_text('[repos.'+json.dumps(common)+']\nmode="private"\nrepo='+json.dumps(str(self.repo))+'\n')
                    config = configdir/'overlays'/(hashlib.sha256(common.encode()).hexdigest()[:24]+'.toml')
                    config.parent.mkdir(exist_ok=True)
                config.write_text('[spec]\ntool="custom"\nchanges_dir="custom-changes"\ntasks_file="work.md"\n')
                linked = self.base/('linked-'+str(private))
                run('git', 'worktree', 'add', '-b', 'branch-'+str(private), linked, cwd=self.repo)
                for root in (self.repo, linked):
                    folder = root/'custom-changes/custom'
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder/'work.md').write_text('- [x] finished\n')
                    result = json.loads(run(sys.executable, ROOT/'sync.py', 'spec-hygiene', '--json', cwd=root, env=self.env).stdout)
                    self.assertTrue(result['opted_in'])
                    self.assertEqual(result['changes_dir'], 'custom-changes')
                    self.assertEqual(result['changes'][0]['name'], 'custom')

    def test_last_committed_dirty_and_untracked(self):
        folder = self.repo/'openspec/changes/dirty'
        folder.mkdir(parents=True)
        (folder/'tasks.md').write_text('- [ ] unfinished\n')
        with patch.dict(os.environ, {'GIT_AUTHOR_DATE':'2001-02-03T12:00:00Z', 'GIT_COMMITTER_DATE':'2001-02-03T12:00:00Z'}):
            self.commit('Old tasks')
        (folder/'tasks.md').write_text('- [x] done today\n')
        untracked = folder.parent/'untracked'
        untracked.mkdir()
        (untracked/'tasks.md').write_text('- [x] done\n')
        items = {item['name']:item for item in json.loads(self.spec('--json').stdout)['changes']}
        self.assertEqual(items['dirty']['last_committed'], '2001-02-03')
        self.assertEqual(items['dirty']['class'], 'complete-unarchived')
        self.assertIsNone(items['untracked']['last_committed'])
        self.assertIn('last committed', self.spec().stdout)


del _Fixture
