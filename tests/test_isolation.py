"""Common unittest isolation for the CLI and its detached subprocesses."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


PASEO_GUARD = Path(__file__).resolve().parent / 'fixtures/no-live-paseo'
OVERRIDES = ('PASEO_', 'AGENT_KIT_', 'HEAVY_', 'PR_WATCH_')


class IsolatedTestCase(unittest.TestCase):
    def run(self, result=None):
        with tempfile.TemporaryDirectory(prefix='kit-test-isolation-') as scratch:
            root = Path(scratch)
            violation = root / 'paseo-violation'
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(OVERRIDES)}
            # The release gate's registry sentinel is also a safety boundary.
            if registry_guard := os.environ.get('AGENT_KIT_TEST_REGISTRY_GUARD'):
                env['AGENT_KIT_TEST_REGISTRY_GUARD'] = registry_guard
            env.update(
                HOME=str(root),
                XDG_CONFIG_HOME=str(root / 'config'),
                XDG_DATA_HOME=str(root / 'data'),
                XDG_STATE_HOME=str(root / 'state'),
                XDG_RUNTIME_DIR=str(root / 'runtime'),
                PASEO_HOME=str(root / 'paseo'),
                CODEX_HOME=str(root / 'codex'),
                CLAUDE_CONFIG_DIR=str(root / 'claude'),
                AGENT_KIT_PYTHON=sys.executable,
                PATH=os.pathsep.join((str(PASEO_GUARD), os.environ.get('PATH', os.defpath))),
                TEST_PASEO_VIOLATION=str(violation),
            )
            self.addCleanup(self.check_paseo, violation)
            with patch.dict(os.environ, env, clear=True):
                return super().run(result)

    def check_paseo(self, violation):
        self.assertFalse(violation.exists(), 'Unexpected Paseo CLI call. Install a fixture stub.')

class IsolationTest(IsolatedTestCase):
    def test_unstubbed_paseo_is_blocked_and_recorded(self):
        violation = Path(os.environ['HOME']) / 'expected-violation'
        env = dict(os.environ, TEST_PASEO_VIOLATION=str(violation))
        for args in (['inspect', 'fixture'], ['send', 'fixture', 'fixture message']):
            with self.subTest(command=args[0]):
                result = subprocess.run(['paseo', *args], env=env, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 97)
                with self.assertRaises(AssertionError):
                    self.check_paseo(violation)
                violation.unlink()
