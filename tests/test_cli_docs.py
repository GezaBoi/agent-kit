import sys
from test_isolation import IsolatedTestCase
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.check_cli_docs import check_docs, checker, examples


class CliDocsTests(IsolatedTestCase):
    def test_checked_in_examples(self):
        errors = check_docs(ROOT)
        self.assertFalse(errors, '\n'.join(errors))

    def test_removed_option_in_multiline_example(self):
        source = '\n'.join((
            '# Example',
            '```sh',
            'agent-kit board list \\',
            '  --json --removed-flag',
            '```',
            '```toml',
            'agent-kit ignored-environment-example --also-removed',
            '```',
        ))
        [(line, command)] = list(examples(source))
        self.assertEqual(line, 3)
        check = checker(ROOT/'agent-kit')
        self.assertIn('unknown option --removed-flag for agent-kit board list', check(command))
        self.assertIn("unknown command or choice 'removed-verb'", check('board removed-verb --json'))
        self.assertIsNone(check('heavy unit-test -- python3 --removed-flag'))

    def test_wrapped_inline_command_and_release_subcommand_options(self):
        source = 'Use the\n`agent-kit release prepare v1.2.3\n--branch alpha --removed-flag`.\n'
        [(line, command)] = list(examples(source))
        self.assertEqual(line, 2)
        check = checker(ROOT/'agent-kit')
        self.assertEqual(check(command), 'unknown option --removed-flag for agent-kit release prepare')
        self.assertIsNone(check('release prepare v1.2.3 --branch alpha --entry alpha=Example'))
        self.assertEqual(check('release abort v1.2.3 --branch alpha'),
                         'unknown option --branch for agent-kit release abort')

    def test_release_rejects_removed_verb_before_tag(self):
        check = checker(ROOT/'agent-kit')
        self.assertEqual(check('release removed-verb v1.0.0 --branch alpha'),
                         "unknown release command or invalid tag 'removed-verb'")
        self.assertIn('after the release tag', check('release REMOVED_VERB v1.0.0 --branch alpha'))
        for tag in ('v1.0.0', 'TAG', '<tag>', '${RELEASE_TAG}', 'vX.Y.Z'):
            with self.subTest(tag=tag):
                self.assertIsNone(check(f'release {tag} --branch alpha'))
