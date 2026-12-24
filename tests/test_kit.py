import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_isolation import IsolatedTestCase
from urllib.parse import unquote
from durable_fixtures import durable_fixture

ROOT=Path(__file__).resolve().parents[1]
TAG='v'+(ROOT/'VERSION').read_text().strip()
sys.path.insert(0,str(ROOT))
import generate
from sync import identity, state_path

def run(*args, cwd=None, env=None, ok=True, input=None):
    p=subprocess.run([str(a) for a in args],cwd=cwd,env=env,text=True,input=input,capture_output=True)
    if ok and p.returncode: raise AssertionError(f'{args}: {p.stdout}\n{p.stderr}')
    return p

class KitTests(IsolatedTestCase):
    @classmethod
    def setUpClass(cls):
        cls.release=tempfile.TemporaryDirectory(prefix='agent-kit-test-release-')
        cls.source=Path(cls.release.name)/'source'
        shutil.copytree(ROOT,cls.source,ignore=shutil.ignore_patterns('.git','__pycache__','node_modules'))
        run('git','init','-b','main',cwd=cls.source)
        run('git','add','.',cwd=cls.source)
        run('git','-c','user.name=Test','-c','user.email=test@example.test','commit','-m','Release fixture',cwd=cls.source)
        run('git','tag',TAG,cwd=cls.source)
    @classmethod
    def tearDownClass(cls): cls.release.cleanup()
    def setUp(self):
        self.temp=durable_fixture('agent-kit-test-'); self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name); self.origin=self.base/'origin'; self.origin.mkdir()
        run('git','init','-b','main',cwd=self.origin)
        (self.origin/'AGENTS.md').write_text('Project rules stay here.\n')
        (self.origin/'README.md').write_text('Small test repository\n')
        run('git','add','.',cwd=self.origin)
        run('git','-c','user.name=Test','-c','user.email=test@example.test','commit','-m','Initial',cwd=self.origin)
        self.repo=self.base/'clone'; run('git','clone',self.origin,self.repo)
        self.env={**os.environ,'AGENT_KIT_CONFIG_HOME':str(self.base/'config'),'AGENT_KIT_DATA_HOME':str(self.base/'data'),'GIT_CONFIG_NOSYSTEM':'1','HEAVY_STATE_DIR':str(self.base/'heavy-state')}
        self.env.update(XDG_STATE_HOME=str(self.base/'state'), PASEO_HOME=str(self.base/'paseo'))
        self.env.pop('HEAVY_SCHEDULER', None)
    def cli(self,*args,ok=True):
        return run(sys.executable,ROOT/'sync.py',*args,env=self.env,ok=ok)
    def sync(self,mode,repo=None):
        return self.cli('sync',repo or self.repo,'--mode',mode,'--version',TAG,'--source',self.source)

    def test_temporary_linked_sync_writes_only_to_target(self):
        with tempfile.TemporaryDirectory() as scratch:
            linked = Path(scratch)/'linked'
            run('git', 'worktree', 'add', '-b', 'linked', linked, cwd=self.repo)
            # Hook environments may still point at the primary checkout.
            self.env.update(GIT_DIR=str(self.repo/'.git'), GIT_WORK_TREE=str(self.repo))
            result = self.sync('shared', linked)
            registry = json.loads(self.cli('status').stdout)
            main, common = identity(self.repo)
            self.assertEqual(registry[str(common)]['repo'], str(main))
            self.assertTrue(result.stdout.startswith(f'{linked.resolve()}: shared '))
            self.assertTrue((linked/'agent-kit.toml').exists())
            self.assertTrue((linked/'.agent-kit/MANIFEST.json').exists())
            self.assertTrue(state_path(common, linked.resolve()).exists())
            self.assertFalse(state_path(common, main).exists())
            self.assertEqual(run('git', 'status', '--porcelain', cwd=main).stdout, '')
            # Even when doctor is launched from vendored code, it writes no bytecode there.
            doctor = run(linked/'.agent-kit/agent-kit', 'doctor', linked, cwd=main, env=self.env)
            self.assertEqual(json.loads(doctor.stdout)['repo'], str(linked.resolve()))
            self.assertFalse(list((linked/'.agent-kit').rglob('__pycache__')))

    def test_paseo_linked_sync_registers_main_checkout(self):
        linked = self.base/'.paseo/worktrees/example-project/linked'
        linked.parent.mkdir(parents=True)
        run('git', 'worktree', 'add', '-b', 'linked', linked, cwd=self.repo)
        self.sync('shared', linked)
        registry = json.loads(self.cli('status').stdout)
        self.assertEqual(registry[str(self.repo.resolve()/'.git')]['repo'], str(self.repo.resolve()))

    def test_temporary_main_checkout_is_refused_before_registry_write(self):
        with tempfile.TemporaryDirectory() as scratch:
            run('git', 'init', scratch)
            result = self.cli('sync', scratch, '--mode', 'shared', ok=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn('durable main checkout', result.stderr)
            self.assertFalse((self.base/'config/repos.toml').exists())

    def test_registry_prune_previews_and_backs_up_original(self):
        self.sync('shared')
        registry = self.base/'config/repos.toml'
        with registry.open('a') as stream:
            stream.write(f'\n[repos."/missing/.git"]\nmode = "shared"\nrepo = {json.dumps(str(self.base/"missing"))}\n')
        original = registry.read_bytes()
        preview = json.loads(self.cli('registry', 'prune').stdout)
        self.assertEqual(list(preview['missing']), ['/missing/.git'])
        self.assertIsNone(preview['backup'])
        self.assertEqual(registry.read_bytes(), original)
        report = json.loads(self.cli('doctor', self.base/'missing', ok=False).stdout)
        self.assertIn('agent-kit registry prune', report['errors'][0])
        applied = json.loads(self.cli('registry', 'prune', '--apply').stdout)
        self.assertEqual(Path(applied['backup']).read_bytes(), original)
        self.assertNotIn('/missing/.git', self.cli('status').stdout)
        self.assertIsNone(json.loads(self.cli('registry', 'prune', '--apply').stdout)['backup'])

    def test_test_registry_guard_blocks_config_override(self):
        guard = self.base/'registry-guard'
        registry = self.base/'config/repos.toml'
        guard.write_text(str(registry.resolve()))
        self.env['AGENT_KIT_TEST_REGISTRY_GUARD'] = str(guard)
        result = self.cli('status', ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('attempted to access the machine registry', result.stderr)
        self.assertTrue(guard.with_suffix('.violation').exists())
        self.assertFalse(registry.exists())

    def test_prune_preserves_live_private_checkout_with_legacy_entry(self):
        self.sync('private')
        registry = self.base/'config/repos.toml'
        original = registry.read_text().replace(json.dumps(str(self.repo.resolve()))+'\n',
                                                json.dumps(str(self.base/'removed-linked-checkout'))+'\n')
        registry.write_text(original)
        report = json.loads(self.cli('registry', 'prune', '--apply').stdout)
        self.assertEqual(report['missing'], {})
        self.assertEqual(registry.read_text(), original)

    def test_prune_preserves_bare_common_dir_with_surviving_linked_checkout(self):
        registry = self.base/'config/repos.toml'
        registry.parent.mkdir()
        common = self.base/'bare.git'
        run('git', 'clone', '--bare', self.repo, common)
        linked = self.base/'surviving-worktree'
        run('git', 'worktree', 'add', '-b', 'surviving', linked, cwd=common)
        original = (f'[repos.{json.dumps(str(common))}]\nmode = "private"\n'
                    f'repo = {json.dumps(str(self.base/"removed-linked-checkout"))}\n')
        registry.write_text(original)
        report = json.loads(self.cli('registry', 'prune', '--apply').stdout)
        self.assertEqual(report['missing'], {})
        self.assertEqual(registry.read_text(), original)

    def test_prune_refuses_to_change_retained_toml_extensions(self):
        self.sync('shared')
        registry = self.base/'config/repos.toml'
        with registry.open('a') as stream:
            stream.write('extension = { enabled = true }\n'
                         f'\n[repos."/missing/.git"]\nrepo = {json.dumps(str(self.base/"missing"))}\n')
        original = registry.read_bytes()
        result = self.cli('registry', 'prune', '--apply', ok=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn('additional TOML data', result.stderr)
        self.assertEqual(registry.read_bytes(), original)

    def test_doctor_checks_registered_shared_overlay_and_configured_hooks(self):
        self.sync('shared')
        run('git', 'config', 'core.hooksPath', '.husky/_', cwd=self.repo)
        hooks = self.repo/'.husky/_'
        for state in ('missing', 'empty', 'non-executable', 'executable'):
            with self.subTest(state=state):
                if state == 'empty':
                    hooks.mkdir(parents=True)
                elif state == 'non-executable':
                    (hooks/'pre-push').touch(mode=0o600)
                elif state == 'executable':
                    (hooks/'pre-push').chmod(0o700)
                report = json.loads(self.cli('doctor', self.repo).stdout)
                hook_warnings = [warning for warning in report['warnings'] if 'hook setup' in warning]
                self.assertEqual(bool(hook_warnings), state != 'executable')
        (self.repo/'agent-kit.toml').unlink()
        report = json.loads(self.cli('doctor', self.repo, ok=False).stdout)
        self.assertTrue(any('intended checkout path' in error for error in report['errors']))

    def test_doctor_warns_about_older_paseo_without_failing(self):
        self.sync('private')
        binaries = self.base/'bin'
        binaries.mkdir()
        paseo = binaries/'paseo'
        paseo.write_text("#!/bin/sh\n[ \"$#\" = 1 ] && [ \"$1\" = --version ] || exit 4\nprintf '0.0.1\\n'\n")
        paseo.chmod(0o700)
        self.env['PATH'] = str(binaries) + os.pathsep + os.environ['PATH']
        report = json.loads(self.cli('doctor', self.repo).stdout)
        self.assertTrue(report['ok'])
        cli = next(check for check in report['paseo'] if check['component'] == 'cli')
        self.assertEqual(cli['status'], 'older')
        self.assertTrue(any(f"Update the Paseo CLI to {cli['minimum']} or later." in warning
                            for warning in report['warnings']))

    def test_generated_rules_and_adapters_use_the_stable_command(self):
        config = ROOT/'core/templates/agent-kit.toml'
        for private in (True, False):
            with self.subTest(private=private):
                generated = generate.outputs(self.repo, ROOT, config, private)
                instructions = generated['AGENTS.override.md' if private else 'AGENTS.md']
                for command in ('heavy', 'checkpoint', 'pr-watch', 'run-quiet', 'friction'):
                    self.assertIn(f'agent-kit {command}', instructions)
                lead = generated['.codex/skills/agent-kit-lead/SKILL.md']
                self.assertIn('agent-kit friction add', lead)
                for content in generated.values():
                    self.assertNotIn('/tools/', content)
                    self.assertNotIn(str(ROOT), content)
                self.assertEqual('.agent-kit/agent-kit' in instructions, not private)

    def test_role_scoped_startup_for_both_providers_and_modes(self):
        safety = 'Follow the repository instructions. Preserve unrelated work. Obtain explicit authority for reserved actions.'
        owner_questions = (
            'board ask ... --with-owner',
            "only if the owner's own chat message started the current turn",
            'file the Board question first',
            'agent message, callback, reminder or schedule',
            'End the turn',
        )
        role_sections = {
            'orchestrator': {'Orchestrator', 'Delivery friction', 'Review Process'},
            'lead': {'Lead', 'Delivery friction', 'Review Process'},
            'implementer': {'Implementer'},
            'reviewer': {'Reviewer', 'Review Process'},
            'risk-reviewer': {'Risk Reviewer', 'Reviewer', 'Review Process'},
            'watcher': {'Watcher'},
        }
        config = self.base/'roles.toml'
        template = (ROOT/'core/templates/agent-kit.toml').read_text()
        template = template.replace('[profiles]', '[profiles]\nreviewer = "Example Reviewer"')
        for mode in ('inline', 'compact'):
            config.write_text(template+f'\n[agents_md]\nmode = "{mode}"\n')
            for private in (True, False):
                with self.subTest(mode=mode, private=private):
                    out = generate.outputs(self.repo, ROOT, config, private)
                    codex = out['AGENTS.override.md' if private else 'AGENTS.md']
                    claude = out['CLAUDE.local.md' if private else 'CLAUDE.md']
                    if not private:
                        self.assertIn('@AGENTS.md', claude)
                        claude += codex
                    for root in (codex, claude):
                        effective = root + out.get(generate.GUIDE, '')
                        for required in (safety, '# Context hygiene', '# Token Policy', '# Handoff Format',
                                         '# Model Routing', 'Code Reviewer', 'Example Reviewer',
                                         'read no role skill', 'explicit authority', *owner_questions):
                            self.assertIn(required, effective)
                        self.assertFalse(re.findall(r'^# (?:Orchestrator|Lead|Implementer|Reviewer|Risk Reviewer|Watcher)$',
                                                    effective, re.M))
                    for role, expected in role_sections.items():
                        for path in [generate.skill_path(tool, role) for tool in generate.SKILL_DIRS] + [
                                f'.claude/commands/agent-kit-{role}.md']:
                            skill = out[path]
                            self.assertEqual(set(re.findall(r'^# ([^\n]+)$', skill, re.M)) - {f'agent-kit {role}'},
                                             expected | {'Owner questions'}, path)
                            for required in owner_questions:
                                self.assertIn(required, skill, path)

    def test_shared_offline_generation_and_drift(self):
        self.sync('shared'); self.assertEqual(self.cli('doctor',self.repo).returncode,0)
        self.assertIn('Project rules stay here.',(self.repo/'AGENTS.md').read_text())
        self.assertTrue((self.repo/'.agent-kit/tools/heavy').stat().st_mode&0o111)
        self.assertEqual(generate.generate(self.repo,self.repo/'.agent-kit',self.repo/'agent-kit.toml',check=True),[])
        before=(self.repo/'AGENTS.md').read_text(); self.sync('shared')
        self.assertEqual(before,(self.repo/'AGENTS.md').read_text())
        skill=self.repo/'.claude/skills/agent-kit-lead/SKILL.md'; skill.write_text('owner edit')
        self.assertNotEqual(self.sync_failure('shared').returncode,0)
        self.assertEqual(skill.read_text(),'owner edit')
    def sync_failure(self,mode): return self.cli('sync',self.repo,'--mode',mode,'--source',self.source,ok=False)

    def test_fresh_shared_worktree_upgrade(self):
        source = self.base/'source'
        run('git', 'clone', self.source, source)
        rule = source/'core/rules/orchestrator.md'
        rule.write_text(rule.read_text()+'\nUpgrade fixture rule.\n')
        run('git', 'add', '.', cwd=source)
        run('git', '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
            'commit', '-m', 'Update release fixture', cwd=source)
        run('git', 'tag', 'v-next', cwd=source)
        stable = self.base/'agent-kit'
        stable.symlink_to(ROOT/'agent-kit')
        template = (ROOT/'core/templates/agent-kit.toml').read_text()
        skill_name = '.claude/skills/agent-kit-orchestrator/SKILL.md'
        for provider in ('claude', 'codex', 'mixed'):
            with self.subTest(provider=provider):
                repo = self.base/provider
                run('git', 'clone', self.origin, repo)
                config = self.base/'compact.toml'
                lead = 'codex' if provider == 'mixed' else provider
                orchestrator = 'claude' if provider == 'mixed' else provider
                profiles = f'lead = "{lead}-lead"\norchestrator = "{orchestrator}-orchestrator"'
                config.write_text(template.replace('[profiles]', '[profiles]\n'+profiles)
                                  +'\n[agents_md]\nmode = "compact"\n')
                self.cli('sync', repo, '--mode', 'shared', '--version', TAG,
                         '--source', source, '--overlay', config)
                run('git', 'add', '.', cwd=repo)
                run('git', '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                    'commit', '-m', 'Vendor shared instructions', cwd=repo)
                tree = self.base/'.paseo/worktrees'/provider/'adoption'
                tree.parent.mkdir(parents=True)
                run('git', 'worktree', 'add', '--detach', tree, cwd=repo)

                doctor = run(stable, 'doctor', tree, cwd=repo, env=self.env, ok=False)
                self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
                self.assertTrue(json.loads(doctor.stdout)['ok'])

                stale_skill = tree/skill_name
                original = stale_skill.read_bytes()
                stale_skill.write_bytes(original+b'Owner edit.\n')
                doctor = self.cli('doctor', tree, ok=False)
                self.assertEqual(doctor.returncode, 1)
                self.assertIn('missing or stale: '+skill_name, json.loads(doctor.stdout)['errors'])
                stale_skill.write_bytes(original)

                inline = self.base/'inline.toml'
                inline.write_text(config.read_text().replace('mode = "compact"', 'mode = "inline"'))
                # The requested overlay is independent of the committed ownership baseline.
                (tree/'agent-kit.toml').write_text(template)
                guide = tree/generate.GUIDE
                skill = tree/skill_name
                vendor_rule = tree/'.agent-kit/core/rules/orchestrator.md'
                args = ('sync', tree, '--mode', 'shared', '--version', 'v-next',
                        '--source', source, '--overlay', inline)
                for path, error in (
                    (skill, 'unmanaged or modified output: '+skill_name),
                    (guide, 'unmanaged or modified output: '+generate.GUIDE),
                    (vendor_rule, 'vendored files modified'),
                ):
                    with self.subTest(file=path.name):
                        original = path.read_bytes()
                        edited = original+b'Owner edit.\n'
                        path.write_bytes(edited)
                        failed = self.cli(*args, ok=False)
                        self.assertEqual(failed.returncode, 2)
                        self.assertIn(error, failed.stderr)
                        self.assertEqual(path.read_bytes(), edited)
                        path.write_bytes(original)

                instructions = tree/'AGENTS.md'
                instructions.write_text(instructions.read_text()+'\nAdditional project rules.\n')
                guide_digest = hashlib.sha256(guide.read_bytes()).hexdigest()
                canonical_tree, common = identity(tree)
                main_receipt = state_path(common, repo.resolve())
                main_state = json.loads(main_receipt.read_text())
                main_state['hash'] = 'stale-main-receipt'
                main_receipt.write_text(json.dumps(main_state))
                main_manifest = repo/'.agent-kit/MANIFEST.json'
                main_mtime = main_manifest.stat().st_mtime_ns
                result = self.cli(*args)
                self.assertTrue(result.stdout.startswith(f'{canonical_tree}: shared v-next '))
                self.assertEqual(run('git', 'status', '--porcelain', cwd=repo).stdout, '')
                self.assertEqual(main_manifest.stat().st_mtime_ns, main_mtime)
                self.assertEqual(json.loads(main_receipt.read_text()), main_state)
                installed = next((self.base/'data').glob('v-next-*'))
                self.assertEqual((tree/'.agent-kit/MANIFEST.json').stat().st_mtime_ns,
                                 (installed/'MANIFEST.json').stat().st_mtime_ns)
                self.assertIn('Upgrade fixture rule.', skill.read_text())
                self.assertIn(f'{orchestrator}-orchestrator', instructions.read_text())
                self.assertIn('Additional project rules.', instructions.read_text())
                self.assertNotIn('Upgrade fixture rule.', (repo/skill_name).read_text())
                self.assertFalse(guide.exists())
                receipt = state_path(common, canonical_tree)
                self.assertEqual(json.loads(receipt.read_text())['removed_guide'], guide_digest)
                self.cli(*args)
                self.assertEqual(json.loads(receipt.read_text())['removed_guide'], guide_digest)
                run(sys.executable, tree/'.agent-kit/generate.py', tree, '--check')
                self.cli('doctor', tree)

    def test_opted_in_sync_defaults_to_compact_and_keeps_project_routing(self):
        for mode in ('shared', 'private'):
            with self.subTest(mode=mode):
                repo = self.base / mode
                run('git', 'clone', self.origin, repo)
                (repo / '.agent-kit-instructions.toml').write_text('')
                (repo / 'AGENTS.md').write_text('## Instruction routing\n\nProject rules.\n')
                (repo / 'CLAUDE.md').write_text('@AGENTS.md\n')
                self.sync(mode, repo)
                name = 'AGENTS.override.md' if mode == 'private' else 'AGENTS.md'
                self.assertIn('Project rules.', (repo / name).read_text())
                self.assertTrue((repo / generate.GUIDE).exists())
                self.assertEqual((repo / 'CLAUDE.md').read_text(), '@AGENTS.md\n')
                explicit = self.base / 'explicit.toml'
                explicit.write_text((ROOT / 'core/templates/agent-kit.toml').read_text()
                                    + '\n[agents_md]\nmode = "inline"\n')
                self.cli('sync', repo, '--source', self.source, '--overlay', explicit)
                self.assertFalse((repo / generate.GUIDE).exists())

    def test_instruction_mode_round_trip(self):
        overlay = ROOT/'core/templates/agent-kit.toml'
        config = self.base/'compact.toml'
        config.write_text(overlay.read_text()+'\n[agents_md]\nmode = "compact"\n')
        explicit_inline = self.base/'inline.toml'
        explicit_inline.write_text(overlay.read_text()+'\n[agents_md]\nmode = "inline"\n')
        for mode in ('shared', 'private'):
            with self.subTest(mode=mode):
                repo = self.base/mode
                run('git', 'clone', self.origin, repo)
                self.sync(mode, repo)
                entrypoints = ('AGENTS.md', 'CLAUDE.md') if mode == 'shared' else (
                    'AGENTS.override.md', 'CLAUDE.local.md')
                inline = {name: (repo/name).read_text() for name in entrypoints}
                self.assertIn('# Model Routing', inline[entrypoints[0]])
                role_skill = repo/'.agents/skills/agent-kit-lead/SKILL.md'
                inline_skill = role_skill.read_bytes()
                self.cli('sync', repo, '--source', self.source, '--overlay', config)
                compact = {name: (repo/name).read_text() for name in entrypoints}
                for name, text in compact.items():
                    if name == 'CLAUDE.md':
                        self.assertEqual(text, inline[name])
                        self.assertIn('@AGENTS.md', text)
                        continue
                    block = generate.BEGIN + text.split(generate.BEGIN)[1].split(generate.END)[0] + generate.END
                    self.assertLessEqual(len(block.encode('utf-8')), 1500)
                    for essential in ('role=<exact Paseo profile name>', 'Before acting',
                                      '#universal-rules', 'agent-kit run-quiet', 'missing from PATH',
                                      'Follow the repository instructions.', generate.GUIDE):
                        self.assertIn(essential, block)
                    self.assertNotIn('# Model Routing', block)
                self.assertEqual(role_skill.read_bytes(), inline_skill)
                guide = repo/generate.GUIDE
                guide_text = guide.read_text()
                for command in ('run-quiet', 'heavy', 'pr-watch', 'checkpoint', 'friction'):
                    self.assertIn(f'`agent-kit {command}`', guide_text)
                self.assertNotIn('/tools/', guide_text)
                self.assertEqual('`.agent-kit/agent-kit`' in guide_text, mode == 'shared')
                index = guide_text.split('## Role skills\n', 1)[1]
                links = [(repo/unquote(url)).resolve() for url in re.findall(r'\]\(([^)]+)\)', index)]
                release = repo/'.agent-kit' if mode == 'shared' else next((self.base/'data').iterdir())
                rules = sorted((release/'core/rules').glob('*.md'))
                skills = [repo/generate.skill_path(tool, role) for tool in generate.SKILL_DIRS
                          for role in generate.ROLES]
                self.assertCountEqual(links, [path.resolve() for path in rules + skills])
                self.assertTrue(all(path.is_file() for path in links))
                self.cli('doctor', repo)
                self.cli('sync', repo, '--source', self.source)
                self.assertEqual(guide.read_text(), guide_text)
                self.assertEqual({name: (repo/name).read_text() for name in entrypoints}, compact)
                if mode == 'private':
                    self.assertEqual(run('git', 'status', '--porcelain', cwd=repo).stdout, '')
                    worktree = self.base/'compact-worktree'
                    run('git', 'worktree', 'add', '-b', 'compact', worktree, cwd=repo, env=self.env)
                    self.cli('doctor', worktree)
                    worktree_guide = worktree/generate.GUIDE
                    compact_worktree_guide = worktree_guide.read_bytes()
                for inline_config in (explicit_inline, overlay):
                    self.cli('sync', repo, '--source', self.source, '--overlay', inline_config)
                    self.assertFalse(guide.exists())
                    self.assertEqual({name: (repo/name).read_text() for name in entrypoints}, inline)
                    self.cli('doctor', repo)
                if mode == 'private':
                    self.assertEqual(worktree_guide.read_bytes(), compact_worktree_guide)
                    self.cli('sync', worktree, '--source', self.source)
                    self.assertFalse(worktree_guide.exists())
                    self.cli('doctor', worktree)

    def test_compact_offline_generation_links_long_safety(self):
        self.sync('shared')
        kit = self.repo/'.agent-kit'
        config = self.repo/'agent-kit.toml'
        inline = config.read_text()
        original = (self.repo/'AGENTS.md').read_bytes()
        safety = 'é' * 700
        compact = re.sub(r'^safety_prelude = .*$', f'safety_prelude = "{safety}"', inline, flags=re.M)
        config.write_text(compact+'\n[agents_md]\nmode = "compact"\n')
        run(sys.executable, kit/'generate.py', self.repo)
        block = (self.repo/'AGENTS.md').read_bytes().split(generate.BEGIN.encode(), 1)[1]
        self.assertLessEqual(len(block) + len(generate.BEGIN), 1500)
        self.assertIn(b'#project-safety', block)
        self.assertNotIn(safety.encode(), block)
        self.assertIn(f'## Project safety\n\n{safety}\n', (self.repo/generate.GUIDE).read_text())
        run(sys.executable, kit/'generate.py', self.repo, '--check')
        self.cli('doctor', self.repo)
        config.write_text(inline)
        self.assertEqual(run(sys.executable, kit/'generate.py', self.repo, '--check', ok=False).returncode, 1)
        run(sys.executable, kit/'generate.py', self.repo)
        self.assertFalse((self.repo/generate.GUIDE).exists())
        self.assertEqual((self.repo/'AGENTS.md').read_bytes(), original)
        run(sys.executable, kit/'generate.py', self.repo, '--check')
        self.cli('doctor', self.repo)

    def test_doctor_checks_compact_targets_and_manifest(self):
        config = self.base/'compact.toml'
        config.write_text((ROOT/'core/templates/agent-kit.toml').read_text()+'\n[agents_md]\nmode = "compact"\n')
        self.cli('sync', self.repo, '--mode', 'shared', '--source', self.source, '--overlay', config)
        self.cli('doctor', self.repo)
        guide = self.repo/generate.GUIDE
        skill = self.repo/'.claude/skills/agent-kit-orchestrator/SKILL.md'
        rule = self.repo/'.agent-kit/core/rules/model-routing.md'
        saved = guide.read_bytes()
        guide.write_bytes(saved.replace(b'core/rules/model-routing.md', b'core/rules/missing.md'))
        result = self.cli('doctor', self.repo, ok=False)
        self.assertIn('missing or stale: '+generate.GUIDE, json.loads(result.stdout)['errors'])
        result = self.cli('sync', self.repo, '--source', self.source,
                          '--overlay', ROOT/'core/templates/agent-kit.toml', ok=False)
        self.assertIn('unmanaged or modified output: '+generate.GUIDE, result.stderr)
        self.assertIn(b'core/rules/missing.md', guide.read_bytes())
        guide.write_bytes(saved)
        saved = skill.read_bytes()
        skill.unlink()
        result = self.cli('doctor', self.repo, ok=False)
        self.assertIn('missing or stale: '+str(skill.relative_to(self.repo)), json.loads(result.stdout)['errors'])
        skill.write_bytes(saved)
        saved = rule.read_bytes()
        for content in (None, b'modified vendored rule'):
            if content is None:
                rule.unlink()
            else:
                rule.write_bytes(content)
            result = self.cli('doctor', self.repo, ok=False)
            self.assertIn('release drift', json.loads(result.stdout)['errors'])
            rule.write_bytes(saved)
        identical = self.base/'same-rule.md'
        identical.write_bytes(saved)
        rule.unlink()
        rule.symlink_to(identical)
        result = self.cli('doctor', self.repo, ok=False)
        self.assertIn('symlinked rule: model-routing.md', json.loads(result.stdout)['errors'])
        rule.unlink()
        rule.write_bytes(saved)
        self.cli('doctor', self.repo)

    def test_agents_md_overlay_rejects_invalid_settings(self):
        config = ROOT/'core/templates/agent-kit.toml'
        data = generate.overlay(config)
        for options in ('compact', {'mode': 'short'}, {'mode': 'compact', 'unknown': True}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'agents_md'):
                generate.validate_overlay({**data, 'agents_md': options})
        for options in ({'guide_header': 'Lifecycle'}, {'mode': 'inline', 'guide_header': 'Lifecycle'},
                        {'mode': 'compact', 'guide_header': ' '}, {'mode': 'compact', 'guide_header': 3},
                        {'mode': 'compact', 'guide_header': '\n'.join(['x'] * 16)},
                        {'mode': 'compact', 'guide_header': generate.BEGIN}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'guide_header'):
                generate.validate_overlay({**data, 'agents_md': options})

    def test_compact_guide_header_from_overlay(self):
        self.sync('shared')
        kit = self.repo/'.agent-kit'
        config = self.repo/'agent-kit.toml'
        header = '**Documentation lifecycle:** generated-local\n**Ownership:** Generated by agent-kit.'
        config.write_text(config.read_text() + '\n[agents_md]\nmode = "compact"\nguide_header = '
                          + json.dumps(header) + '\n')
        run(sys.executable, kit/'generate.py', self.repo)
        guide = (self.repo/generate.GUIDE).read_text()
        self.assertTrue(guide.startswith(generate.GUIDE_HEADER + '\n' + header + '\n\n# Agent-kit guide\n'))
        self.assertIn('**Ownership:** Generated by agent-kit.', guide.splitlines()[:20])
        run(sys.executable, kit/'generate.py', self.repo, '--check')
        self.cli('doctor', self.repo)

    def test_private_clean_excluded_and_plain_worktree(self):
        self.sync('private')
        self.assertEqual(run('git','status','--porcelain',cwd=self.repo).stdout,'')
        self.assertFalse((self.repo/'agent-kit.toml').exists()); self.assertFalse((self.repo/'.gitignore').exists())
        self.assertIn('AGENTS.override.md',run('git','check-ignore','AGENTS.override.md',cwd=self.repo).stdout)
        worktree=self.base/'new-worktree'
        run('git','worktree','add','-b','scratch',worktree,cwd=self.repo,env=self.env)
        self.assertEqual(run('git','status','--porcelain',cwd=worktree).stdout,'')
        self.cli('doctor',worktree)
        registry=json.loads(self.cli('status').stdout); installed=Path(next(iter(registry.values()))['kit'])
        env={**self.env}; env.pop('HEAVY_SCHEDULER',None)
        run(installed/'tools/heavy','unit-test','--',sys.executable,'-c','print(42)',cwd=worktree,env=env)
        self.assertIn('safety_prelude',json.loads(run(installed/'tools/checkpoint','schema',cwd=worktree).stdout))
        run(installed/'tools/pr-watch','--help',cwd=worktree)
        self.assertIn('Project rules stay here.',(worktree/'AGENTS.override.md').read_text())
        (worktree/'AGENTS.override.md').unlink()
        self.assertNotEqual(self.cli('doctor',worktree,ok=False).returncode,0)
    def test_private_preserves_husky_chain(self):
        hookdir=self.repo/'.husky/_'; hookdir.mkdir(parents=True)
        marker=self.base/'hook-ran'
        hook=hookdir/'post-checkout'; hook.write_text('#!/bin/sh\nprintf ran >> '+str(marker)+'\n'); hook.chmod(0o755)
        run('git','add','.husky',cwd=self.repo)
        run('git','-c','user.name=Test','-c','user.email=test@example.test','commit','-m','Hooks',cwd=self.repo)
        run('git','config','core.hooksPath','.husky/_',cwd=self.repo)
        self.sync('private'); wt=self.base/'husky-worktree'
        run('git','worktree','add','-b','scratch',wt,cwd=self.repo,env=self.env)
        self.assertEqual(marker.read_text(),'ran'); self.cli('doctor',wt)
    def test_resync_keeps_original_hook_chain_and_doctor_checks_hook(self):
        self.sync('private'); self.sync('private')
        common=Path(run('git','rev-parse','--path-format=absolute','--git-common-dir',cwd=self.repo).stdout.strip())
        metadata=json.loads((common/'agent-kit-hook.json').read_text())
        self.assertEqual(metadata['previous'],str(common/'hooks'))
        self.assertFalse((common/'agent-kit-hooks/push-to-checkout').exists())
        self.assertFalse((common/'agent-kit-hooks/fsmonitor-watchman').exists())
        self.cli('doctor',self.repo)
        (common/'agent-kit-hooks/post-checkout').unlink()
        result = self.cli('doctor', self.repo, ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('dispatcher', json.loads(result.stdout)['warnings'][0])
    def test_private_preserves_edited_owned_override(self):
        self.sync('private')
        local=self.repo/'AGENTS.override.md'; text=local.read_text()+'\nOwner edit\n'; local.write_text(text)
        self.assertNotEqual(self.sync_failure('private').returncode,0)
        self.assertEqual(local.read_text(),text)
    def test_private_hook_with_evidence_dir_materializes_new_worktree(self):
        # Overlay validation runs on a temporary copy outside any repository.
        self.sync('private')
        overlay=next((self.base/'config'/'overlays').glob('*.toml'))
        overlay.write_text(overlay.read_text().replace('\n','\nevidence_dir = "'+str(self.base.resolve()/'evidence')+'"\n',1))
        self.sync('private')
        worktree=self.base/'hooked'
        run('git','worktree','add','-b','hooked',worktree,cwd=self.repo,env=self.env)
        self.assertIn('Project rules stay here.',(worktree/'AGENTS.override.md').read_text())
        self.cli('doctor',worktree)
    def test_private_sync_materializes_only_the_named_checkout(self):
        first=self.base/'existing one'; second=self.base/'existing-two'
        run('git','worktree','add','-b','first',first,cwd=self.repo)
        run('git','worktree','add','-b','second',second,cwd=self.repo)
        result=self.sync('private', first)
        self.assertIn('one-time human/orchestrator',result.stdout)
        self.cli('doctor', first)
        for repo in (self.repo,first,second):
            self.assertEqual(run('git','status','--porcelain',cwd=repo).stdout,'')
        for repo in (self.repo, second):
            self.assertFalse((repo/'AGENTS.override.md').exists())
            self.assertFalse((repo/'CLAUDE.local.md').exists())
    def test_private_linked_sync_preserves_relative_hooks_in_each_worktree(self):
        linked = self.base/'.paseo/worktrees/example-project/relative-hooks'
        linked.parent.mkdir(parents=True)
        run('git', 'worktree', 'add', '--detach', linked, cwd=self.repo)
        run('git', 'config', 'core.hooksPath', '.husky/_', cwd=self.repo)
        for repo, hook, expected in ((self.repo, 'pre-commit', 'main hook'),
                                     (linked, 'pre-push', 'linked hook')):
            path = repo/'.husky/_'/hook
            path.parent.mkdir(parents=True)
            path.write_text(f'#!/bin/sh\necho "{expected}"\n')
            path.chmod(0o700)

        self.sync('private')
        before = run('git', 'hook', 'run', '--ignore-missing', 'pre-commit', cwd=self.repo, env=self.env)
        self.assertIn('main hook', before.stdout + before.stderr)
        self.sync('private', linked)

        for repo, hook, expected in ((self.repo, 'pre-commit', 'main hook'),
                                     (linked, 'pre-push', 'linked hook')):
            result = run('git', 'hook', 'run', '--ignore-missing', hook, cwd=repo, env=self.env)
            self.assertIn(expected, result.stdout + result.stderr)
        self.assertFalse((self.repo/'.git/agent-kit-hooks/pre-rebase').exists())
    def test_receive_hook_discovery_uses_the_git_directory(self):
        linked = self.base/'receive-hook-sibling'
        run('git', 'worktree', 'add', '--detach', linked, cwd=self.repo)
        run('git', 'config', 'core.hooksPath', '.husky/_', cwd=self.repo)
        sibling_hook = linked/'.husky/_/push-to-checkout'
        sibling_hook.parent.mkdir(parents=True)
        sibling_hook.write_text('#!/bin/sh\nexit 0\n')
        sibling_hook.chmod(0o700)

        self.sync('private')
        common = self.repo/'.git'
        dispatcher = common/'agent-kit-hooks/push-to-checkout'
        self.assertFalse(dispatcher.exists())

        receive_hook = common/'.husky/_/push-to-checkout'
        receive_hook.parent.mkdir(parents=True)
        shutil.copy2(sibling_hook, receive_hook)
        self.sync('private', linked)
        self.assertTrue(os.access(dispatcher, os.X_OK))
    def test_private_sync_accepts_target_with_prunable_sibling(self):
        stale=self.base/'stale-tmp'; good=self.base/'good-two'
        run('git','worktree','add','-b','stale',stale,cwd=self.repo)
        run('git','worktree','add','-b','good2',good,cwd=self.repo)
        (stale/'.git').unlink()  # e.g. macOS tmp cleanup removed the gitdir file
        result=self.sync('private', good)
        self.assertNotIn(str(stale.resolve()),result.stdout)
        self.cli('doctor',good)
    def test_existing_worktree_conflict_is_preserved_and_reported(self):
        bad=self.base/'conflicting'; good=self.base/'good'
        run('git','worktree','add','-b','bad',bad,cwd=self.repo)
        run('git','worktree','add','-b','good',good,cwd=self.repo)
        (bad/'AGENTS.override.md').write_text('Owner local instructions')
        result=self.cli('sync', bad, '--mode', 'private', '--source', self.source, ok=False)
        self.assertEqual(result.returncode,2); self.assertIn('unmanaged or modified output',result.stderr)
        self.assertEqual((bad/'AGENTS.override.md').read_text(),'Owner local instructions')
        self.assertFalse((good/'AGENTS.override.md').exists())
        self.sync('private', good)
        self.cli('doctor',good)
    def test_private_global_hook_override_fails_before_outputs(self):
        global_config=self.base/'gitconfig'; global_config.write_text('[core]\n hooksPath = /unused/example-hooks\n')
        self.env['GIT_CONFIG_GLOBAL']=str(global_config)
        self.assertNotEqual(self.sync_failure('private').returncode,0)
        self.assertFalse((self.repo/'AGENTS.override.md').exists())
        self.assertEqual(run('git','status','--porcelain',cwd=self.repo).stdout,'')
    def test_private_refuses_tracked_output(self):
        (self.repo/'AGENTS.override.md').write_text('Owned instruction')
        run('git','add','AGENTS.override.md',cwd=self.repo)
        self.assertNotEqual(self.sync_failure('private').returncode,0)
        self.assertEqual((self.repo/'AGENTS.override.md').read_text(),'Owned instruction')
    def test_private_refuses_unowned_override(self):
        (self.repo/'AGENTS.override.md').write_text('Owner local override')
        self.assertNotEqual(self.sync_failure('private').returncode,0)
    def test_release_tampering_and_missing_tag(self):
        self.assertNotEqual(self.cli('sync',self.repo,'--mode','private','--version','nope','--source',self.source,ok=False).returncode,0)
        self.sync('private'); cache=next((self.base/'data').iterdir()); (cache/'tools/heavy').write_text('bad')
        self.assertNotEqual(self.cli('doctor',self.repo,ok=False).returncode,0)
    def test_context_hygiene_in_all_generated_surfaces(self):
        rule=(ROOT/'core/rules/context-hygiene.md').read_text().strip()
        for private in (False, True):
            repo=self.base/('private-hygiene' if private else 'shared-hygiene')
            repo.mkdir()
            generated=generate.outputs(repo,ROOT,ROOT/'core/templates/agent-kit.toml',private)
            roots = ('AGENTS.override.md', 'CLAUDE.local.md') if private else ('AGENTS.md',)
            for name in roots:
                with self.subTest(private=private,path=name):
                    self.assertIn(rule, generated[name])
            for name in generated.keys() - set(roots):
                self.assertNotIn(rule, generated[name])
            generate.generate(repo,ROOT,ROOT/'core/templates/agent-kit.toml',private)
            self.assertEqual(generate.generate(repo,ROOT,ROOT/'core/templates/agent-kit.toml',private,check=True),[])

    def test_generated_attribution_shared_private_and_all_role_adapters(self):
        config=ROOT/'core/templates/agent-kit.toml'
        for private in (False,True):
            repo=self.base/('private-attribution' if private else 'shared-attribution')
            repo.mkdir()
            generate.generate(repo,ROOT,config,private=private)
            self.assertEqual(generate.generate(repo,ROOT,config,private=private,check=True),[])
            roots=('AGENTS.override.md','CLAUDE.local.md') if private else ('AGENTS.md',)
            adapters=[f'{tool}/skills/agent-kit-{role}/SKILL.md'
                      for tool in ('.claude','.codex','.agents') for role in generate.ROLES]
            adapters += [f'.claude/commands/agent-kit-{role}.md' for role in generate.ROLES]
            for name in (*roots,*adapters):
                with self.subTest(private=private,path=name):
                    own=(repo/name).read_text()
                    body=own if name in roots else (repo/roots[0]).read_text() + own
                    for rule in ('Archiving cascades to children',
                                 'messaging children does not protect them',
                                 'agent-kit agents reparent --from <old> --to <successor>',
                                 'Always archive via `agent-kit agents archive <agent-id>`',
                                 'Do not hand off for context size alone',
                                 're-read it immediately after every compaction'):
                        self.assertIn(rule,body)
                    self.assertNotIn('near 200k tokens',body)
                    for label in ('role=<exact Paseo profile name>',
                                  'paseo.parent-agent-id', 'parent=$PASEO_AGENT_ID',
                                  'predecessor=<old agent ID>', 'same `deliverable` label',
                                  'pr=<number>'):
                        self.assertIn(label,body)
                    if any(f'agent-kit-{role}' in name for role in ('orchestrator','lead')):
                        self.assertIn('Every agent you create must carry',own)
                        self.assertIn('create_agent` has no profile parameter',own)
                        self.assertIn('{"role":"Lead","deliverable":"short-slug"}',own)
                        self.assertIn('paseo run --label "role=Implementer"',own)
                        self.assertIn('Do not reload agents routinely',own)
                        self.assertIn('inherit it on every agent that Lead creates',own)

    def test_dependency_handoff_in_generated_role_adapters(self):
        config = ROOT/'core/templates/agent-kit.toml'
        expected = {
            'lead': (
                'Before ending a turn to wait on a dependency',
                '`board waiting DELIVERABLE --for owner` for standalone owner waits',
                '`board block` for other dependencies',
                'what you are waiting for, who owns it, and when the wait began',
                'Continue all work that can proceed independently',
                'Escalate immediately to the Orchestrator if the dependency has no active owner',
                'blocker, owner question, scope change, or deliverable completion',
                'Fleet-watch covers stalls and errors',
            ),
            'orchestrator': (
                "On a Lead's explicit completion report",
                'check the board for open dependencies',
                'make sure each has an active owner',
                'Create Leads with Paseo MCP `create_agent` and `notifyOnFinish:false`',
                'The `paseo run` CLI cannot set this flag',
                'use `notifyOnFinish:false` when prompting existing Leads',
            ),
        }
        for private in (False, True):
            generated = generate.outputs(self.repo, ROOT, config, private)
            for role, phrases in expected.items():
                adapters = [generate.skill_path(tool, role) for tool in ('.claude', '.codex', '.agents')]
                adapters.append(f'.claude/commands/agent-kit-{role}.md')
                for path in adapters:
                    with self.subTest(private=private, path=path):
                        for phrase in phrases:
                            self.assertIn(phrase, generated[path])

    def test_lead_web_review_ends_turn_while_waiting_in_generated_adapters(self):
        generated = generate.outputs(self.repo, ROOT, ROOT/'core/templates/agent-kit.toml', False)
        adapters = [generate.skill_path(tool, 'lead') for tool in generate.SKILL_DIRS]
        adapters.append('.claude/commands/agent-kit-lead.md')
        for path in adapters:
            with self.subTest(path=path):
                rule = generated[path].split('## Impeccable design review\n', 1)[1].split('\n## ', 1)[0]
                self.assertIn('For web live review, serve the session, route the Board question and end the turn.', rule)
                self.assertIn('Handle Impeccable review activity in subsequent turns', rule)
                self.assertIn('On **Revise**, route the updated proposal as a follow-up and end the turn again.', rule)
                self.assertNotIn('poll Impeccable until review ends', rule)
                self.assertIn('For native approval, link a loopback gallery of simulator/device screenshots', rule)

    def test_section_preserves_surrounding_content(self):
        old='before\n'+generate.BEGIN+'\nold\n'+generate.END+'\nafter\n'
        self.assertEqual(generate.section(old,'new'),'before\n'+generate.BEGIN+'\nnew\n'+generate.END+'\nafter\n')
        with self.assertRaises(ValueError): generate.section(generate.BEGIN,'new')
    def test_overlay_rejects_unknown_and_missing_safety(self):
        p=self.base/'overlay.toml'; p.write_text('schema_version=1\nproject="x"\n')
        with self.assertRaises(ValueError): generate.overlay(p)
        p.write_text((ROOT/'core/templates/agent-kit.toml').read_text()+'\ninvalid = 1\n')
        with self.assertRaises(ValueError): generate.overlay(p)
    def test_xdg_registry_and_cache_are_isolated(self):
        self.env.pop('AGENT_KIT_CONFIG_HOME',None); self.env.pop('AGENT_KIT_DATA_HOME',None)
        self.env['XDG_CONFIG_HOME']=str(self.base/'xdg-config'); self.env['XDG_DATA_HOME']=str(self.base/'xdg-data')
        self.sync('private')
        self.assertTrue((self.base/'xdg-config/agent-kit/repos.toml').exists())
        self.assertTrue((self.base/'xdg-data/agent-kit').is_dir())
        self.assertFalse((self.base/'config').exists())
        wt=self.base/'xdg-worktree'; run('git','worktree','add','-b','xdg-test',wt,cwd=self.repo,env=self.env)
        self.assertEqual(json.loads(self.cli('doctor',wt).stdout)['heavy']['mode'],'direct')
    def test_machine_config_discovery_environment_precedence_and_doctor(self):
        config=self.base/'config'; config.mkdir()
        scheduler=self.base/'fake-scheduler'; scheduler.write_text('#!/bin/sh\nprintf "machine-scheduler:%s\\n" "$1"\n'); scheduler.chmod(0o755)
        (config/'machine.toml').write_text('heavy_scheduler = '+json.dumps(str(scheduler))+'\n')
        env={**self.env}; env.pop('HEAVY_SCHEDULER',None)
        self.assertIn('machine-scheduler:status',run(ROOT/'tools/heavy','status',env=env).stdout)
        self.sync('private')
        self.assertEqual(json.loads(run(sys.executable,ROOT/'sync.py','doctor',self.repo,env=env).stdout)['heavy']['path'],str(scheduler))
        env['HEAVY_SCHEDULER']=''
        self.assertEqual(json.loads(run(ROOT/'tools/heavy','status',env=env).stdout)['mode'],'direct')
        other=self.base/'env-scheduler'; other.write_text('#!/bin/sh\nprintf env-scheduler\n'); other.chmod(0o755)
        env['HEAVY_SCHEDULER']=str(other)
        self.assertEqual(json.loads(run(ROOT/'tools/heavy','status',env=env).stdout)['scheduler_status'],'env-scheduler')
        (config/'machine.toml').write_text('heavy_scheduler = 42\n'); env.pop('HEAVY_SCHEDULER')
        self.assertEqual(run(ROOT/'tools/heavy','status',env=env,ok=False).returncode,2)
        self.assertEqual(json.loads(run(sys.executable,ROOT/'sync.py','doctor',self.repo,env=env,ok=False).stdout)['heavy']['mode'],'invalid')
    def test_project_identity_worktrees_private_overlay_and_machine_default(self):
        config=self.base/'config'; config.mkdir()
        (config/'machine.toml').write_text('[heavy]\nproject_max = 2\n')
        self.sync('private')
        # Use a separate interpreter just as the standalone heavy runner does.
        code='import json,sys;sys.path.insert(0,'+repr(str(ROOT/'tools'))+');from machine import project_context;print(json.dumps(project_context()))'
        def context(repo): return json.loads(run(sys.executable,'-c',code,cwd=repo,env=self.env).stdout)
        base=context(self.repo); self.assertEqual(base['max'],2)
        private_overlay=next((config/'overlays').glob('*.toml'))
        private_overlay.write_text(private_overlay.read_text()+'\n[heavy]\nproject_max = 1\n')
        self.assertEqual(context(self.repo)['max'],1)
        worktree=self.base/'capped-worktree'; run('git','worktree','add','-b','capped',worktree,cwd=self.repo,env=self.env)
        self.assertEqual(context(self.repo),context(worktree))
        other=self.base/'other';run('git','clone',self.origin,other)
        self.assertNotEqual(context(self.repo)['id'],context(other)['id'])
        private_overlay.write_text(private_overlay.read_text().replace('project_max = 1','project_max = 0'))
        self.assertEqual(context(self.repo)['max'],0)
    def test_disposable_overlay_validation(self):
        from tools.machine import disposable
        for value in ('cache', [1], [''], ['../outside'], ['/absolute']):
            with self.subTest(value=value), self.assertRaises(ValueError):
                disposable({'disposable': value})
        self.assertEqual(disposable({'disposable': ['qa-artifacts/**', '.env.local']}),
                         ['qa-artifacts/**', '.env.local'])
        config=self.base/'disposable.toml'
        config.write_text('disposable=["qa-artifacts/**"]\n'+(ROOT/'core/templates/agent-kit.toml').read_text())
        self.assertEqual(generate.overlay(config)['disposable'], ['qa-artifacts/**'])

    def test_overlay_project_cap_validation(self):
        config=self.base/'overlay.toml'; text=(ROOT/'core/templates/agent-kit.toml').read_text()
        for value in ('-1','true','"1"'):
            config.write_text(text+'\n[heavy]\nproject_max = '+value+'\n')
            with self.assertRaises(ValueError): generate.overlay(config)
        config.write_text(text+'\n[heavy]\nproject_max = 1\n')
        self.assertEqual(generate.overlay(config)['heavy']['project_max'],1)
    def test_checkpoint_round_trip_and_safety(self):
        data=json.loads(run(ROOT/'tools/checkpoint','schema').stdout)
        for key in ('safety_prelude','objective','repository','branch','head','authority'): data[key]='full text'
        path=self.base/'handoff.json'
        run(ROOT/'tools/checkpoint','write',path,input=json.dumps(data))
        run(ROOT/'tools/checkpoint','validate',path)
        data['safety_prelude']=''
        bad=run(ROOT/'tools/checkpoint','write',path,input=json.dumps(data),ok=False)
        self.assertEqual(bad.returncode,2); self.assertEqual(json.loads(path.read_text())['safety_prelude'],'full text')

    def test_checkpoint_read_append_and_partial_update(self):
        cli = ROOT/'tools/checkpoint'
        data = json.loads(run(cli, 'schema').stdout)
        for key in ('safety_prelude', 'objective', 'repository', 'branch', 'head', 'authority'):
            data[key] = 'full text'
        path = self.base/'checkpoint.json'
        run(cli, 'write', path, input=json.dumps(data))
        self.assertEqual(json.loads(run(cli, 'read', path).stdout), data)
        run(cli, 'append', path, 'findings', '{"id":"finding-1"}')
        run(cli, 'update', path, input='{"head":"new head","remaining":["Verify"]}')
        expected = {**data, 'head': 'new head', 'remaining': ['Verify'], 'findings': [{'id': 'finding-1'}]}
        self.assertEqual(json.loads(run(cli, 'read', path).stdout), expected)
        for arguments, payload in ((('append', path, 'head', '"invalid"'), None),
                                   (('update', path), '{"safety_prelude":""}'),
                                   (('update', path), '{"unknown":"typo"}')):
            result = run(cli, *arguments, input=payload, ok=False)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(json.loads(path.read_text()), expected)
    def test_heavy_direct_and_configured_scheduler(self):
        env={**self.env}; env.pop('HEAVY_SCHEDULER',None)
        result=run(ROOT/'tools/heavy','unit-test','--',sys.executable,'-c','import sys;print("direct");sys.exit(7)',env=env,ok=False)
        self.assertEqual(result.returncode,7); self.assertIn('direct',result.stdout)
        scheduler=self.base/'scheduler'; scheduler.write_text('#!/usr/bin/env python3\nimport sys,subprocess\nprint(" ".join(sys.argv[1:]),flush=True)\nraise SystemExit(subprocess.call(sys.argv[sys.argv.index("--")+1:]))\n'); scheduler.chmod(0o755)
        env['HEAVY_SCHEDULER']=str(scheduler)
        result=run(ROOT/'tools/heavy','unit-test','--','true',cwd=self.repo,env=env).stdout
        self.assertIn('unit-test',result); self.assertIn('--project ',result); self.assertIn('--project-max 0',result)
    def test_heavy_background_exactly_one_notification(self):
        binpath=self.base/'bin'; binpath.mkdir(); marker=self.base/'notify'
        paseo=binpath/'paseo'; paseo.write_text('#!/bin/sh\nif [ "$1" = inspect ]; then\n  printf \'{"Id":"fake-agent","Status":"idle","Archived":false}\\n\'\nelse\n  printf "%s\\n" "$*" >> "$NOTIFY_FILE"\nfi\n'); paseo.chmod(0o755)
        env={**self.env,'PATH':str(binpath)+':'+os.environ['PATH'],'NOTIFY_FILE':str(marker),'HEAVY_LOG_DIR':str(self.base/'logs'),'HEAVY_STATE_DIR':str(self.base/'heavy-state')}; env.pop('HEAVY_SCHEDULER',None)
        result=run(ROOT/'tools/heavy','unit-test','--background','--notify','fake-agent','--',sys.executable,'-c','print("finished");raise SystemExit(3)',env=env)
        output=json.loads(result.stdout)
        import time
        for _ in range(100):
            if marker.exists(): break
            time.sleep(.05)
        self.assertTrue(marker.exists()); message=marker.read_text()
        self.assertEqual(message.count('send fake-agent'),1); self.assertIn('--no-wait',message)
        self.assertIn('Exit code: 3',message); self.assertIn('Duration:',message); self.assertIn(output['log'],message); self.assertIn('finished',message)

    def test_friction_shared_and_private_local_state_and_overlay_validation(self):
        config=self.base/'friction-overlay.toml'
        text=(ROOT/'core/templates/agent-kit.toml').read_text()
        for value in ('0','true','"3"','-1'):
            config.write_text(text+'\n[friction]\nproposal_occurrences = '+value+'\n')
            with self.assertRaises(ValueError): generate.overlay(config)
        config.write_text(text+'\n[friction]\nproposal_occurrences = 1\n')
        for mode in ('shared','private'):
            repo=self.base/mode; run('git','clone',self.origin,repo)
            self.cli('sync',repo,'--mode',mode,'--version',TAG,'--source',self.source,'--overlay',config)
            before=run('git','status','--porcelain',cwd=repo).stdout
            registry=json.loads(self.cli('status').stdout)
            common=run('git','rev-parse','--path-format=absolute','--git-common-dir',cwd=repo).stdout.strip()
            installed=Path(registry[common]['kit'])
            runner=repo/'.agent-kit/tools/friction' if mode=='shared' else installed/'tools/friction'
            env={**self.env,'XDG_STATE_HOME':str(self.base/(mode+'-state'))}
            out=run(runner,'add','--what','Slow bounded test','--occurrence-id','delivery-1',cwd=repo,env=env)
            self.assertIn('FIX PROPOSAL DUE',out.stdout)
            item=json.loads(run(runner,'show',json.loads(out.stdout.split('\nFIX PROPOSAL')[0])['id'],cwd=repo,env=env).stdout)
            self.assertEqual(item['project'],'Project')
            self.assertEqual(run('git','status','--porcelain',cwd=repo).stdout,before)
            self.cli('doctor',repo)

if __name__=='__main__': unittest.main()
