import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from test_isolation import IsolatedTestCase
from unittest import mock

from tools import orchestrator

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


class OrchestratorTests(IsolatedTestCase):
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
        self.queries = self.base/'queries.jsonl'
        self.launches = self.base/'launches'
        workspaces = json.dumps([{'workspaceId': 'wks_demo', 'isolation': 'local', 'cwd': str(self.repo.resolve())}])
        (bin_dir/'paseo').write_text(
            '#!/usr/bin/env python3\nimport json,os,sys,time\n'
            'if sys.argv[1] in ("workspace", "provider"):\n'
            f'    with open({str(self.queries)!r}, "a") as log:\n'
            '        print(json.dumps(sys.argv[1:]), file=log)\n'
            '    if os.environ.get("TEST_QUERY_FAILURE") == sys.argv[1] + "-overflow":\n'
            '        print("private diagnostic", file=sys.stderr)\n'
            '        print("x" * 2000000)\n'
            '    if os.environ.get("TEST_QUERY_FAILURE") == sys.argv[1] + "-timeout": time.sleep(20)\n'
            '    if os.environ.get("TEST_QUERY_FAILURE") == sys.argv[1] + "-invalid":\n'
            '        print("private diagnostic"); sys.exit(0)\n'
            'if sys.argv[1] == "ls":\n'
            f'    with open({str(self.queries)!r}, "a") as log:\n'
            '        print(json.dumps(sys.argv[1:]), file=log)\n'
            '    agents = os.environ.get("TEST_AGENT_FILE")\n'
            '    print(open(agents).read() if agents and os.path.exists(agents) else os.environ.get("TEST_AGENTS", "[]"))\n'
            '    sys.exit(0)\n'
            'if sys.argv[1:3]==["workspace","ls"]:\n'
            f'    print(os.environ.get("TEST_WORKSPACES", {workspaces!r})); sys.exit(0)\n'
            'if sys.argv[1:3]==["provider","ls"]:\n'
            '    if "TEST_PROVIDERS" in os.environ: print(os.environ["TEST_PROVIDERS"]); sys.exit(0)\n'
            '    print(json.dumps([{"provider": "codex", "status": "available", "enabled": "Disabled"},\n'
            '                      {"provider": "claude", "status": "available", "enabled": "Enabled"}]))\n'
            '    sys.exit(0)\n'
            'assert sys.argv[1] == "run", sys.argv[1:]\n'
            f'with open({str(self.launches)!r}, "a") as log: print("run", file=log)\n'
            'if agents := os.environ.get("TEST_AGENT_FILE"):\n'
            '    args = sys.argv[1:]\n'
            '    labels = dict(args[i+1].split("=", 1) for i, arg in enumerate(args) if arg == "--label")\n'
            '    with open(agents, "w") as f:\n'
            '        json.dump([{"id": "agent-new", "cwd": args[args.index("--cwd")+1], "labels": labels, "archivedAt": None}], f)\n'
            'if os.environ.get("TEST_LAUNCH_FAILURE"):\n'
            '    print("private diagnostic", file=sys.stderr)\n'
            '    if os.environ["TEST_LAUNCH_FAILURE"] == "timeout": time.sleep(6)\n'
            '    else: print("x" * 2000000)\n'
            f'open({str(self.calls)!r},"w").write(json.dumps([os.environ.get("PASEO_AGENT_ID"), *sys.argv[1:]])); print("agent-new")\n')
        (bin_dir/'paseo').chmod(0o755)
        self.env = {**os.environ, 'PASEO_AGENT_ID': 'launcher-1', 'AGENT_KIT_CONFIG_HOME': str(self.config),
                    'AGENT_KIT_PYTHON': sys.executable, 'PATH': f'{bin_dir}:{os.environ["PATH"]}'}
        for key in ('HOME', 'PASEO_HOME', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'XDG_CONFIG_HOME',
                    'XDG_STATE_HOME', 'XDG_DATA_HOME', 'AGENT_KIT_DATA_HOME'):
            directory = self.base/key
            directory.mkdir()
            self.env[key] = str(directory)
        self.env.pop('PASEO_HOST', None)

    def cli(self, *args, cwd=None):
        return subprocess.run([ROOT/'agent-kit', *args], cwd=cwd or self.base, env=self.env,
                              capture_output=True, text=True)

    def run_kit(self, *args, ok=True, repo=None):
        result = self.cli('orchestrator', str(repo or self.repo), *args)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_prints_kickoff_from_overlay(self):
        out = self.run_kit('--predecessor', 'old-1', '--note', 'Worker w-2 is running.').stdout
        for text in ('orchestrator for Demo', 'Never touch production.', 'One worktree per task.', 'Owner deploys.',
                     '`make test`', 'Agent-kit v9.9.9', '`agent-kit heavy', '`agent-kit agents reparent --from old-1',
                     'Worker w-2 is running.', 'do not start new work'):
            self.assertIn(text, out)
        self.assertNotIn('/kit/', out)
        self.assertIn('If `agent-kit` is missing from PATH', out)
        self.assertNotIn('machine-setup', out)

    def test_omits_predecessor_section_without_predecessor(self):
        self.assertNotIn('## Predecessor', self.run_kit().stdout)

    def test_goal_memory_in_both_kickoff_modes(self):
        technical = self.run_kit().stdout
        operator = self.run_kit(repo=self.fresh_project()).stdout
        rule = (ROOT/'core/rules/orchestrator.md').read_text()
        for instructions in (technical, operator, rule):
            self.assertIn('board goal list --json', instructions)
            self.assertIn('after every compaction', instructions)
            self.assertIn('board goal create', instructions)
            self.assertIn('after each dispatch', instructions.lower())
            self.assertIn('board check --stale', instructions)

    def test_quiet_lead_follow_up_in_launch_contracts(self):
        technical = self.run_kit().stdout
        operator = self.run_kit(repo=self.fresh_project()).stdout
        machine = (ROOT/'core/rules/machine/main-orchestrator.md').read_text()
        for instructions in (technical, operator, machine):
            self.assertIn('use `notifyOnFinish:false` when prompting existing Leads', instructions)
            self.assertIn('`paseo send --no-wait`', instructions)

    def test_kit_problem_routing_matches_the_audience(self):
        technical = self.run_kit().stdout
        self.assertIn('Kit, tooling and process problems go to the Main Orchestrator '
                      'as friction items with `scope=kit`.', technical)
        operator = self.run_kit(repo=self.fresh_project()).stdout
        self.assertNotIn('Main Orchestrator', operator)
        self.assertIn('Report kit, tooling and process problems to **example** in plain words', operator)
        self.assertIn('Use `agent-kit friction add` with `--scope kit`.', operator)

    def test_launch_uses_root_workspace_labels_and_machine_defaults(self):
        self.env['PASEO_HOST'] = 'ssh://technical.example'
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
        self.assertNotIn('--home', argv[:-1])
        self.assertIn('Never touch production.', argv[-1])

    def test_unenrolled_repository_is_refused(self):
        (self.config/'repos.toml').write_text('')
        result = self.run_kit(ok=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn('not enrolled', result.stderr)

    def fresh_project(self, name='Fresh Project'):
        repo = self.base/name
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(repo)], check=True, env=self.env)
        (repo/'agent-kit.toml').write_text(MINIMAL_OVERLAY)
        return repo

    def test_minimal_overlay_renders_bootstrap_and_owner_workflow_without_enrollment(self):
        repo = self.fresh_project()
        out = self.run_kit(repo=repo).stdout
        home = shlex.quote(self.env['PASEO_HOME'])
        self.assertIn(f'For first-time machine setup before the link exists, use '
                      f'`{shlex.quote(str(ROOT/"agent-kit"))}`.', out)
        dry_run = out.index(f'`env PASEO_HOME={home} agent-kit machine-setup --json`')
        approval = out.index('file a Board question for the person authorized to approve that exact plan')
        apply = out.index(f'`env PASEO_HOME={home} agent-kit machine-setup --apply --expect-plan PLAN_ID --json`')
        reload = out.index(f'`paseo reload --home {home} --json`')
        doctor = out.index(f'`agent-kit doctor {shlex.quote(str(repo.resolve()))}`')
        self.assertTrue(dry_run < approval < apply < reload < doctor)
        for text in ('orchestrator for Fresh Project', 'in one plain sentence', '`changed_files`',
                     'End this turn without a blocking question tool', 'file the Board question first',
                     'without asking or applying', 'apply result says `reload_required` is true',
                     'unenrolled', 'separate project change requiring explicit owner authorization',
                     'Discover repository instructions', 'route the merge to the owner', 'are authoritative',
                     'Lead profile', '`role=Lead`', 'Rediscover live Paseo profiles', 'agents archive <lead-id>',
                     'agent-kit heavy <class> --background --notify',
                     '`agent-kit pr-watch --repo OWNER/REPO --pr NUMBER`',
                     'end the turn while waiting for notifications', '`plan_id`', 'fresh approval', '`proposed_values`',
                     '`full-access`', '`PASEO_HOST`', str(Path(self.env['CODEX_HOME'])/'config.toml'),
                     str(Path(self.env['CLAUDE_CONFIG_DIR'])/'settings.json')):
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
        self.env['TEST_WORKSPACES'] = json.dumps([
            {'workspaceId': 'fresh-workspace', 'isolation': 'local', 'cwd': str(repo.resolve())}
        ])
        result = self.run_kit('--launch', repo=repo)
        self.assertEqual(result.stdout.strip(), 'agent-new')
        caller, *argv = json.loads(self.calls.read_text())
        self.assertIsNone(caller)
        self.assertEqual(argv[argv.index('--provider') + 1], 'claude')
        self.assertEqual(argv[argv.index('--home') + 1], self.env['PASEO_HOME'])
        self.assertIn('machine-setup --json', argv[-1])
        self.assertEqual(
            [json.loads(query) for query in self.queries.read_text().splitlines()],
            [['ls', '--global', '--all', '--label', 'role=Orchestrator', '--json', '--home', self.env['PASEO_HOME']],
             *[[kind, 'ls', '--json', '--home', self.env['PASEO_HOME']] for kind in ('workspace', 'provider')]],
        )

    def test_non_technical_remote_launch_refuses_before_any_paseo_command(self):
        self.env['PASEO_HOST'] = 'ssh://private.example'
        result = self.run_kit('--launch', repo=self.fresh_project(), ok=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn('PASEO_HOST', result.stderr)
        self.assertNotIn('private.example', result.stderr)
        self.assertFalse(self.queries.exists())
        self.assertFalse(self.calls.exists())

    def test_non_technical_launch_uses_home_default_and_requires_matching_workspace(self):
        repo = self.fresh_project()
        del self.env['PASEO_HOME']
        self.env['TEST_WORKSPACES'] = '[]'
        result = self.run_kit('--launch', repo=repo, ok=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn('no local Paseo workspace', result.stderr)
        self.assertEqual(json.loads(self.queries.read_text().splitlines()[-1]),
                         ['workspace', 'ls', '--json', '--home', str(Path(self.env['HOME'])/'.paseo')])
        self.assertFalse(self.calls.exists())

    def test_non_technical_discovery_rejects_excess_output_and_invalid_json(self):
        repo = self.fresh_project()
        (self.config/'machine.toml').unlink()
        for kind in ('workspace', 'provider'):
            for failure in ('overflow', 'invalid'):
                with self.subTest(kind=kind, failure=failure):
                    self.env['TEST_QUERY_FAILURE'] = f'{kind}-{failure}'
                    args = ('--workspace', 'fresh-workspace') if kind == 'provider' else ()
                    result = self.run_kit('--launch', *args, repo=repo, ok=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn('output limit' if failure == 'overflow' else 'invalid JSON', result.stderr)
                    self.assertNotIn('private diagnostic', result.stderr)
                    self.assertFalse(self.calls.exists())

    def test_non_technical_provider_discovery_times_out(self):
        (self.config/'machine.toml').unlink()
        self.env['TEST_QUERY_FAILURE'] = 'provider-timeout'
        result = self.run_kit('--launch', '--workspace', 'fresh-workspace', repo=self.fresh_project(), ok=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn('timed out', result.stderr)
        self.assertFalse(self.calls.exists())

    def test_non_technical_launch_timeout_and_overflow_warn_without_retry(self):
        for failure, message in (('timeout', 'timed out'), ('overflow', 'output limit')):
            with self.subTest(failure=failure):
                repo = self.fresh_project(failure)
                self.env['TEST_LAUNCH_FAILURE'] = failure
                result = self.run_kit('--launch', '--workspace', 'fresh-workspace', repo=repo, ok=False)
                self.assertEqual(self.launches.read_text().splitlines(), ['run'])
                self.launches.unlink()
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
                self.assertIn(message, result.stderr)
                self.assertIn('The agent may have started', result.stderr)
                self.assertIn(f'paseo ls --home {shlex.quote(self.env["PASEO_HOME"])}', result.stderr)
                self.assertNotIn('private diagnostic', result.stderr)

    def test_minimal_overlay_is_accepted_by_generator(self):
        repo = self.fresh_project()
        result = subprocess.run([sys.executable, str(ROOT/'generate.py'), str(repo), '--check'],
                                cwd=self.base, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('AGENTS.md', result.stdout)
        self.assertEqual(result.stderr, '')

    def linked_worktree(self, repo):
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                        '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'Initial'],
                       env=self.env, check=True)
        linked = self.base/'linked checkout'
        subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '-q', '--detach', str(linked)],
                       env=self.env, check=True)
        return linked

    def test_render_does_not_query_agents_or_record_launch_history(self):
        repo = self.fresh_project()
        self.assertNotIn('/tour', self.run_kit(repo=repo).stdout)
        self.assertFalse(self.queries.exists())
        self.assertEqual(list(Path(self.env['XDG_STATE_HOME']).iterdir()), [])
        self.run_kit('--launch', '--workspace', 'fresh-workspace', repo=repo)
        self.assertIn(str(ROOT/'core/skills/tour/SKILL.md'), json.loads(self.calls.read_text())[-1])

    def test_first_local_technical_launch_gets_tour_and_remote_launch_does_not(self):
        self.run_kit('--launch')
        self.assertIn(str(ROOT/'core/skills/tour/SKILL.md'), json.loads(self.calls.read_text())[-1])
        self.queries.unlink()
        self.env['PASEO_HOST'] = 'ssh://technical.example'
        self.run_kit('--launch', '--workspace', 'wks_demo')
        self.assertNotIn('/tour', json.loads(self.calls.read_text())[-1])
        self.assertFalse(self.queries.exists())

    def test_guided_launch_skips_machine_setup_and_tours_only_first_launch_across_worktrees(self):
        repo = self.fresh_project()
        linked = self.linked_worktree(repo)
        self.run_kit('--launch', '--setup-complete', '--workspace', 'fresh-workspace', repo=repo)
        prompt = json.loads(self.calls.read_text())[-1]
        self.assertNotIn('machine-setup --', prompt)
        self.assertIn('optional changes that were declined', prompt)
        self.assertIn('doctor ', prompt)
        self.assertIn(str(ROOT/'core/skills/tour/SKILL.md'), prompt)
        self.assertIn(str(ROOT/'agent-kit'), prompt)
        self.run_kit('--launch', '--workspace', 'worktree-workspace', repo=linked)
        self.assertNotIn('/tour', json.loads(self.calls.read_text())[-1])

    def test_guided_rerun_reuses_existing_orchestrator_in_another_worktree(self):
        repo = self.fresh_project()
        linked = self.linked_worktree(repo)
        self.env['TEST_AGENTS'] = json.dumps([
            {'id': 'existing-orchestrator', 'cwd': str(linked), 'archivedAt': None,
             'labels': {'role': 'Orchestrator'}, 'workspaceId': 'linked-workspace'},
            {'id': 'other-project', 'cwd': str(self.repo), 'archivedAt': None,
             'labels': {'role': 'Orchestrator'}, 'workspaceId': 'wks_demo'},
        ])
        for _ in range(2):
            result = self.run_kit('--launch', '--setup-complete', repo=repo)
            self.assertEqual(result.stdout.strip(), 'existing-orchestrator')
        self.assertFalse(self.launches.exists())

    def test_explicit_provider_drops_defaults_from_a_different_provider(self):
        (self.config/'machine.toml').write_text('[orchestrator]\nprovider = "codex"\nthinking = "xhigh"\nmode = "full-access"\n')
        for mode, flags in (('guided', ('--setup-complete', '--thinking', 'high')),
                            ('manual', ('--mode', 'explicit-mode'))):
            with self.subTest(mode=mode):
                repo = self.fresh_project(mode)
                self.run_kit('--launch', '--workspace', 'fresh-workspace', '--provider', 'claude', *flags, repo=repo)
                _, *args = json.loads(self.calls.read_text())
                self.assertEqual(args[args.index('--provider') + 1], 'claude')
                self.assertEqual(args[args.index(flags[-2]) + 1], flags[-1])
                self.assertNotIn('full-access', args[:-1])
                self.assertNotIn('xhigh', args[:-1])

    def test_archived_orchestrator_suppresses_tour_without_being_reused(self):
        repo = self.fresh_project()
        self.env['TEST_AGENTS'] = json.dumps([
            {'id': 'historical-orchestrator', 'cwd': str(repo),
             'archivedAt': '2026-11-01T00:00:00Z', 'labels': {'role': 'Orchestrator'}},
        ])
        result = self.run_kit('--launch', '--setup-complete', '--workspace', 'fresh-workspace', repo=repo)
        self.assertEqual(result.stdout.strip(), 'agent-new')
        self.assertNotIn('/tour', json.loads(self.calls.read_text())[-1])

    def test_existing_goal_does_not_suppress_a_first_launch_tour(self):
        repo = self.fresh_project()
        goal = self.cli('board', 'goal', 'create', 'Existing work', cwd=repo)
        self.assertEqual(goal.returncode, 0, goal.stderr)
        self.run_kit('--launch', '--setup-complete', '--workspace', 'fresh-workspace', repo=repo)
        self.assertIn('/tour', json.loads(self.calls.read_text())[-1])

    def test_first_launch_prefers_claude_and_can_fall_back_to_codex(self):
        (self.config/'machine.toml').unlink()
        enabled = {'status': 'available', 'enabled': 'Enabled'}
        for expected, providers in (('claude', ['codex', 'claude']), ('codex', ['codex'])):
            with self.subTest(expected=expected):
                repo = self.fresh_project(expected)
                self.env['TEST_PROVIDERS'] = json.dumps([dict(enabled, provider=p) for p in providers])
                self.run_kit('--launch', '--workspace', 'fresh-workspace', repo=repo)
                _, *args = json.loads(self.calls.read_text())
                self.assertEqual(args[args.index('--provider') + 1], expected)
                self.assertIn('/tour', args[-1])

    def test_successor_never_tours_even_without_local_history(self):
        self.run_kit('--launch', '--predecessor', 'old-1', '--workspace', 'fresh-workspace',
                     repo=self.fresh_project())
        prompt = json.loads(self.calls.read_text())[-1]
        self.assertNotIn('/tour', prompt)
        self.assertIn('You replace `old-1`', prompt)

    def test_failed_preflight_leaves_the_tour_available_for_retry(self):
        repo = self.fresh_project()
        self.env['TEST_WORKSPACES'] = '[]'
        self.run_kit('--launch', '--setup-complete', repo=repo, ok=False)
        self.assertFalse(self.launches.exists())
        self.run_kit('--launch', '--setup-complete', '--workspace', 'fresh-workspace', repo=repo)
        self.assertIn('/tour', json.loads(self.calls.read_text())[-1])

    def test_cli_start_failure_leaves_the_tour_available_for_retry(self):
        repo = self.fresh_project()
        args = ('--launch', '--setup-complete', '--workspace', 'fresh-workspace')
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(orchestrator, 'bounded_paseo', side_effect=[
                    b'[]', orchestrator.PaseoStartError('paseo run could not start')]):
            with self.assertRaises(orchestrator.PaseoStartError):
                orchestrator.main([str(repo), *args])
        self.run_kit(*args, repo=repo)
        self.assertIn('/tour', json.loads(self.calls.read_text())[-1])

    def test_ambiguous_guided_launch_reuses_agent_after_reconciliation(self):
        repo = self.fresh_project()
        self.env['TEST_AGENT_FILE'] = str(self.base/'agents.json')
        self.env['TEST_LAUNCH_FAILURE'] = 'overflow'
        args = ('--launch', '--setup-complete', '--workspace', 'fresh-workspace')
        failed = self.run_kit(*args, repo=repo, ok=False)
        self.assertIn('The agent may have started', failed.stderr)
        self.assertEqual(failed.returncode, 2)
        del self.env['TEST_LAUNCH_FAILURE']
        self.assertEqual(self.run_kit(*args, repo=repo).stdout.strip(), 'agent-new')
        self.assertEqual(self.launches.read_text().splitlines(), ['run'])

    def test_unreconciled_launch_does_not_create_another_agent(self):
        repo = self.fresh_project()
        self.env['TEST_LAUNCH_FAILURE'] = 'overflow'
        args = ('--launch', '--setup-complete', '--workspace', 'fresh-workspace')
        self.assertEqual(self.run_kit(*args, repo=repo, ok=False).returncode, 2)
        del self.env['TEST_LAUNCH_FAILURE']
        retry = self.run_kit(*args, repo=repo, ok=False)
        self.assertEqual(retry.returncode, 2)
        self.assertIn('earlier launch is unconfirmed', retry.stderr)
        self.assertIn('--label agent-kit.launch=', retry.stderr)
        self.assertEqual(self.launches.read_text().splitlines(), ['run'])

    def test_concurrent_guided_launches_start_only_one_agent(self):
        repo = self.fresh_project()
        self.env['TEST_AGENT_FILE'] = str(self.base/'agents.json')
        command = [ROOT/'agent-kit', 'orchestrator', str(repo), '--launch',
                   '--setup-complete', '--workspace', 'fresh-workspace']
        with subprocess.Popen(command, cwd=self.base, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as first:
            second = subprocess.run(command, cwd=self.base, env=self.env,
                                    capture_output=True, text=True, timeout=15)
            stdout, stderr = first.communicate(timeout=15)
        self.assertEqual(first.returncode, 0, stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(stdout.strip(), 'agent-new')
        self.assertEqual(second.stdout.strip(), 'agent-new')
        self.assertEqual(self.launches.read_text().splitlines(), ['run'])

    def test_non_technical_owner_is_required(self):
        repo = self.fresh_project()
        (repo/'agent-kit.toml').write_text('[orchestrator]\naudience = "non-technical"\nowner = "  "\n')
        result = self.run_kit(ok=False, repo=repo)
        self.assertEqual(result.returncode, 2)
        self.assertIn('orchestrator.owner must be nonempty text', result.stderr)


if __name__ == '__main__':
    unittest.main()
