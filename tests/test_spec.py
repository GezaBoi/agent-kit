import json, sys
from test_kit import KitTests as _Fixture, run, ROOT, generate
from tools import machine


class SpecTests(__import__('unittest').TestCase):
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
                          'tasks_file': 'work.md'})
        for value in (False, [], {'unknown': 1}, {'tool': 2}, {'changes_dir': '../specs'},
                      {'tool': 'x', 'archive_dir': '/archive'}, {'tool': 'x', 'tasks_file': ''}):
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
        for text in ('Commit this', 'push branch', 'wait for CI', 'wait for required checks',
                     'deploy to prod', 'deliver the release', 'publish package', 'open a PR',
                     'open the PR', 'merge to main'):
            self.assertTrue(delivery_step(text), text)
        self.assertFalse(delivery_step('Implement endpoint'))
        self.assertFalse(delivery_step('Improve commitments handling'))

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
        self.assertNotIn('old', [item['name'] for item in result['changes']])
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
        for role in ('lead', 'implementer', 'reviewer'):
            text = before[f'.claude/skills/agent-kit-{role}/SKILL.md']
            self.assertNotIn("Spec tool", text)
            if role in ('lead', 'implementer', 'reviewer'):
                self.assertIn('scenario', text.lower())
        config.write_text(config.read_text()+'\n[spec]\ntool="openspec"\n')
        after = generate.outputs(self.repo, ROOT, config)
        for role in ('lead', 'implementer', 'reviewer'):
            text = after[f'.claude/skills/agent-kit-{role}/SKILL.md']
            self.assertIn('openspec', text)
        self.assertIn('Given/When/Then', after['AGENTS.md'])


del _Fixture
