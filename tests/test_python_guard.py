import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SYSTEM_PYTHON = Path('/usr/bin/python3')
ENTRY_POINTS = ('heavy', 'friction', 'checkpoint', 'pr-watch', 'run-quiet')


class PythonGuardTests(unittest.TestCase):
    def setUp(self):
        if not SYSTEM_PYTHON.exists():
            self.skipTest('/usr/bin/python3 is unavailable')
        self.env = dict(os.environ, PATH='/usr/bin:/bin')
        self.env.pop('AGENT_KIT_PYTHON', None)
        self.env.pop('AGENT_KIT_PY_REEXEC', None)
        probe = self.invoke(SYSTEM_PYTHON, '-c',
                            'import sys; print("%d.%d at %s" % (*sys.version_info[:2], sys.executable)); sys.exit(sys.version_info >= (3, 11))')
        if probe.returncode:
            self.skipTest('/usr/bin/python3 must be older than 3.11')
        self.old_python = probe.stdout.strip()

    def invoke(self, *args):
        return subprocess.run(args, env=self.env, capture_output=True, text=True, timeout=10)

    def test_entry_points_reexec_with_override(self):
        self.env['AGENT_KIT_PYTHON'] = sys.executable
        for name in ENTRY_POINTS:
            with self.subTest(name=name):
                result = self.invoke(SYSTEM_PYTHON, ROOT/'tools'/name, '--help')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout)

    def test_old_python_after_reexec_fails_clearly(self):
        self.env.update(AGENT_KIT_PYTHON=sys.executable, AGENT_KIT_PY_REEXEC='1')
        for name in ENTRY_POINTS:
            with self.subTest(name=name):
                result = self.invoke(SYSTEM_PYTHON, ROOT/'tools'/name, '--help')
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr,
                                 f'agent-kit needs Python 3.11+ (found {self.old_python}); '
                                 'set AGENT_KIT_PYTHON or put Homebrew python3 on PATH\n')

    def test_homebrew_fallback(self):
        for candidate in ('/opt/homebrew/bin/python3', '/usr/local/bin/python3'):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                probe = self.invoke(candidate, '-c', 'import sys; sys.exit(sys.version_info < (3, 11))')
                if probe.returncode:
                    self.skipTest(f'{candidate} must be Python 3.11+')
                break
        else:
            self.skipTest('Homebrew Python is unavailable')
        for entry in (ROOT/'tools/heavy', ROOT/'agent-kit'):
            with self.subTest(entry=entry):
                result = self.invoke(entry, '--help')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout)

    def test_reexec_marker_does_not_reach_children(self):
        self.env['AGENT_KIT_PYTHON'] = sys.executable
        log = Path(self.id().replace('.', '-')).with_suffix('.log')
        log = Path('/tmp')/log.name
        self.addCleanup(lambda: log.unlink(missing_ok=True))
        result = self.invoke(SYSTEM_PYTHON, ROOT/'tools/run-quiet', '--log', log, '--label', 'chain', '--',
                             SYSTEM_PYTHON, ROOT/'tools/friction', '--help')
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
