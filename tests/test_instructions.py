import os
from pathlib import Path
import subprocess
import tomllib
from test_isolation import IsolatedTestCase
from durable_fixtures import durable_fixture


KIT = Path(__file__).resolve().parents[1]
CONFIG = '.agent-kit-instructions.toml'


class InstructionsFixture:
    def setUp(self):
        temporary = durable_fixture('agent-kit-instructions-test-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repo = self.base / 'worktree'
        self.repo.mkdir()
        self.env = {
            **os.environ,
            'AGENT_KIT_CONFIG_HOME': str(self.base / 'config'),
            'AGENT_KIT_DATA_HOME': str(self.base / 'data'),
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
        }
        self.git('init', '-q')

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.repo, env=self.env,
                              check=True, capture_output=True, text=True).stdout

    def cli(self, *args, cwd=None):
        return subprocess.run([KIT / 'agent-kit', 'instructions', *args],
                              cwd=cwd or self.repo, env=self.env, capture_output=True, text=True)

    def put(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        return path

    def init_layout(self, *args, cwd=None):
        result = self.cli('init', *args, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result


class InstructionsTests(InstructionsFixture, IsolatedTestCase):
    def test_init_creates_reusable_root_and_adapter_at_git_root(self):
        cwd = self.repo / 'src'
        cwd.mkdir()
        self.init_layout('--root', str(cwd), cwd=self.base)
        config = tomllib.loads((self.repo / CONFIG).read_text())
        self.assertEqual(config['rules_path'], 'docs/rules')
        self.assertEqual(config['root_budget_bytes'], 8192)
        self.assertEqual(config['warning_percent'], 95)
        self.assertTrue((self.repo / 'docs/rules/verification.md').is_file())
        root = self.repo / 'AGENTS.md'
        self.assertIn('## Instruction routing', root.read_text())
        self.assertIn('[Verification](docs/rules/verification.md)', root.read_text())
        adapter = (self.repo / 'CLAUDE.md').read_text()
        self.assertIn('<!-- agent-kit:begin -->\n@AGENTS.md\n<!-- agent-kit:end -->', adapter)
        original = root.read_text() + '\nProject-owned addition.\n'
        root.write_text(original)
        self.init_layout()
        self.assertEqual(root.read_text(), original)
        self.assertEqual((self.repo / 'CLAUDE.md').read_text(), adapter)
        self.assertFalse((cwd / CONFIG).exists())
        self.assertFalse((self.base / 'config').exists())

    def test_init_scaffolds_custom_rules_path_safely(self):
        for unsafe in ('../outside', '.git/rules', 'docs/decisions', '.agent-kit/rules', '.codex/skills/agent-kit-lead'):
            with self.subTest(path=unsafe):
                result = self.cli('init', '--rules-path', unsafe)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.repo / CONFIG).exists())
        self.init_layout('--rules-path', 'handbook/working rules')
        config = tomllib.loads((self.repo / CONFIG).read_text())
        self.assertEqual(config['rules_path'], 'handbook/working rules')
        self.assertTrue((self.repo / 'handbook/working rules/verification.md').is_file())
        self.assertIn('](handbook/working%20rules/verification.md)', (self.repo / 'AGENTS.md').read_text())
        self.assertFalse((self.repo / 'docs/rules').exists())

    def test_explicit_root_ignores_inherited_git_repository_selection(self):
        other = self.base / 'other'
        subprocess.run(['git', 'init', '-q', other], check=True, env=self.env)
        self.env.update(GIT_DIR=str(other / '.git'), GIT_COMMON_DIR=str(other / '.git'),
                        GIT_WORK_TREE=str(other), GIT_INDEX_FILE=str(other / '.git/index'))
        self.init_layout('--root', str(self.repo), cwd=self.base)
        self.assertTrue((self.repo / CONFIG).is_file())
        self.assertFalse((other / CONFIG).exists())

    def test_init_preserves_legacy_files_and_points_to_migration(self):
        for name in ('AGENTS.md', 'CLAUDE.md', 'AGENTS.override.md', 'CLAUDE.local.md'):
            with self.subTest(name=name):
                path = self.put(name, 'Project-owned text.\n')
                result = self.cli('init')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('migration', result.stderr)
                self.assertEqual(path.read_text(), 'Project-owned text.\n')
                self.assertFalse((self.repo / CONFIG).exists())
                path.unlink()

    def test_init_preserves_rules_and_does_not_follow_symlinks(self):
        outside = self.base / 'outside'
        outside.mkdir()
        (self.repo / 'docs').symlink_to(outside, target_is_directory=True)
        result = self.cli('init')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink', result.stderr)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.repo / 'AGENTS.md').exists())
        (self.repo / 'docs').unlink()
        rule = self.put('docs/rules/existing.md', '# Existing rule\n')
        result = self.cli('init')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('migration', result.stderr)
        self.assertEqual(rule.read_text(), '# Existing rule\n')
        self.assertFalse((self.repo / CONFIG).exists())

    def test_init_refuses_bare_git_repository(self):
        bare = self.base / 'bare.git'
        self.git('init', '--bare', '-q', str(bare))
        result = self.cli('init', cwd=bare)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Git worktree', result.stderr)
        self.assertFalse((bare / CONFIG).exists())
