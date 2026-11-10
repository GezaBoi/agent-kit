import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
OVERLAY = '''schema_version = 1
project = "Demo"
safety_prelude = "Never touch production."
workflow = "One worktree per task."
deploy_rules = "Owner deploys."
gates = ["make test"]
targeted_tests = []
heavy_classes = ["unit-test"]
'''


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='agent-kit-orchestrator-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.repo = self.base/'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(self.repo)], check=True)
        common = str((self.repo/'.git').resolve())
        self.config = self.base/'config'
        (self.config/'overlays').mkdir(parents=True)
        (self.config/'overlays'/(hashlib.sha256(common.encode()).hexdigest()[:24]+'.toml')).write_text(OVERLAY)
        (self.config/'repos.toml').write_text(
            f'[repos."{common}"]\nkit = "/kit"\nmode = "private"\nrepo = "{self.repo}"\nversion = "v9.9.9"\n')
        (self.config/'machine.toml').write_text('[orchestrator]\nprovider = "claude/opus"\nthinking = "high"\n')
        bin_dir = self.base/'bin'
        bin_dir.mkdir()
        self.calls = self.base/'calls.json'
        workspaces = json.dumps([{'workspaceId': 'wks_demo', 'isolation': 'local', 'cwd': str(self.repo.resolve())}])
        (bin_dir/'paseo').write_text(
            '#!/usr/bin/env python3\nimport json,sys\n'
            f'if sys.argv[1:3]==["workspace","ls"]: print({workspaces!r}); sys.exit(0)\n'
            'import os\n'
            f'open({str(self.calls)!r},"w").write(json.dumps([os.environ.get("PASEO_AGENT_ID"), *sys.argv[1:]])); print("agent-new")\n')
        (bin_dir/'paseo').chmod(0o755)
        self.env = {**os.environ, 'PASEO_AGENT_ID': 'launcher-1', 'AGENT_KIT_CONFIG_HOME': str(self.config), 'PATH': f'{bin_dir}:{os.environ["PATH"]}'}

    def run_kit(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(ROOT/'sync.py'), 'orchestrator', str(self.repo), *args],
                                env=self.env, capture_output=True, text=True)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_prints_kickoff_from_overlay(self):
        out = self.run_kit('--predecessor', 'old-1', '--note', 'Worker w-2 is running.').stdout
        for text in ('orchestrator for Demo', 'Never touch production.', 'One worktree per task.', 'Owner deploys.',
                     '`make test`', 'Agent-kit v9.9.9', '/kit/tools/heavy', '/kit/agent-kit agents reparent --from old-1',
                     'Worker w-2 is running.', 'do not start new work'):
            self.assertIn(text, out)

    def test_omits_predecessor_section_without_predecessor(self):
        self.assertNotIn('## Predecessor', self.run_kit().stdout)

    def test_launch_uses_root_workspace_labels_and_machine_defaults(self):
        out = self.run_kit('--launch', '--predecessor', 'old-1', '--mode', 'auto').stdout
        self.assertEqual(out.strip(), 'agent-new')
        caller, *argv = json.loads(self.calls.read_text())
        self.assertIsNone(caller)
        self.assertEqual(argv[:2], ['run', '--no-wait'])
        pairs = [argv[i:i+2] for i in range(len(argv)-1)]
        for pair in (['--workspace', 'wks_demo'], ['--label', 'role=Orchestrator'], ['--label', 'predecessor=old-1'],
                     ['--provider', 'claude/opus'], ['--thinking', 'high'], ['--mode', 'auto'],
                     ['--title', 'Orchestrator · Demo']):
            self.assertIn(pair, pairs)
        self.assertNotIn('parent=', ' '.join(argv[:-1]))
        self.assertIn('Never touch production.', argv[-1])

    def test_unenrolled_repository_is_refused(self):
        (self.config/'repos.toml').write_text('')
        result = self.run_kit(ok=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn('not enrolled', result.stderr)


if __name__ == '__main__':
    unittest.main()
