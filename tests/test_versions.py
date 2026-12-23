import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.machine import private_overlay_path
from tools.versions import compatibility_warnings, paseo_compatibility, project_versions, relation


class VersionsTests(IsolatedTestCase):
    def test_relation(self):
        for version, expected in (
            ('0.19.9', 'older'),
            ('v0.20.0', 'equal'),
            ('0.20.0+build', 'equal'),
            ('0.20.0-rc.2', 'older'),
            ('0.20.0-rc.10', 'older'),
            ('0.20.1', 'newer'),
            ('0.020.0', 'unknown'),
            ('some version', 'unknown'),
            (None, 'unknown'),
        ):
            with self.subTest(version=version):
                self.assertEqual(relation(version, '0.20.0'), expected)
        self.assertEqual(relation('0.20.0-rc.10', '0.20.0-rc.2'), 'newer')

    def test_compatibility_reads_manifest_and_warns_only_for_old_versions(self):
        with tempfile.TemporaryDirectory() as scratch:
            kit = Path(scratch)
            manifest = kit/'plugins/work-board/paseo-plugin.json'
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({'requirements': {'paseo': '>=0.21.1', 'app': '>=0.22.0'}}))
            with (patch('tools.versions.cli_version', return_value='0.21.0'),
                  patch('tools.versions.desktop_version', return_value='0.22.0')):
                cli, desktop = checks = paseo_compatibility(kit)
        self.assertEqual(cli['status'], 'older')
        self.assertEqual(desktop['status'], 'equal')
        [hint] = compatibility_warnings(checks)
        self.assertIn('Update the Paseo CLI to 0.21.1 or later.', hint)

    def test_overview_reads_private_pins_and_shared_commits(self):
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            shared, private = home/'alpha', home/'beta'
            config = home/'config'
            config.mkdir()
            for repo in (private, shared):
                subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            (shared/'agent-kit.toml').write_text('project = "Alpha"\n')
            manifest = shared/'.agent-kit/MANIFEST.json'
            manifest.parent.mkdir()
            manifest.write_text('{"version":"v0.0.1"}')
            self.git(shared, 'add', '.')
            self.git(shared, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                     'commit', '--quiet', '-m', 'Vendor release')
            manifest.write_text('{"version":"v9.0.0"}')
            with patch.dict(os.environ, {'AGENT_KIT_CONFIG_HOME': str(config)}):
                overlay = private_overlay_path(private.resolve()/'.git')
            overlay.parent.mkdir()
            overlay.write_text('project = "Beta"\n')
            machine = (ROOT/'VERSION').read_text().strip()
            registry = config/'repos.toml'
            registry.write_text(
                f'[repos.{json.dumps(str(shared.resolve()/".git"))}]\n'
                f'repo = {json.dumps(str(shared.resolve()))}\nmode = "shared"\nversion = "v9.0.0"\n'
                f'[repos.{json.dumps(str(private.resolve()/".git"))}]\n'
                f'repo = {json.dumps(str(private.resolve()))}\nmode = "private"\nversion = "v{machine}"\n'
            )
            previous_registry = registry.read_bytes()
            result = subprocess.run(
                [str(ROOT/'agent-kit'), 'versions', '--json'],
                cwd=shared, env={**os.environ, 'AGENT_KIT_CONFIG_HOME': str(config)},
                capture_output=True, text=True, check=True,
            )
            report = json.loads(result.stdout)
            self.assertEqual(report['machine_version'], machine)
            alpha, beta = report['projects']
            self.assertEqual((alpha['project'], alpha['mode'], alpha['version'], alpha['comparison']),
                             ('Alpha', 'shared', 'v0.0.1', 'older'))
            self.assertEqual((beta['project'], beta['mode'], beta['version'], beta['comparison']),
                             ('Beta', 'private', f'v{machine}', 'equal'))
            self.assertEqual(registry.read_bytes(), previous_registry)
            self.assertEqual(manifest.read_text(), '{"version":"v9.0.0"}')

    def test_stale_shared_entry_and_path_label_do_not_expose_overlay_details(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            repo = root/'alpha'
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            overlay = repo/'agent-kit.toml'
            overlay.write_text('project = "Unrelated project"\n')
            stale = project_versions(ROOT, {str(root/'missing/.git'): {'mode': 'shared', 'repo': str(repo)}})
            self.assertEqual(stale['projects'][0]['project'], 'alpha')
            overlay.write_text('project = "/private/example/project"\n')
            current = project_versions(ROOT, {str(repo.resolve()/'.git'): {'mode': 'shared', 'repo': str(repo)}})
            self.assertEqual(current['projects'][0]['project'], 'alpha')

    def test_shared_partial_clone_does_not_fetch_missing_manifest(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            source, repo = root/'source', root/'alpha'
            subprocess.run(['git', 'init', '-q', str(source)], check=True)
            self.git(source, 'config', 'uploadpack.allowFilter', 'true')
            self.git(source, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
            manifest = source/'.agent-kit/MANIFEST.json'
            manifest.parent.mkdir()
            manifest.write_text('{"version":"v0.0.1"}')
            self.git(source, 'add', '.')
            self.git(source, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                     'commit', '--quiet', '-m', 'Vendor release')
            subprocess.run(['git', 'clone', '-q', '--filter=blob:none', '--no-checkout', source.as_uri(), str(repo)],
                           check=True)
            pack_dir = repo/'.git/objects/pack'
            packs = sorted(pack_dir.iterdir())
            report = project_versions(ROOT, {str(repo.resolve()/'.git'): {'mode': 'shared', 'repo': str(repo)}})
            self.assertIsNone(report['projects'][0]['version'])
            self.assertEqual(report['projects'][0]['comparison'], 'unknown')
            self.assertEqual(sorted(pack_dir.iterdir()), packs)

    @staticmethod
    def git(repo, *args):
        subprocess.run(['git', '-C', str(repo), *args], check=True)
