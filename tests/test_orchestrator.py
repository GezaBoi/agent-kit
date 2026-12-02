import hashlib
import json
import os
from pathlib import Path
import shlex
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
MINIMAL_OVERLAY = '''[orchestrator]
audience = "non-technical"
owner = "example"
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
            'if sys.argv[1:3]==["provider","ls"]:\n'
            '    print(json.dumps([{"provider": "codex", "status": "available", "enabled": "Disabled"},\n'
            '                      {"provider": "claude", "status": "available", "enabled": "Enabled"}]))\n'
            '    sys.exit(0)\n'
            'assert sys.argv[1] == "run", sys.argv[1:]\n'
            'import os\n'
            f'open({str(self.calls)!r},"w").write(json.dumps([os.environ.get("PASEO_AGENT_ID"), *sys.argv[1:]])); print("agent-new")\n')
        (bin_dir/'paseo').chmod(0o755)
        self.env = {**os.environ, 'PASEO_AGENT_ID': 'launcher-1', 'AGENT_KIT_CONFIG_HOME': str(self.config),
                    'AGENT_KIT_PYTHON': sys.executable, 'PATH': f'{bin_dir}:{os.environ["PATH"]}'}
        for key in ('HOME', 'PASEO_HOME', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'XDG_CONFIG_HOME',
                    'XDG_STATE_HOME', 'XDG_DATA_HOME', 'AGENT_KIT_DATA_HOME'):
            directory = self.base/key
            directory.mkdir()
            self.env[key] = str(directory)

    def cli(self, *args):
        return subprocess.run([ROOT/'agent-kit', *args], cwd=self.base, env=self.env,
                              capture_output=True, text=True)

    def run_kit(self, *args, ok=True, repo=None):
        result = self.cli('orchestrator', str(repo or self.repo), *args)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_prints_kickoff_from_overlay(self):
        out = self.run_kit('--predecessor', 'old-1', '--note', 'Worker w-2 is running.').stdout
        for text in ('orchestrator for Demo', 'Never touch production.', 'One worktree per task.', 'Owner deploys.',
                     '`make test`', 'Agent-kit v9.9.9', '/kit/tools/heavy', '/kit/agent-kit agents reparent --from old-1',
                     'Worker w-2 is running.', 'do not start new work'):
            self.assertIn(text, out)
        self.assertNotIn('machine-setup', out)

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

    def fresh_project(self):
        repo = self.base/'Fresh Project'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(repo)], check=True, env=self.env)
        (repo/'agent-kit.toml').write_text(MINIMAL_OVERLAY)
        return repo

    def test_minimal_overlay_renders_bootstrap_and_owner_workflow_without_enrollment(self):
        repo = self.fresh_project()
        out = self.run_kit(repo=repo).stdout
        runner = shlex.quote(str(ROOT/'agent-kit'))
        dry_run = out.index(f'`{runner} machine-setup --json`')
        approval = out.index('ask **example** once')
        apply = out.index(f'`{runner} machine-setup --apply --json`')
        reload = out.index('`paseo reload --json`')
        doctor = out.index(f'`{runner} doctor {shlex.quote(str(repo.resolve()))}`')
        self.assertTrue(dry_run < approval < apply < reload < doctor)
        for text in ('orchestrator for Fresh Project', 'in one plain sentence', '`changed_files`',
                     'without asking or applying', 'apply result says `reload_required` is true',
                     'unenrolled', 'separate project change requiring explicit owner authorization',
                     'Discover repository instructions', 'route the merge to the owner', 'are authoritative',
                     'Lead profile', '`role=Lead`', 'Rediscover live Paseo profiles', 'agents archive <lead-id>',
                     'tools/heavy <class> --background --notify', 'tools/pr-watch --repo',
                     'wait for completion notifications'):
            self.assertIn(text, out)
        self.assertFalse(self.calls.exists())
        self.assertFalse((repo/'AGENTS.md').exists())

    def test_doctor_distinguishes_fresh_project_enrollment_from_machine_setup(self):
        repo = self.fresh_project()
        result = self.cli('doctor', str(repo))
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertFalse(report['ok'])
        self.assertIn('not registered', report['errors'][0])

    def test_fresh_launch_discovers_an_enabled_provider_without_a_machine_config(self):
        repo = self.fresh_project()
        (self.config/'machine.toml').unlink()
        result = self.run_kit('--launch', '--workspace', 'fresh-workspace', repo=repo)
        self.assertEqual(result.stdout.strip(), 'agent-new')
        caller, *argv = json.loads(self.calls.read_text())
        self.assertIsNone(caller)
        self.assertEqual(argv[argv.index('--provider') + 1], 'claude')
        self.assertIn('machine-setup --json', argv[-1])

    def test_minimal_overlay_is_accepted_by_generator(self):
        repo = self.fresh_project()
        result = subprocess.run([sys.executable, str(ROOT/'generate.py'), str(repo), '--check'],
                                cwd=self.base, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('AGENTS.md', result.stdout)
        self.assertEqual(result.stderr, '')

    def test_non_technical_owner_is_required(self):
        repo = self.fresh_project()
        (repo/'agent-kit.toml').write_text('[orchestrator]\naudience = "non-technical"\nowner = "  "\n')
        result = self.run_kit(ok=False, repo=repo)
        self.assertEqual(result.returncode, 2)
        self.assertIn('orchestrator.owner must be nonempty text', result.stderr)


if __name__ == '__main__':
    unittest.main()
