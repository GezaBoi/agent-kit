import importlib.util
from pathlib import Path
import subprocess
import tempfile
from test_isolation import IsolatedTestCase

spec = importlib.util.spec_from_file_location('kit_suites', Path(__file__).with_name('run.py'))
suites = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suites)


class SuiteSelectionTests(IsolatedTestCase):
    def test_selects_direct_tests_and_known_dependencies(self):
        available = {'test_gate.py', 'test_board.py', 'test_kit.py'}
        self.assertEqual(suites.affected({'tools/gate.py', 'tests/test_board.py'}, available),
                         {'test_gate.py', 'test_board.py'})
        self.assertEqual(suites.affected(set(), available), set())
        for path in ('sync.py', 'tests/fixtures/example.json', 'tests/test_removed.py'):
            self.assertEqual(suites.affected({path}, available), available)

    def test_diff_includes_staged_unstaged_and_untracked_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            def git(*args):
                subprocess.run(['git', '-C', str(repo), *args], check=True, stdout=subprocess.DEVNULL)
            git('init', '-q')
            for name in ('removed', 'staged'):
                (repo/name).write_text('before')
            git('add', '.')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture')
            (repo/'removed').unlink()
            (repo/'staged').write_text('changed')
            git('add', 'staged')
            (repo/'untracked').touch()
            self.assertEqual(suites.changed_paths('HEAD', repo), {'removed', 'staged', 'untracked'})
