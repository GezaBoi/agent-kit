import os
from pathlib import Path
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class RunQuietTests(IsolatedTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='agent-kit-quiet-test-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.config = self.base / 'config'
        self.config.mkdir()
        (self.config / 'setup-completed').touch()

    def run_quiet(self, code, *options, args=()):
        return subprocess.run(
            [str(ROOT/'agent-kit'), 'run-quiet', *options, '--',
             sys.executable, '-c', code, *args], capture_output=True, text=True,
            env={**os.environ, 'TMPDIR': str(self.base), 'AGENT_KIT_CONFIG_HOME': str(self.config)})

    def test_success_one_line_and_default_private_log(self):
        result = self.run_quiet('import sys; print("stdout"); print("stderr", file=sys.stderr)',
                                '--label', 'unit tests')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertTrue(result.stdout.startswith('OK unit tests ('))
        logs = list((self.base/'agent-kit-logs').glob('*.log'))
        self.assertEqual(len(logs), 1)
        self.assertEqual(set(logs[0].read_text().splitlines()), {'stdout', 'stderr'})
        self.assertEqual(logs[0].stat().st_mode & 0o777, 0o600)
        self.assertIn(str(logs[0]), result.stdout)

    def test_failure_tail_and_nonzero_passthrough(self):
        log = self.base/'failure.log'
        result = self.run_quiet('for i in range(75): print(f"line {i}")\nraise SystemExit(23)',
                                '--tail', '3', '--log', str(log))
        self.assertEqual(result.returncode, 23)
        self.assertIn('exit code: 23', result.stdout)
        self.assertIn(str(log), result.stdout)
        self.assertEqual(result.stdout.splitlines()[1:], ['line 72', 'line 73', 'line 74'])
        self.assertEqual(len(log.read_text().splitlines()), 75)

    def test_child_does_not_inherit_internal_runner_markers(self):
        with patch.dict(os.environ, {'AGENT_KIT_PY_REEXEC': '1'}):
            result = self.run_quiet(
                'import os; assert not {"AGENT_KIT_LAUNCHED_BY_RUNNER", "AGENT_KIT_PY_REEXEC"} & os.environ.keys()')
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_default_tail_and_zero_tail(self):
        code = 'for i in range(75): print(i)\nraise SystemExit(7)'
        result = self.run_quiet(code)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout.splitlines()[1:], [str(i) for i in range(35, 75)])
        result = self.run_quiet(code, '--tail', '0')
        self.assertEqual(len(result.stdout.splitlines()), 1)

    def test_no_shell_interpretation(self):
        marker = self.base/'must-not-exist'
        literal = f'$(touch {marker}); * > {marker}'
        log = self.base/'argv.log'
        result = self.run_quiet('import sys; print(sys.argv[1])', '--log', str(log),
                                args=(literal,))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(log.read_text(), literal+'\n')
        self.assertFalse(marker.exists())

    def test_large_output_stays_in_log(self):
        log = self.base/'large.log'
        result = self.run_quiet('import sys; sys.stdout.write("x" * 2000000); sys.stderr.write("y" * 2000000)',
                                '--log', str(log))
        self.assertEqual(result.returncode, 0)
        self.assertLess(len(result.stdout), 500)
        self.assertEqual(result.stderr, '')
        self.assertEqual(log.stat().st_size, 4000000)

    def test_launch_failure_and_invalid_options(self):
        result = subprocess.run([str(ROOT/'agent-kit'), 'run-quiet', '--',
                                 str(self.base/'missing')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 127)
        self.assertIn('Command launch failed', result.stdout)
        for args in (('--tail', '-1'), ('--ta', '1')):
            self.assertEqual(self.run_quiet('pass', *args).returncode, 2)

    def test_explicit_log_refuses_overwrite(self):
        log = self.base/'existing.log'
        log.write_text('preserve')
        result = self.run_quiet('pass', '--log', str(log))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(log.read_text(), 'preserve')
