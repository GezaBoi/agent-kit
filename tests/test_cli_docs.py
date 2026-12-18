import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.check_cli_docs import check_docs, checker, examples


class CliDocsTests(unittest.TestCase):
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
