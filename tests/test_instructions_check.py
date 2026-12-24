import json
import shutil
import subprocess
from test_isolation import IsolatedTestCase

from test_instructions import CONFIG, KIT, InstructionsFixture


class InstructionCheckTests(InstructionsFixture, IsolatedTestCase):
    def check_layout(self, *, ok=True):
        result = self.cli('check', '--root', str(self.repo), '--json', cwd=self.base)
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode == 0, ok, report)
        self.assertEqual(report['ok'], ok, report)
        return report

    def codes(self, report):
        return {entry['code'] for entry in report['diagnostics']}

    def write_root(self, rows='', suffix=''):
        self.put('AGENTS.md', '## Instruction routing\n\n| When | Read |\n| --- | --- |\n'
                 '| Verifying changes | [Verification](docs/rules/verification.md) |\n'
                 + rows + '\n' + suffix)

    def test_scaffold_checks_cleanly_and_read_only(self):
        self.init_layout()
        before = self.git('status', '--short')
        report = self.check_layout()
        self.assertEqual(report, self.check_layout())
        self.assertEqual(report['reachable_rules'], ['docs/rules/verification.md'])
        self.assertEqual(report['diagnostics'], [])
        self.assertEqual(before, self.git('status', '--short'))
        self.assertFalse((self.base / 'config').exists())

    def test_check_accepts_crlf_managed_adapter_without_rewriting_it(self):
        self.init_layout()
        adapter = self.repo / 'CLAUDE.md'
        crlf = adapter.read_bytes().replace(b'\n', b'\r\n')
        adapter.write_bytes(crlf)
        self.assertEqual(self.check_layout()['diagnostics'], [])
        self.assertEqual(adapter.read_bytes(), crlf)

    def test_empty_migrated_layout_does_not_require_a_rules_directory(self):
        self.put(CONFIG, '')
        self.put('AGENTS.md', '## Instruction routing\n\n| When | Read |\n| --- | --- |\n')
        self.put('CLAUDE.md', '@AGENTS.md\n')
        self.assertEqual(self.check_layout()['rules'], [])

    def test_missing_and_invalid_config_produce_structured_errors(self):
        before = self.git('status', '--short')
        self.assertIn('missing_config', self.codes(self.check_layout(ok=False)))
        self.assertEqual(before, self.git('status', '--short'))
        for config in ('rules_path = "../rules"', 'root_budget_bytes = true',
                       'warning_percent = 101', 'archive_path = "docs/rules/archive"'):
            with self.subTest(config=config):
                self.put(CONFIG, config)
                self.assertIn('invalid_config', self.codes(self.check_layout(ok=False)))

    def test_optional_decision_register_schema_and_duplicate_ids(self):
        self.init_layout()
        self.put(CONFIG, 'decisions_path = "docs/decisions/custom.json"\n')
        self.check_layout()
        accepted = {'id': 'keep-rule', 'rationale': 'The rule still applies.', 'measurement': 0}
        register = self.put('docs/decisions/custom.json', json.dumps([accepted]))
        self.check_layout()
        register.write_text(json.dumps([accepted, accepted]))
        self.assertIn('duplicate_decision_id', self.codes(self.check_layout(ok=False)))
        for invalid in ({}, [{**accepted, 'id': 'Not A Slug'}],
                        [{**accepted, 'rationale': ' '}], [{**accepted, 'measurement': {}}],
                        [{**accepted, 'measurement': float('nan')}]):
            with self.subTest(register=invalid):
                register.write_text(json.dumps(invalid))
                self.assertIn('invalid_decision_register', self.codes(self.check_layout(ok=False)))

    def test_root_budget_measures_bytes_at_warning_and_limit(self):
        self.init_layout()
        self.write_root(suffix='Résumé\n')
        root = self.repo / 'AGENTS.md'
        size = len(root.read_bytes())
        self.put(CONFIG, f'root_budget_bytes = {size}')
        report = self.check_layout()
        self.assertEqual(report['root_sizes']['AGENTS.md'], size)
        self.assertEqual(self.codes(report), {'root_budget_warning'})
        self.put(CONFIG, f'root_budget_bytes = {size - 1}')
        self.assertIn('root_budget_exceeded', self.codes(self.check_layout(ok=False)))

    def test_nested_rule_and_index_budgets_with_path_specific_ceiling(self):
        self.init_layout()
        nested = self.put('src/AGENTS.md', 'é' * 13 + '\n')
        self.put('src/CLAUDE.md', '@AGENTS.md\n')
        sheet = self.repo / 'docs/rules/verification.md'
        self.write_root('| Rule index | [Index](docs/rules/README.md) |\n')
        index = self.put('docs/rules/README.md', '# Rule index\n')
        self.put(CONFIG, 'nested_budget_bytes = 12\nrule_budget_bytes = 64\nindex_budget_bytes = 8\n')
        report = self.check_layout(ok=False)
        self.assertEqual({issue['path'] for issue in report['diagnostics']
                          if issue['code'].endswith('_budget_exceeded')},
                         {'src/AGENTS.md', 'docs/rules/verification.md', 'docs/rules/README.md'})
        with (self.repo / CONFIG).open('a') as stream:
            stream.write('[legacy_ceiling_bytes]\n' + ''.join(
                f'"{path.relative_to(self.repo)}" = {len(path.read_bytes())}\n'
                for path in (nested, sheet, index)))
        report = self.check_layout()
        self.assertEqual(self.codes(report), {'legacy_budget_warning'})
        with nested.open('a') as stream:
            stream.write('Grew.\n')
        report = self.check_layout(ok=False)
        self.assertIn('nested_budget_exceeded', self.codes(report))
        self.assertEqual(report['sizes']['src/AGENTS.md'], len(nested.read_bytes()))

    def test_generated_private_override_is_excluded_from_project_checks(self):
        self.init_layout()
        baseline = self.check_layout()
        self.git('add', '.')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-qm', 'Project')
        release = self.base / 'release'
        shutil.copytree(KIT / 'core', release / 'core')
        for args in (('init', '-q'), ('add', '.'),
                     ('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-qm', 'Release'),
                     ('tag', 'v0.0.1')):
            subprocess.run(['git', *args], cwd=release, env=self.env, check=True, capture_output=True)
        overlay = self.base / 'overlay.toml'
        overlay.write_text((release / 'core/templates/agent-kit.toml').read_text() + '\n[agents_md]\nmode = "inline"\n')
        synced = subprocess.run([KIT / 'agent-kit', 'sync', self.repo, '--mode', 'private',
                                 '--source', release, '--version', 'v0.0.1', '--overlay', overlay],
                                cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.git('check-ignore', 'AGENTS.override.md')
        override = self.repo / 'AGENTS.override.md'
        self.assertGreater(len(override.read_bytes()), 8192)
        self.assertEqual(self.check_layout(), baseline)
        self.write_root(suffix='New project constraints while the private copy is unchanged.\n')
        self.check_layout()
        self.git('add', '-f', 'AGENTS.override.md')
        self.assertIn('root_budget_exceeded', self.codes(self.check_layout(ok=False)))
        self.git('rm', '--cached', '-f', 'AGENTS.override.md')
        exclude = self.repo / '.git/info/exclude'
        original_excludes = exclude.read_text()
        exclude.write_text('')
        self.assertIn('root_budget_exceeded', self.codes(self.check_layout(ok=False)))
        exclude.write_text(original_excludes)
        with override.open('a') as stream:
            stream.write('\nProject-owned addition.\n')
        report = self.check_layout(ok=False)
        self.assertEqual(report['root_instruction'], 'AGENTS.override.md')
        self.assertIn('root_budget_exceeded', self.codes(report))

    def test_project_override_with_kit_markers_requires_provenance(self):
        self.init_layout()
        self.put('.git/info/exclude', 'AGENTS.override.md\nCLAUDE.local.md\n')
        block = '<!-- agent-kit:begin -->\n' + 'K' * 10000 + '\n[Broken](missing.md)\n<!-- agent-kit:end -->\n'
        override = self.put('AGENTS.override.md', '# Project-owned override\n\n' + block)
        for tracked in (False, True):
            with self.subTest(tracked=tracked):
                if tracked:
                    self.git('add', '-f', 'AGENTS.override.md')
                report = self.check_layout(ok=False)
                self.assertEqual(report['root_sizes']['AGENTS.override.md'], len(override.read_bytes()))
                self.assertTrue({'invalid_reference', 'root_budget_exceeded', 'unreachable_rule'} <= self.codes(report))

    def test_shared_managed_block_is_excluded_from_project_budget_and_routing(self):
        self.init_layout()
        root = self.repo / 'AGENTS.md'
        project_size = len(root.read_bytes())
        self.put(CONFIG, f'root_budget_bytes = {project_size}\n')
        with root.open('a') as stream:
            stream.write('\n<!-- agent-kit:begin -->\n' + 'K' * 49000
                         + '\n[Kit guide](missing-kit-guide.md)\n<!-- agent-kit:end -->\n')
        report = self.check_layout()
        self.assertEqual(report['root_sizes']['AGENTS.md'], project_size)
        self.assertEqual(report['reachable_rules'], ['docs/rules/verification.md'])
        self.assertEqual(self.codes(report), {'root_budget_warning'})

    def test_unmanaged_and_ignored_nested_overrides_are_checked(self):
        self.init_layout()
        root = (self.repo / 'AGENTS.md').read_text()
        self.put('AGENTS.override.md', root + '\nCodex-only root text.\n')
        self.put('.gitignore', 'AGENTS.override.md\n')
        self.put('src/AGENTS.md', '# Nested instructions\n')
        self.put('src/CLAUDE.md', '@AGENTS.md\n')
        nested = self.put('src/AGENTS.override.md', '# Other text\n' + 'K' * 4096)
        report = self.check_layout(ok=False)
        diagnostics = {(item['path'], item['code']) for item in report['diagnostics']}
        self.assertIn(('AGENTS.override.md', 'stale_override'), diagnostics)
        self.assertIn(('src/AGENTS.override.md', 'stale_override'), diagnostics)
        self.assertIn(('src/AGENTS.override.md', 'nested_budget_exceeded'), diagnostics)
        self.assertEqual(report['sizes']['src/AGENTS.override.md'], len(nested.read_bytes()))
        self.put('other/AGENTS.override.md', '# Unpaired override\n')
        self.git('add', '-f', 'other/AGENTS.override.md')
        report = self.check_layout(ok=False)
        self.assertTrue(any(item['path'] == 'other/AGENTS.override.md'
                            and item['code'] == 'uncovered_provider_file' for item in report['diagnostics']))

    def test_bare_see_checks_anchors_without_treating_prose_punctuation_as_path(self):
        self.init_layout()
        self.write_root(suffix='See docs/rules/verification.md#verification.\n')
        self.check_layout()
        self.write_root(suffix='See docs/rules/verification.md#missing, then verify.\n')
        self.assertIn('missing_anchor', self.codes(self.check_layout(ok=False)))

    def test_transitive_routes_reference_links_and_fragments(self):
        self.init_layout()
        self.write_root('| Database | [Index][db] |\n| Reviewer | [Index][db] |\n',
                        '[db]: docs/rules/database/index.md\n')
        self.put('docs/rules/database/index.md', '# Database\n\nSee [Safety](safety.md#safe-changes).\n')
        target = self.put('docs/rules/database/safety.md', '# Safe changes\n\nSee `index.md#database`.\n')
        self.put('docs/rules/database/local file.md', '# Local file\n')
        with target.open('a') as stream:
            stream.write('See [a local file][] and [external](urn:example:reference).\n'
                         'See [defined missing][missing-ref].\n'
                         '[a local file]: <local file.md>\n')
        self.assertIn('undefined_reference', self.codes(self.check_layout(ok=False)))
        with target.open('a') as stream:
            stream.write('[missing-ref]: #safe-changes\n')
        report = self.check_layout()
        self.assertIn('docs/rules/database/local file.md', report['reachable_rules'])
        target.write_text('# Renamed anchor\n\nSee `missing.md`.\n')
        codes = self.codes(self.check_layout(ok=False))
        self.assertTrue({'missing_anchor', 'invalid_reference', 'unreachable_rule'} <= codes, codes)

    def test_bad_routes_duplicates_unreachable_rules_and_symlinks(self):
        self.init_layout()
        other = self.put('docs/decisions/archive/retired.md', '# Retired\n')
        (self.repo / 'docs/rules/linked.md').symlink_to(other)
        self.put('docs/rules/unrouted.md', '# Unrouted\n')
        self.write_root('| Verifying changes | [Same](docs/rules/verification.md) |\n'
                        '| Retired | [Old](docs/decisions/archive/retired.md) |\n'
                        '| Missing | [Missing](docs/rules/missing.md) |\n'
                        '| Escape | [Escape](../outside.md) |\n'
                        '| Symlink | [Link](docs/rules/linked.md) |\n')
        report = self.check_layout(ok=False)
        self.assertTrue({'duplicate_route', 'invalid_route', 'unreachable_rule'} <= self.codes(report))
        self.assertNotIn('docs/decisions/archive/retired.md', report['rules'])

    def test_nested_inventory_is_git_aware_and_keeps_scope_nearest(self):
        self.init_layout()
        self.put('.gitignore', 'ignored/\n')
        self.put('ignored/CLAUDE.md', 'Ignored docs.\n')
        self.put('vendor/tool/CLAUDE.md', 'Vendored docs.\n')
        self.git('add', 'vendor/tool/CLAUDE.md')
        self.put('src/AGENTS.md', '# Backend instructions\n\nSee [parent](../AGENTS.md).\n')
        self.put('src/CLAUDE.md', '@AGENTS.md\n')
        self.check_layout()
        self.put('src/service/CLAUDE.md', '@AGENTS.md\n')
        self.put('test/AGENTS.md', '# Test instructions\n')
        self.put('src/CLAUDE.md', '@AGENTS.md\n\nProvider-specific rule.\n')
        report = self.check_layout(ok=False)
        diagnostics = {(item['path'], item['code']) for item in report['diagnostics']}
        self.assertIn(('src/service/CLAUDE.md', 'uncovered_provider_file'), diagnostics)
        self.assertIn(('test/AGENTS.md', 'uncovered_provider_file'), diagnostics)
        self.assertIn(('src/CLAUDE.md', 'invalid_adapter'), diagnostics)
        self.assertFalse(any('vendor/' in path or 'ignored/' in path for path, _ in diagnostics))

    def test_ignored_untracked_counterpart_does_not_cover_a_provider(self):
        self.init_layout()
        self.put('.gitignore', 'src/CLAUDE.md\ntest/AGENTS.md\n')
        self.put('src/AGENTS.md', '# Source\n')
        self.put('src/CLAUDE.md', '@AGENTS.md\n')
        self.put('test/AGENTS.md', '# Tests\n')
        self.put('test/CLAUDE.md', '@AGENTS.md\n')
        self.git('add', 'src/AGENTS.md', 'test/CLAUDE.md')
        self.env['GIT_LITERAL_PATHSPECS'] = '1'
        report = self.check_layout(ok=False)
        self.assertEqual({item['path'] for item in report['diagnostics']
                          if item['code'] == 'uncovered_provider_file'},
                         {'src/AGENTS.md', 'test/CLAUDE.md'})

    def test_comments_balanced_parentheses_and_ordinary_directory_links(self):
        self.init_layout()
        self.write_root(suffix='<!-- [Hidden](missing.md)\nSee another.md\n-->\n'
                               '[Rules directory](docs/rules/) and [Project](.).\n')
        self.check_layout()
        self.write_root(suffix='[Missing](missing(1).md).\n')
        self.assertIn('invalid_reference', self.codes(self.check_layout(ok=False)))
        self.write_root('| Directory | [Rules directory](docs/rules/) |\n')
        self.assertIn('invalid_route', self.codes(self.check_layout(ok=False)))

    def test_symlink_config_and_rule_target_are_never_read(self):
        self.init_layout()
        config = self.repo / CONFIG
        config.unlink()
        config.symlink_to(self.base / 'outside.toml')
        self.assertIn('invalid_config', self.codes(self.check_layout(ok=False)))
        config.unlink()
        config.write_text('')
        outside = self.base / 'outside'
        outside.mkdir()
        (outside / 'external.md').write_text('# External\n')
        (self.repo / 'docs/rules/linked').symlink_to(outside, target_is_directory=True)
        self.write_root('| Linked | [Link](docs/rules/linked/external.md) |\n')
        report = self.check_layout(ok=False)
        self.assertIn('invalid_route', self.codes(report))
        self.assertNotIn('docs/rules/linked/external.md', report['rules'])
