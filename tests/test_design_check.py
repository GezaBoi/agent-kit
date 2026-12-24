from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase
from unittest.mock import patch

from tools import design_check

ROOT = Path(__file__).resolve().parents[1]


class DesignCheckTests(IsolatedTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base/'repo'
        self.repo.mkdir()
        self.git('init', '-qb', 'main')
        self.git('config', 'user.name', 'Test Author')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.repo/'gone.css').write_text('body {}')
        self.git('add', 'gone.css')
        self.git('commit', '-qm', 'Initialize')
        self.git('checkout', '-qb', 'review')
        self.called = self.base/'argv.json'
        self.wrapper = self.base/'agent-kit'
        self.payload = self.base/'payload.json'
        self.status = self.base/'status'
        self.wrapper.write_text(
            f'#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n'
            f'Path({str(self.called)!r}).write_text(json.dumps(sys.argv[1:]))\n'
            f'sys.stdout.write(Path({str(self.payload)!r}).read_text())\n'
            f'raise SystemExit(int(Path({str(self.status)!r}).read_text()))\n')
        self.wrapper.chmod(0o700)

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, text=True, stderr=subprocess.PIPE)

    def changed(self, path='Screen.tsx'):
        file = self.repo/path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('Source for review\n')
        self.git('add', '--', path)

    def check(self, findings, upstream, **options):
        self.payload.write_text(json.dumps(findings) if findings is not None else '')
        self.status.write_text(str(upstream))
        out, diagnostics = io.StringIO(), io.StringIO()
        with patch.object(design_check, 'LAUNCHER', self.wrapper), redirect_stdout(out), redirect_stderr(diagnostics):
            status = design_check.check(self.repo, 'main', **options)
        return status, json.loads(out.getvalue()) if out.getvalue() else None, diagnostics.getvalue()

    def test_scopes_to_merge_base_and_passes_review_paths_explicitly(self):
        self.changed('Old Name.tsx')
        self.changed('-- surface.css')
        self.changed('build/bundle.js')
        self.changed('Screen.swift')
        self.git('rm', 'gone.css')
        self.git('commit', '-qm', 'UI changes')
        self.git('checkout', '-q', 'main')
        self.changed('Other.tsx')
        self.git('commit', '-qm', 'Unrelated main change')
        self.git('checkout', '-q', 'review')
        self.git('mv', 'Old Name.tsx', 'New Name.tsx')
        self.changed('theme.ts')
        (self.repo/'-- surface.css').write_text('Unstaged editing\n')
        (self.repo/'Untracked.tsx').write_text('New component\n')
        (self.repo/'.gitignore').write_text('Ignored.tsx\n')
        (self.repo/'Ignored.tsx').write_text('Ignored component\n')
        (self.repo/'build'/'scratch.ts').write_text('Generated source\n')
        status, report, _ = self.check([{'severity': 'warning', 'antipattern': 'spacing'}], 2)
        self.assertEqual(status, 0)
        self.assertEqual(report['paths'], ['-- surface.css', 'New Name.tsx', 'Untracked.tsx', 'theme.ts'])
        self.assertEqual(json.loads(self.called.read_text()),
                         ['impeccable', 'detect', '--no-config', '--json',
                          *(str(self.repo/path) for path in report['paths'])])
        self.assertEqual(report['counts'], {'error': 0, 'warning': 1, 'advisory': 0})

    def test_error_blocks_and_advisory_alone_does_not(self):
        self.changed()
        status, report, _ = self.check([{'severity': 'error', 'snippet': 'unneeded'}], 2)
        self.assertEqual(status, 2)
        self.assertEqual(report['findings'], [{'severity': 'error'}])
        self.assertNotIn('native_status', report)
        self.assertEqual(self.check([{'severity': 'advisory'}], 0)[0], 0)

    def test_partial_scan_keeps_upstream_failure_even_with_findings(self):
        self.changed()
        status, report, diagnostic = self.check([{'severity': 'warning'}], 1)
        self.assertEqual(status, 1)
        self.assertIsNone(report)
        self.assertIn('scan failed', diagnostic)

    def test_missing_installation_and_bad_protocol_fail_closed(self):
        self.changed()
        for data, upstream, expected in ((None, 2, 2), ({'findings': []}, 0, 1),
                                         ([{'severity': 'new'}], 0, 1), ([], 2, 2)):
            with self.subTest(data=data, upstream=upstream):
                status, report, diagnostic = self.check(data, upstream)
                self.assertEqual(status, expected)
                self.assertIsNone(report)
                self.assertIn('no valid complete scan report', diagnostic)

    def test_sarif_uses_one_detector_scan_and_keeps_native_report(self):
        self.changed()
        sarif = {'version': '2.1.0', 'runs': [{'results': [{'level': 'warning'}, {'level': 'note'}],
                                              'invocations': [{'executionSuccessful': True}]}]}
        status, report, _ = self.check(sarif, 2, sarif=True)
        self.assertEqual(status, 0)
        self.assertEqual(report, sarif)
        self.assertIn('--sarif', json.loads(self.called.read_text()))
        sarif['runs'][0]['results'].append({'level': 'error'})
        self.assertEqual(self.check(sarif, 2, sarif=True)[0], 2)
        sarif['runs'][0]['invocations'][0]['executionSuccessful'] = False
        self.assertEqual(self.check(sarif, 1, sarif=True)[0], 1)

    def test_native_scope_through_cli_reports_manual_audit_without_installation(self):
        self.changed('Screen.swift')
        self.changed('Screen.android.tsx')
        response = subprocess.run([ROOT/'agent-kit', 'design', 'check', '--base', 'main'],
                                  cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(response.returncode, 0, response.stderr)
        report = json.loads(response.stdout)
        self.assertEqual(report['paths'], [])
        self.assertEqual(report['native_paths'], ['Screen.android.tsx', 'Screen.swift'])
        self.assertEqual(report['native_status'], 'not applicable (native: manual audit required)')
        self.assertIn(report['native_status'], response.stderr)
        self.assertFalse(self.called.exists())

    def test_mixed_diff_scans_web_and_reports_native_paths(self):
        for path in ('apps/mobile/Screen.tsx', 'apps/mobile/Screen.web.tsx',
                     'apps/mobile/help-site/App.tsx', 'apps/mobile-kit/App.tsx', 'site/index.html'):
            self.changed(path)
        status, report, diagnostic = self.check([{'severity': 'error'}], 2, surface_platforms={
            'apps/mobile': 'adaptive', 'apps/mobile/help-site': 'web',
        })
        self.assertEqual(status, 2)
        self.assertEqual(report['paths'], ['apps/mobile-kit/App.tsx', 'apps/mobile/Screen.web.tsx',
                                           'apps/mobile/help-site/App.tsx', 'site/index.html'])
        self.assertEqual(report['native_paths'], ['apps/mobile/Screen.tsx'])
        self.assertIn(report['native_status'], diagnostic)
        self.assertEqual(json.loads(self.called.read_text())[4:], [str(self.repo/path) for path in report['paths']])

    def test_native_defaults_scan_unambiguous_web_source(self):
        web_paths = ['embedded/app.svelte', 'embedded/app.vue', 'embedded/index.html',
                     'embedded/style.css', 'shared/Screen.web.tsx']
        for path in [*web_paths, 'shared/Screen.tsx']:
            self.changed(path)
        for platform in ('ios', 'android', 'adaptive'):
            with self.subTest(platform=platform):
                status, report, _ = self.check([{'severity': 'error'}], 2, platform=platform)
                self.assertEqual(status, 2)
                self.assertEqual(report['paths'], web_paths)
                self.assertEqual(report['native_paths'], ['shared/Screen.tsx'])

    def test_native_asset_only_diff_requires_manual_audit_under_web_default(self):
        assets = ['apps/android/res/drawable-hdpi/icon.webp', 'apps/android/res/values-night/themes.xml',
                  'apps/android/res/values/colors.xml', 'apps/ios/Assets.xcassets/Tint.colorset/Contents.json']
        for path in assets:
            self.changed(path)
        status, report, diagnostic = self.check([], 0)
        self.assertEqual(status, 0)
        self.assertEqual(report['paths'], [])
        self.assertEqual(report['native_paths'], assets)
        self.assertIn('not applicable (native: manual audit required)', diagnostic)
        self.assertFalse(self.called.exists())

    def test_native_deletion_retains_manual_audit_status_in_sarif_mode(self):
        self.changed('Screen.dart')
        self.git('commit', '-qm', 'Native screen')
        self.git('branch', '-f', 'main')
        self.git('rm', 'Screen.dart')
        status, report, diagnostic = self.check([], 0, sarif=True)
        self.assertEqual(status, 0)
        self.assertEqual(report, {'version': '2.1.0', 'runs': []})
        self.assertIn('not applicable (native: manual audit required)', diagnostic)
        self.assertFalse(self.called.exists())

    def test_symlink_source_fails_before_running_detector(self):
        outside = self.base/'outside.css'
        outside.write_text('Do not scan')
        (self.repo/'source.css').symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'regular review source file'):
            self.check([], 0)
        self.assertFalse(self.called.exists())
