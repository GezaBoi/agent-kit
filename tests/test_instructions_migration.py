"""Migration proposals operate only on temporary fixture repositories."""

import argparse
import codecs
from dataclasses import asdict
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib
import unittest

from test_isolation import IsolatedTestCase
from unittest.mock import patch

from tools import instructions_check, instructions_migration as migration


class MigrationTest(IsolatedTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / 'repository'
        self.root.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode('utf-8'))

    def track(self, *paths):
        subprocess.run(['git', 'add', '--', *paths], cwd=self.root, check=True)

    def plan(self, **kwargs):
        return migration.migration_plan(self.root, **kwargs)

    def edits(self, plan):
        return {edit.path: (edit.before, edit.after) for edit in plan.edits}

    def apply_preview(self, plan):
        for edit in plan.edits:
            if edit.after is None:
                (self.root / edit.path).unlink()
            else:
                self.write(edit.path, edit.after)
        return instructions_check.check(self.root)

    def parse(self, *args):
        parser = argparse.ArgumentParser()
        migration.register(parser.add_subparsers(required=True))
        return parser.parse_args(['plan', '--root', str(self.root), *args])

    def test_default_routes_exact_h2_sections_without_changing_originals(self):
        source = (
            '# Overview\n\nStanding guidance.\n\n'
            '## LEAD\n\n<!-- keep this comment -->\nOwn the delivery.\n\n'
            '### Reviews\n\nKeep review records.\n\n'
            '## Lead and Worker\n\nShared duties.\n\n'
            '<!-- agent-kit:begin -->\n## Worker\n\nManaged text.\n<!-- agent-kit:end -->\n'
        )
        self.write('AGENTS.md', source)
        self.write('packages/AGENTS.md', '## Lead\n\nLocal instructions.\n')
        self.write('packages/CLAUDE.md', '@AGENTS.md\n')
        plan = self.plan()
        edits = self.edits(plan)
        self.assertEqual(set(edits), {
            'AGENTS.md', 'CLAUDE.md', '.agent-kit-instructions.toml', 'docs/rules/lead.md',
        })
        self.assertEqual(edits['docs/rules/lead.md'], (None, source[source.index('## LEAD'):source.index('## Lead and')]))
        original, revised = edits['AGENTS.md']
        self.assertEqual(original, source)
        self.assertIn('## Instruction routing', revised)
        self.assertIn('[LEAD](docs/rules/lead.md)', revised)
        self.assertIn('## Lead and Worker\n\nShared duties.', revised)
        self.assertRegex('\n'.join(plan.notes), 'Lead and Worker.*single role or area')
        self.assertIn(source[source.index('<!-- agent-kit:begin -->'):], revised)
        self.assertEqual(plan.nested, ['packages/AGENTS.md', 'packages/CLAUDE.md'])
        self.assertEqual((self.root / 'AGENTS.md').read_bytes(), source.encode())
        self.assertFalse((self.root / 'CLAUDE.md').exists())
        self.assertFalse((self.root / 'docs').exists())

    def test_linked_duplicate_and_fenced_headings_stay_in_place(self):
        source = (
            '# Project\n\n[See UI](#ui).\n\n'
            '## UI\n\nLocal styles.\n\n'
            '## DB\n\nSee [schema][schema].\n\n'
            '## Tickets\n\nOwn ticket changes.\n\n'
            '## tickets\n\nAdditional ticket instructions.\n\n'
            '```markdown\n## Permissions\nInside a code fence.\n```\n'
            '<!--\n## Domain\nInside a comment.\n-->\n'
        )
        self.write('AGENTS.md', source)
        plan = self.plan()
        self.assertEqual(plan.moved, {})
        self.assertIn(source, self.edits(plan)['AGENTS.md'][1])
        self.assertEqual(plan.retained, ['UI', 'DB', 'Tickets', 'tickets'])
        self.assertRegex('\n'.join(plan.notes), 'UI.*link')
        self.assertRegex('\n'.join(plan.notes), 'DB.*link')
        self.assertRegex('\n'.join(plan.notes), '[Tt]ickets.*ambiguous')

    def test_unclosed_front_matter_needs_manual_review(self):
        source = '---\ntitle: Project\n## Worker\n\nDo not move this.\n'
        self.write('AGENTS.md', source)
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertEqual(plan.moved, {})
        self.assertIn('unclosed YAML front matter', '\n'.join(plan.notes))
        self.assertEqual((self.root / 'AGENTS.md').read_text(), source)

    def test_public_cli_submits_and_reports_invalid_arguments_without_tracebacks(self):
        env = {**os.environ, 'XDG_STATE_HOME': str(self.root.parent / 'state'),
               'AGENT_KIT_CONFIG_HOME': str(self.root.parent / 'config'),
               'PASEO_HOME': str(self.root.parent / 'paseo'), 'PASEO_AGENT_ID': '',
               'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
        kit = Path(migration.__file__).resolve().parents[1] / 'agent-kit'
        source = '## Worker\n\nKeep a delivery checklist.\n'
        self.write('AGENTS.md', source)
        self.write('src/AGENTS.md', '# Nested instructions\n')
        subprocess.run(['git', 'add', '.'], cwd=self.root, env=env, check=True, capture_output=True)
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture',
                        'commit', '-qm', 'Fixture'], cwd=self.root, env=env, check=True, capture_output=True)

        def cli(*args):
            return subprocess.run([kit, *args], cwd=self.root, env=env, capture_output=True, text=True, timeout=15)

        board = cli('board', 'add', 'Migration review', '--deliverable', 'migration', '--json')
        self.assertEqual(board.returncode, 0, board.stderr)
        env['GIT_LITERAL_PATHSPECS'] = '1'
        result = cli('instructions', 'plan', '--root', str(self.root), '--json',
                     '--submit', '--deliverable', 'migration')
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual(plan['nested'], ['src/AGENTS.md'])
        listed = cli('instructions', 'proposal-list', '--root', str(self.root))
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn(plan['proposal']['id'], {item['id'] for item in json.loads(listed.stdout)})
        original = plan['proposal']['id']
        discarded = cli('instructions', 'proposal-discard', original)
        self.assertEqual(discarded.returncode, 0, discarded.stderr)
        duplicate = cli('instructions', 'plan', '--submit', '--deliverable', 'migration')
        self.assertEqual(duplicate.returncode, 0, duplicate.stderr)
        self.assertIn(f'Proposal {original} for migration is discarded.', duplicate.stdout)
        reissued = cli('instructions', 'plan', '--submit', '--deliverable', 'migration', '--reissue', '--json')
        self.assertEqual(reissued.returncode, 0, reissued.stderr)
        fresh = json.loads(reissued.stdout)['proposal']
        self.assertEqual(fresh['reissued_from'], original)
        self.assertEqual(fresh['status'], 'pending')
        self.assertNotEqual(fresh['id'], original)
        self.assertEqual((self.root / 'AGENTS.md').read_text(), source)
        self.assertFalse((self.root / '.agent-kit-instructions.toml').exists())
        for args in (('--move', 'Invalid'), ('--submit', '--deliverable', 'Invalid slug'), ('--reissue',)):
            with self.subTest(args=args):
                invalid = cli('instructions', 'plan', *args)
                self.assertEqual(invalid.returncode, 2, invalid.stderr)
                self.assertNotIn('Traceback', invalid.stderr)

    def test_explicit_mappings_use_configured_rules_path_and_suppress_defaults(self):
        self.write('.agent-kit-instructions.toml', 'rules_path = "handbook/rules"\n')
        self.write('AGENTS.md', '## UI\n\nKeep this.\n\n## Build policy\n\nUse the build tool.\n')
        plan = self.plan(moves=['Build policy=handbook/rules/build.md'])
        self.assertEqual(plan.moved, {'Build policy': 'handbook/rules/build.md'})
        self.assertEqual(plan.retained, ['UI'])
        self.assertNotIn('.agent-kit-instructions.toml', self.edits(plan))
        self.assertIn('[Build policy](handbook/rules/build.md)', self.edits(plan)['AGENTS.md'][1])
        with self.assertRaisesRegex(ValueError, 'rules path'):
            self.plan(moves=['Build policy=docs/rules/build.md'])

    def test_occupied_and_symlink_targets_are_never_overwritten(self):
        self.write('AGENTS.md', '## Lead\n\nLead instructions.\n\n## UI\n\nUI instructions.\n')
        self.write('docs/rules/lead.md', 'Existing sheet.\n')
        external = self.root.parent / 'external.md'
        external.write_text('Outside the repository.\n')
        (self.root / 'docs/rules/ui.md').symlink_to(external)
        plan = self.plan()
        self.assertFalse(plan.moved)
        self.assertRegex('\n'.join(plan.notes), 'Lead.*exists')
        self.assertRegex('\n'.join(plan.notes), 'UI.*symlink')
        self.assertEqual(external.read_text(), 'Outside the repository.\n')

    def test_unsafe_root_guides_are_rejected(self):
        external = self.root.parent / 'other.md'
        external.write_text('Outside the repository.\n')
        (self.root / 'CLAUDE.md').symlink_to(external)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.plan()

    def test_already_routed_repository_is_unchanged(self):
        self.write('AGENTS.md', '# Project\n\n## Instruction routing\n\n## Lead\n\nKeep this.\n')
        self.write('CLAUDE.md', '@AGENTS.md\n')
        self.write(migration.layout.CONFIG_NAME, 'rules_path = "docs/rules"\n')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertRegex('\n'.join(plan.notes), 'already.*routing')

    def test_legacy_claude_body_requires_opt_in_and_survives_conversion(self):
        body = '# Claude project notes\r\n\r\n<!-- retained -->\r\nExact project prose.'
        self.write('AGENTS.md', '# Project\n\nExisting root instructions.\n')
        self.write('CLAUDE.md', body)
        pending = self.plan()
        self.assertEqual(pending.edits, [])
        self.assertRegex('\n'.join(pending.notes), 'CLAUDE.md.*--migrate-claude')
        edits = self.edits(self.plan(migrate_claude=True))
        before, adapter = edits['CLAUDE.md']
        self.assertEqual(before, body)
        self.assertIn('@AGENTS.md', adapter)
        self.assertTrue(edits['AGENTS.md'][1].endswith(body))
        self.assertEqual((self.root / 'CLAUDE.md').read_bytes(), body.encode())

    def test_claude_root_import_and_prose_become_adapter_and_shared_guidance(self):
        self.write('AGENTS.md', '# Project\n')
        for root_import in ('@AGENTS.md\n', '<!-- agent-kit:begin -->\r\n@AGENTS.md\r\n<!-- agent-kit:end -->\r\n'):
            with self.subTest(root_import=root_import):
                prose = 'Review the [Claude hook guide](docs/hook-guide.md) before changing hook configuration.\n'
                self.write('docs/hook-guide.md', '# Hooks\n')
                self.write('CLAUDE.md', root_import + '\n' + prose)
                self.assertEqual(self.plan().edits, [])
                plan = self.plan(migrate_claude=True)
                edits = self.edits(plan)
                self.assertTrue(migration.layout.is_adapter(edits['CLAUDE.md'][1]))
                self.assertTrue(edits['AGENTS.md'][1].endswith(prose))
                self.assertNotIn('@AGENTS.md', edits['AGENTS.md'][1])
                self.assertRegex('\n'.join(plan.notes), 'Review provider-specific instructions')
                migration.proposals.validate_managed(
                    next(edit for edit in plan.edits if edit.path == 'CLAUDE.md'), 'migration')

    def test_existing_topic_layout_is_integrated_across_root_guide_combinations(self):
        table = (
            '| Task | Guide |\n| --- | --- |\n'
            '| Layout | [UI](docs/topics/ui.md) |\n'
            '| Storage | [Storage][storage] |\n'
        )
        self.write('docs/topics/ui.md', '# UI\n')
        self.write('docs/topics/storage.md', '# Storage\n\n[Safety](storage/safety.md)\n')
        self.write('docs/topics/storage/safety.md', '# Safety\n')
        source = ('# Project\n\n## Task guides\n\n' + table + '\n[storage]: docs/topics/storage.md\n'
                  '\n## Worker\n\nKeep this related project guidance.\n')
        for agents, claude in ((source, None), (source, '@AGENTS.md\n'), (None, source)):
            with self.subTest(agents=agents is not None, claude=claude is not None):
                for name, body in (('AGENTS.md', agents), ('CLAUDE.md', claude)):
                    (self.root / name).unlink(missing_ok=True)
                    if body is not None:
                        self.write(name, body)
                plan = self.plan(migrate_claude=agents is None, rules_path='docs/topics')
                edits = self.edits(plan)
                self.assertEqual(tomllib.loads(edits[migration.layout.CONFIG_NAME][1])['rules_path'], 'docs/topics')
                revised = edits['AGENTS.md'][1]
                self.assertNotIn('## Task guides', revised)
                self.assertEqual(revised.count(table), 1)
                self.assertIn('## Instruction routing\n\n' + table, revised)
                self.assertIn('## Worker\n\nKeep this related project guidance.', revised)
                self.assertFalse(any(edit.path.startswith('docs/') for edit in plan.edits))
                for edit in plan.edits:
                    self.write(edit.path, edit.after)
                report = instructions_check.check(self.root)
                self.assertTrue(report['ok'], report)
                self.assertEqual(report['reachable_rules'], [
                    'docs/topics/storage.md', 'docs/topics/storage/safety.md', 'docs/topics/ui.md'])
                (self.root / migration.layout.CONFIG_NAME).unlink()

        self.write('docs/topics/storage/safety.md', 'K' * 13000)
        self.write('docs/topics/unrouted.md', '# Unrouted\n')
        self.write(migration.layout.CONFIG_NAME, 'rules_path = "docs/topics"\n')
        report = instructions_check.check(self.root)
        self.assertEqual({(item['code'], item['path']) for item in report['diagnostics']}, {
            ('rule_budget_exceeded', 'docs/topics/storage/safety.md'),
            ('unreachable_rule', 'docs/topics/unrouted.md'),
        })

    def test_unmapped_routing_rows_stay_and_are_listed_in_the_preview(self):
        self.write('docs/topics/build.md', '# Build\n')
        self.write('docs/images/build.png', 'Image placeholder\n')
        rows = ('| Build | [Build](docs/topics/build.md) |\n'
                '| External | [Reference](https://example.org/reference) |\n'
                '| Diagram | [Image](docs/images/build.png) |\n'
                '| Reminder |\n')
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n' + rows)
        plan = self.plan(rules_path='docs/topics')
        self.assertIn(rows, self.edits(plan)['AGENTS.md'][1])
        notes = '\n'.join(plan.notes)
        for row in rows.splitlines()[1:]:
            self.assertIn(row, notes)
        self.assertNotIn(rows.splitlines()[0], notes)

    def test_routing_adoption_preserves_policy_headings_and_referenced_routing_labels(self):
        self.write('docs/topics/build.md', '# Build\n')
        table = '| Task | Guide |\n| --- | --- |\n| Build | [Build](docs/topics/build.md) |\n'
        for heading, intro in (
            ('Obtain owner approval before any production change', ''),
            ('Task guides', '[Go to guides](#task-guides).\n\n'),
        ):
            with self.subTest(heading=heading):
                self.write('AGENTS.md', f'{intro}## {heading}\n\n{table}')
                revised = self.edits(self.plan(rules_path='docs/topics'))['AGENTS.md'][1]
                self.assertIn(f'## {heading}\n', revised)
                self.assertIn(intro, revised)
                self.assertIn('## Instruction routing\n\n' + table, revised)

    def test_existing_routing_still_allows_config_and_claude_migration(self):
        source = ('## Instruction routing\n\n| When | Read |\n| --- | --- |\n'
                  '| Build | [Build](docs/topics/build.md) |\n')
        self.write('AGENTS.md', source)
        self.write('CLAUDE.md', '@AGENTS.md\n')
        self.write('docs/topics/build.md', '# Build\n')
        edits = self.edits(self.plan(rules_path='docs/topics'))
        self.assertEqual(set(edits), {migration.layout.CONFIG_NAME})
        self.assertEqual(tomllib.loads(edits[migration.layout.CONFIG_NAME][1])['rules_path'], 'docs/topics')
        self.write(migration.layout.CONFIG_NAME, edits[migration.layout.CONFIG_NAME][1])
        self.write('CLAUDE.md', '@AGENTS.md\n\nReview the local hook settings.\n')
        plan = self.plan(migrate_claude=True, rules_path='docs/topics')
        revised = self.edits(plan)['AGENTS.md'][1]
        self.assertTrue(revised.startswith(source))
        self.assertIn('Review the local hook settings.', revised)
        self.assertTrue(self.apply_preview(plan)['ok'])
        self.assertEqual(self.plan(rules_path='docs/topics').edits, [])

    def test_task_guide_table_takes_precedence_over_release_history(self):
        history = ('## Release history\n\n| Version | Notes |\n| --- | --- |\n'
                   '| 1 | [Notes](docs/releases/one.md) |\n| 2 | [Notes](docs/releases/two.md) |\n')
        guide = ('| Task | Guide |\n| --- | --- |\n| Build | [Build](docs/topics/build.md) |\n')
        self.write('AGENTS.md', history + '\n## Task guides\n\n' + guide)
        for path in ('releases/one.md', 'releases/two.md', 'topics/build.md'):
            self.write(f'docs/{path}', '# Document\n')
        plan = self.plan(rules_path='docs/topics')
        revised = self.edits(plan)['AGENTS.md'][1]
        self.assertIn(history, revised)
        self.assertIn('## Instruction routing\n\n' + guide, revised)
        report = self.apply_preview(plan)
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['reachable_rules'], ['docs/topics/build.md'])

    def test_equally_plausible_routing_tables_are_surfaced_without_guessing(self):
        source = ''
        for name, folder in (('Task guides', 'topics'), ('Topic sheets', 'manual')):
            source += (f'## {name}\n\n| Task | Guide |\n| --- | --- |\n'
                       f'| Build | [Build](docs/{folder}/build.md) |\n\n')
            self.write(f'docs/{folder}/build.md', '# Build\n')
        self.write('AGENTS.md', source)
        plan = self.plan()
        self.assertFalse(plan.edits)
        for candidate in ('Task guides', 'Topic sheets', 'docs/topics', 'docs/manual'):
            self.assertIn(candidate, '\n'.join(plan.notes))
        self.assertEqual((self.root / 'AGENTS.md').read_text(), source)
        self.assertIn('## Instruction routing', self.edits(self.plan(rules_path='docs/topics'))['AGENTS.md'][1])

    def test_mixed_guides_merge_compatible_tables_and_preserve_unmapped_rows(self):
        agents = '| When | Read |\n| --- | --- |\n| Build | [Build](docs/topics/build.md) |\n'
        claude = '| Task | Guide |\n| --- | --- |\n| Test | [Test](docs/topics/test.md) |\n'
        self.write('docs/topics/build.md', '# Build\n')
        self.write('docs/topics/test.md', '# Test\n')
        for heading, extras in (
            ('Task guides', ('', '')),
            ('Instruction routing', ('| Build notes | [Site](https://example.org/build) |\n',
                                     '| Test notes | [Site](https://example.org/test) |\n')),
        ):
            with self.subTest(heading=heading):
                self.write('AGENTS.md', f'## {heading}\n\n' + agents + extras[0])
                self.write('CLAUDE.md', '@AGENTS.md\n\n## Task guides\n\n' + claude + extras[1])
                plan = self.plan(migrate_claude=True, rules_path='docs/topics')
                revised = self.edits(plan)['AGENTS.md'][1]
                self.assertIn('## Instruction routing\n\n' + agents + extras[0] + claude.splitlines(True)[2], revised)
                self.assertNotIn('| Task | Guide |', revised)
                for extra in filter(None, extras):
                    self.assertIn(extra, revised)
                    self.assertIn(extra.strip(), '\n'.join(plan.notes))
                report = self.apply_preview(plan)
                self.assertEqual(report['ok'], not any(extras), report)
                self.assertEqual(report['reachable_rules'], ['docs/topics/build.md', 'docs/topics/test.md'])

    def test_reference_labels_resolve_in_their_original_guide(self):
        self.write('docs/releases/latest.md', '# Release notes\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('docs/topics/setup.md', '# Setup\n')
        self.write('AGENTS.md', 'Read [release notes][guide].\n\n[guide]: docs/releases/latest.md\n\n'
                   '## Task guides\n\n| Task | Guide |\n| --- | --- |\n| Setup | [Setup](docs/topics/setup.md) |\n')
        self.write('CLAUDE.md', '@AGENTS.md\n\nSee [guide][] and [guide].\n\n## Task guides\n\n'
                   '| Task | Guide |\n| --- | --- |\n| Build | [Build][guide] |\n\n[guide]: docs/topics/build.md\n')
        plan = self.plan(migrate_claude=True, rules_path='docs/topics')
        revised = self.edits(plan)['AGENTS.md'][1]
        self.assertIn('Read [release notes][guide].\n\n[guide]: docs/releases/latest.md\n', revised)
        match = re.search(r'(?m)^\| Build \| \[Build\]\[([^\]]+)\] \|$', revised)
        self.assertIsNotNone(match, revised)
        label = match[1]
        self.assertNotEqual(label, 'guide')
        self.assertIn(f'[{label}]: docs/topics/build.md', revised)
        self.assertIn(f'See [guide][{label}] and [guide][{label}].', revised)
        report = self.apply_preview(plan)
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['reachable_rules'], ['docs/topics/build.md', 'docs/topics/setup.md'])

    def test_conflicting_definitions_in_one_guide_are_reported_for_review(self):
        self.write('docs/topics/build.md', '# Build\n')
        self.write('docs/topics/test.md', '# Test\n')
        self.write('CLAUDE.md', '@AGENTS.md\n\n## Task guides\n\n'
                   '| Task | Guide |\n| --- | --- |\n| Work | [Work][guide] |\n\n'
                   '[guide]: docs/topics/build.md\n[guide]: docs/topics/test.md\n')
        plan = self.plan(migrate_claude=True)
        self.assertFalse(plan.edits)
        for candidate in ('CLAUDE.md', '[guide]', 'docs/topics/build.md', 'docs/topics/test.md'):
            self.assertIn(candidate, '\n'.join(plan.notes))

    def test_implicit_rules_path_uses_adopted_directory_and_keeps_other_settings(self):
        original_config = ('# The root guide includes operational policy.\nroot_budget_bytes = 9000\n'
                           'keep_existing_rules_path = true\n')
        self.write(migration.layout.CONFIG_NAME, original_config)
        self.write('docs/topics/build.md', '# Build\n')
        table = '| Task | Guide |\n| --- | --- |\n| Build | [Build](docs/topics/build.md) |\n'
        self.write('AGENTS.md', table)
        plan = self.plan()
        edits = self.edits(plan)
        config = tomllib.loads(edits[migration.layout.CONFIG_NAME][1])
        self.assertEqual(config['rules_path'], 'docs/topics')
        self.assertEqual(config['root_budget_bytes'], 9000)
        self.assertIn(original_config, edits[migration.layout.CONFIG_NAME][1])

    def test_code_formatted_path_cell_is_adopted_and_checked_as_a_route(self):
        self.write('docs/topics/build.md', '# Build\n')
        table = '| File | Contents |\n| --- | --- |\n| `docs/topics/build.md` | Build guidance |\n'
        self.write('AGENTS.md', table)
        plan = self.plan()
        edits = self.edits(plan)
        self.assertIn('## Instruction routing\n\n' + table.replace('docs/topics/', 'docs/rules/'), edits['AGENTS.md'][1])
        report = self.apply_preview(plan)
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['reachable_rules'], ['docs/rules/build.md'])

    def test_rules_path_flag_overrides_detection_without_discarding_the_table(self):
        self.write('AGENTS.md', '## Task guides\n\n| Guide |\n| --- |\n| [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write(migration.layout.CONFIG_NAME, 'root_budget_bytes = 9000\n')
        args = self.parse('--rules-path', 'docs/manual', '--submit', '--deliverable', 'migration')
        with patch.object(migration.proposals, 'submit', return_value={'id': 'proposal', 'deliverable': 'migration',
                                                                     'status': 'pending'}) as queue, redirect_stdout(io.StringIO()):
            args.func(args)
        edits = queue.call_args.kwargs['edits']
        migration.proposals.validate_edits(edits, 'migration',
                                           ('docs/manual', 'docs/decisions/instructions.json', 'docs/decisions/archive'),
                                           None, queue.call_args.kwargs['file_moves'])
        after = {edit.path: edit.after for edit in edits}
        config = tomllib.loads(after[migration.layout.CONFIG_NAME])
        self.assertEqual(config['rules_path'], 'docs/manual')
        self.assertEqual(config['root_budget_bytes'], 9000)
        self.assertIn('| [Build](docs/manual/build.md) |', after['AGENTS.md'])
        with self.assertRaisesRegex(ValueError, 'worktree-relative'):
            self.plan(rules_path='../outside')

    def test_table_examples_do_not_change_the_default_when_no_layout_exists(self):
        self.write('docs/topics/build.md', '# Build\n')
        example = '| Task | Guide |\n| --- | --- |\n| Build | [Build](docs/topics/build.md) |\n'
        source = '# Project\n\n```markdown\n' + example + '```\n'
        self.write('AGENTS.md', source)
        edits = self.edits(self.plan())
        self.assertEqual(tomllib.loads(edits[migration.layout.CONFIG_NAME][1])['rules_path'], 'docs/rules')
        self.assertTrue(edits['AGENTS.md'][1].startswith(source))
        self.assertTrue(edits['AGENTS.md'][1].endswith('| When | Read |\n| --- | --- |\n'))

    def test_legacy_claude_imports_and_links_need_manual_review(self):
        for body in ('@nested/guide.md\n', '## Overview\n\n[Overview](#overview)\n'):
            with self.subTest(body=body):
                self.write('CLAUDE.md', body)
                plan = self.plan(migrate_claude=True)
                self.assertEqual(plan.edits, [])
                self.assertRegex('\n'.join(plan.notes), 'CLAUDE.md.*manual')

    def test_nested_links_to_root_sections_keep_the_target_in_root(self):
        self.write('AGENTS.md', '## Domain\n\nDomain guidance.\n')
        self.write('packages/CLAUDE.md', '[Shared domain](../AGENTS.md#domain)\n')
        plan = self.plan()
        self.assertEqual(plan.retained, ['Domain'])
        self.assertRegex('\n'.join(plan.notes), 'Domain.*link')

    def test_preview_and_submit_use_same_edits(self):
        self.write('AGENTS.md', '## Worker\n\nLocal duties: café.\n')
        preview = self.parse('--json')
        submit = self.parse('--json', '--submit', '--deliverable', 'migration')
        output = io.StringIO()
        with patch.object(migration.proposals, 'submit') as queue, redirect_stdout(output):
            preview.func(preview)
            queue.assert_not_called()
            self.assertFalse((self.root / '.agent-kit-instructions.toml').exists())
        result = json.loads(output.getvalue())
        self.assertIn('+++ b/docs/rules/worker.md', result['diff'])
        measurements = {row['path']: row for row in result['measurements']}
        self.assertEqual(measurements['docs/rules/worker.md'], {
            'path': 'docs/rules/worker.md', 'before_bytes': None,
            'after_bytes': len('## Worker\n\nLocal duties: café.\n'.encode()),
        })
        output = io.StringIO()
        with patch.object(migration.proposals, 'submit', return_value={'id': 'proposal'}) as queue, redirect_stdout(output):
            submit.func(submit)
        args, kwargs = queue.call_args
        self.assertEqual(args, (self.root,))
        self.assertEqual(kwargs['source'], 'migration')
        self.assertEqual(kwargs['deliverable'], 'migration')
        self.assertEqual([asdict(edit) for edit in kwargs['edits']], result['edits'])
        self.assertEqual(json.loads(output.getvalue())['proposal'], {'id': 'proposal'})

    def test_setext_routing_is_recognized(self):
        self.write('AGENTS.md', 'Instruction routing\n-------------------\n\n## UI\n\nUI rules.\n')
        self.write('CLAUDE.md', '@AGENTS.md\n')
        self.write(migration.layout.CONFIG_NAME, 'rules_path = "docs/rules"\n')
        self.assertEqual(self.plan().edits, [])

    def test_mapped_section_does_not_take_the_following_setext_section(self):
        self.write('AGENTS.md', '## Lead\n\nLead guidance.\n\nOverview\n--------\n\nStanding guidance.\n')
        edits = self.edits(self.plan())
        self.assertEqual(edits['docs/rules/lead.md'][1], '## Lead\n\nLead guidance.\n\n')
        self.assertIn('Overview\n--------\n\nStanding guidance.', edits['AGENTS.md'][1])

    def test_legacy_or_existing_adapter_with_managed_markers(self):
        self.write('AGENTS.md', '# Project\n')
        self.write('CLAUDE.md', '<!-- agent-kit:begin -->\n@AGENTS.md\n<!-- agent-kit:end -->\n')
        self.assertNotIn('CLAUDE.md', self.edits(self.plan()))
        self.write('CLAUDE.md', '<!-- agent-kit:begin -->\nCustom body.\n<!-- agent-kit:end -->\n')
        plan = self.plan(migrate_claude=True)
        self.assertFalse(plan.edits)
        self.assertRegex('\n'.join(plan.notes), 'CLAUDE.md.*manual')

    def test_bom_prefixed_claude_front_matter_requires_manual_review(self):
        body = '\ufeff---\ntitle: Claude project notes\n---\n\n# Legacy project notes\n'
        self.write('CLAUDE.md', body)
        plan = self.plan(migrate_claude=True)
        self.assertEqual(plan.edits, [])
        self.assertRegex('\n'.join(plan.notes), 'CLAUDE.md.*manual.*front matter')
        self.assertEqual((self.root / 'CLAUDE.md').read_bytes(), body.encode())

    def test_incomplete_markdown_does_not_hide_routing_or_move_sections(self):
        for body in ('## Lead\n\n```markdown\n## UI\n', '## Lead\n\n<!-- open comment'):
            with self.subTest(body=body):
                self.write('AGENTS.md', body)
                plan = self.plan()
                self.assertEqual(plan.edits, [])
                self.assertRegex('\n'.join(plan.notes), 'AGENTS.md.*manual')

    def test_automatic_alias_collision_retains_both_sections(self):
        self.write('AGENTS.md', '## DB\n\nDatabase rules.\n\n## Database\n\nOther rules.\n')
        plan = self.plan()
        self.assertFalse(plan.moved)
        self.assertEqual(plan.retained, ['DB', 'Database'])
        self.assertRegex('\n'.join(plan.notes), 'DB.*same')

    def test_marked_kit_block_does_not_detach_project_subsections(self):
        self.write('AGENTS.md', '## Lead\n\nLead duties.\n\n'
                   '<!-- agent-kit:begin -->\nKit rules.\n<!-- agent-kit:end -->\n\n'
                   '### Lead follow-up\n\nKeep project notes where they are.\n')
        plan = self.plan()
        self.assertEqual(plan.retained, ['Lead'])
        self.assertRegex('\n'.join(plan.notes), 'Lead.*managed block')

    def test_unlinked_crlf_section_and_existing_plain_adapter_are_preserved(self):
        body = '## Domain\r\n\r\nDomain guidance with no final newline.'
        self.write('AGENTS.md', '# Project\r\n\r\n' + body)
        self.write('CLAUDE.md', '@AGENTS.md\r\n')
        edits = self.edits(self.plan())
        self.assertEqual(edits['docs/rules/domain.md'], (None, body))
        self.assertIn('## Instruction routing\r\n', edits['AGENTS.md'][1])
        self.assertNotIn('CLAUDE.md', edits)

    def test_explicit_mappings_reject_escapes_and_new_nested_guides(self):
        self.write('AGENTS.md', '## Lead\n\nLead duties.\n')
        cases = {
            'Lead=docs/rules/../escape.md': 'rules path',
            'Lead=docs/rules/AGENTS.md': 'nested instruction guide',
            'Lead=docs/rules/claude.md': 'nested instruction guide',
        }
        for option, message in cases.items():
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, message):
                self.plan(moves=[option])

    def test_submit_requires_deliverable(self):
        args = self.parse('--submit')
        with self.assertRaisesRegex(ValueError, '--deliverable'):
            args.func(args)

    def test_default_relocation_rewrites_links_with_fragments(self):
        guides = ('## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                  '| Build | [Build](docs/topics/build.md#build) |\n')
        self.write('AGENTS.md', guides)
        self.write('docs/topics/build.md', '# Build\n\n[Safety](more/safety.md#safe) and [Setup](../setup.md#setup).\n')
        self.write('docs/topics/more/safety.md', '# Safe\n\n[Back](../build.md#build).\n')
        self.write('docs/setup.md', '# Setup\n\n[guide]: topics/build.md#build\n\nRead [guide].\n')
        self.write('src/AGENTS.md', '[Guide](../docs/topics/more/safety.md#safe).\n')
        self.write('src/CLAUDE.md', '@AGENTS.md\n')
        self.write('README.md', '<a href="docs/topics/build.md#build">Build</a>\n')
        plan = self.plan()
        self.assertTrue(plan.edits, plan.notes)
        edits = self.edits(plan)
        self.assertEqual((self.root / 'AGENTS.md').read_text(), guides)
        self.assertFalse((self.root / 'docs/rules').exists())
        self.assertIsNone(edits['docs/topics/build.md'][1])
        self.assertEqual(edits['docs/rules/build.md'][1],
                         '# Build\n\n[Safety](more/safety.md#safe) and [Setup](../setup.md#setup).\n')
        self.assertIn('[Back](../build.md#build)', edits['docs/rules/more/safety.md'][1])
        self.assertIn('](docs/rules/build.md#build)', edits['AGENTS.md'][1])
        self.assertIn('[guide]: rules/build.md#build', edits['docs/setup.md'][1])
        self.assertIn('](../docs/rules/more/safety.md#safe)', edits['src/AGENTS.md'][1])
        self.assertIn('href="docs/rules/build.md#build"', edits['README.md'][1])
        report = self.apply_preview(plan)
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['reachable_rules'], ['docs/rules/build.md', 'docs/rules/more/safety.md'])

    def test_move_with_unchanged_rules_path_setting_sharing_the_old_directory_name(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](handbook/rules/build.md) |\n')
        self.write('handbook/rules/build.md', '# Build\n')
        self.write(migration.layout.CONFIG_NAME, 'rules_path = "docs/rules"\n')
        plan = self.plan()
        self.assertEqual(plan.file_moves, {'handbook/rules/build.md': 'docs/rules/build.md'}, plan.notes)
        self.assertNotIn(migration.layout.CONFIG_NAME, self.edits(plan))
        report = self.apply_preview(plan)
        self.assertTrue(report['ok'], report)

    def test_move_masks_only_the_validated_toml_path_value(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](handbook/rules/build.md) |\n')
        self.write('handbook/rules/build.md', '# Build\n')
        setting = 'rules_path="docs/rules"'
        self.write(migration.layout.CONFIG_NAME, setting + ' # existing path\n')
        plan = self.plan()
        self.assertEqual(plan.file_moves, {'handbook/rules/build.md': 'docs/rules/build.md'}, plan.notes)
        self.assertNotIn(migration.layout.CONFIG_NAME, self.edits(plan))
        comment = setting + ' # Previous destination: handbook/rules/\n'
        self.write(migration.layout.CONFIG_NAME, comment)
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertIn(f'{migration.layout.CONFIG_NAME}:1', '\n'.join(plan.notes))
        self.assertEqual((self.root / migration.layout.CONFIG_NAME).read_text(), comment)

    def test_relocation_rename_map_rewrites_routes_and_intra_sheet_links(self):
        self.write('AGENTS.md', '## Task guides\n\n| File | Contents |\n| --- | --- |\n'
                   '| `docs/topics/build.md` | Build guidance |\n')
        self.write('docs/topics/build.md', '# Build\n\n[Follow-up](<nested/Old notes.md#follow-up>).\n')
        self.write('docs/topics/nested/Old notes.md', '# Follow-up\n\n[Build](../build.md#build).\n')
        plan = self.plan(renames=['build.md=advanced/build-guide.md', 'nested/Old notes.md=follow-up.md'])
        self.assertTrue(plan.edits, plan.notes)
        edits = self.edits(plan)
        self.assertIn('`docs/rules/advanced/build-guide.md`', edits['AGENTS.md'][1])
        self.assertIn('](<../nested/follow-up.md#follow-up>)', edits['docs/rules/advanced/build-guide.md'][1])
        self.assertIn('](../advanced/build-guide.md#build)', edits['docs/rules/nested/follow-up.md'][1])
        report = self.apply_preview(plan)
        self.assertTrue(report['ok'], report)

    def test_move_rebases_images_and_links_to_emptied_directories(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n'
                   '| Test | [Test](docs/topics/verification/test.md) |\n')
        self.write('docs/topics/build.md', '# Build\n\n![Diagram](diagram.png "Original")\n'
                   '\n![Reference diagram][diagram]\n\n[diagram]: diagram.png#detail\n')
        self.write('docs/topics/diagram.png', 'Image placeholder')
        self.write('docs/topics/verification/test.md', '# Test\n')
        self.write('README.md', '[Tests](docs/topics/verification/) and [Assets](docs/topics/).\n')
        plan = self.plan()
        edits = self.edits(plan)
        self.assertIn('![Diagram](../topics/diagram.png "Original")', edits['docs/rules/build.md'][1])
        self.assertIn('[diagram]: ../topics/diagram.png#detail', edits['docs/rules/build.md'][1])
        self.assertEqual(edits['README.md'][1], '[Tests](docs/rules/verification/) and [Assets](docs/topics/).\n')
        self.assertNotIn('docs/topics/diagram.png', edits)

    def test_move_flags_links_escaping_the_original_checkout(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n\n[Shared](../../../shared.md).\n')
        self.write('shared.md', '# A different target\n')
        plan = self.plan(renames=['build.md=advanced/build.md'])
        self.assertEqual(plan.edits, [])
        self.assertIn('docs/topics/build.md:3', '\n'.join(plan.notes))
        self.assertIn('../../../shared.md', '\n'.join(plan.notes))

    def test_move_rejects_a_git_ignored_destination_in_preview(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('.gitignore', '/docs/rules/\n')
        with self.assertRaisesRegex(ValueError, r'ignored.*docs/rules/build\.md'):
            self.plan()
        self.assertEqual((self.root / 'docs/topics/build.md').read_bytes(), b'# Build\n')
        self.assertFalse((self.root / 'docs/rules').exists())

    def test_move_blocks_on_residual_paths_in_tracked_text(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        files = {
            'README.md': '[Open [build guide]](/docs/topics/build.md)\n',
            'docs/linked-image.md': '[![Badge](badge.png)](topics/build.md)\n',
            'docs/multiline.md': '[Build](\n  ./topics/build.md\n)\n',
            'docs/reference.md': '[build]:\n  ../docs/topics/build.md\n',
            'docs/directory.md': '[Open [guides]](topics/)\n',
            'snippet.py': 'HELP = "docs/topics/build.md"\n',
        }
        for path, content in files.items():
            self.write(path, content)
        self.track(*files)
        before = (self.root / '.git/index').read_bytes()
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertEqual(plan.file_moves, {})
        for path, content in files.items():
            number = 2 if path in ('docs/multiline.md', 'docs/reference.md') else 1
            with self.subTest(path=path):
                self.assertIn(f'{path}:{number}', '\n'.join(plan.notes))
                self.assertEqual((self.root / path).read_bytes(), content.encode())
        self.assertEqual((self.root / '.git/index').read_bytes(), before)
        self.assertFalse((self.root / 'docs/rules').exists())

    def test_coarse_audit_blocks_untracked_nested_links(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        note = '[Open [build guide]](docs/topics/build.md)\n'
        self.write('README.md', note)
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertIn('README.md:1', '\n'.join(plan.notes))
        self.assertEqual((self.root / 'README.md').read_text(), note)

    def test_coarse_audit_decodes_escaped_and_percent_encoded_destinations(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build%28legacy%29.md) |\n')
        self.write('docs/topics/build(legacy).md', '# Legacy build\n')
        self.write('README.md', r'[Open [legacy]](docs/topics/build\(legacy\).md)' + '\n'
                   '[Open [legacy]](docs/topics/%62uild(legacy%29.md)\n')
        self.track('README.md')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        for line in (1, 2):
            self.assertIn(f'README.md:{line}', '\n'.join(plan.notes))

    def test_coarse_audit_blocks_case_different_paths(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('README.md', '[Build](docs/topics/BUILD.md)\n')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertIn('README.md:1', '\n'.join(plan.notes))

    def test_coarse_audit_reads_bom_marked_utf16_and_utf32(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        script = '# Setup\nGet-Content "docs/topics/build.md"\n'
        for encoding, bom in (
            ('utf-16-le', codecs.BOM_UTF16_LE),
            ('utf-16-be', codecs.BOM_UTF16_BE),
            ('utf-32-le', codecs.BOM_UTF32_LE),
            ('utf-32-be', codecs.BOM_UTF32_BE),
        ):
            with self.subTest(encoding=encoding):
                original = bom + script.encode(encoding)
                path = self.root / 'setup.ps1'
                path.write_bytes(original)
                self.track('setup.ps1')
                plan = self.plan()
                self.assertEqual(plan.edits, [])
                self.assertIn('setup.ps1:2', '\n'.join(plan.notes))
                self.assertEqual(path.read_bytes(), original)

    def test_coarse_audit_rejects_malformed_bom_marked_text(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        original = codecs.BOM_UTF16_LE + b'x'
        path = self.root / 'setup.ps1'
        path.write_bytes(original)
        self.track('setup.ps1')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertRegex('\n'.join(plan.notes), r'setup\.ps1.*UTF-16')
        self.assertEqual(path.read_bytes(), original)

    def test_coarse_audit_blocks_canonically_equivalent_filenames(self):
        sheet = 'docs/topics/Caf\N{LATIN SMALL LETTER E WITH ACUTE}.md'
        alias = 'docs/topics/Cafe\N{COMBINING ACUTE ACCENT}.md'
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   f'| Setup | [Setup]({sheet}) |\n')
        self.write(sheet, '# Setup\n')
        # Keep the source directory in place so the filename alone must be found.
        self.write('docs/topics/logo.png', 'Image placeholder')
        self.write('README.md', f'[Setup]({alias})\n')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertIn('README.md:1', '\n'.join(plan.notes))
        self.assertTrue((self.root / sheet).is_file())

    def test_coarse_audit_checks_the_identity_of_supported_destinations(self):
        sheet = 'docs/topics/build.md'
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   f'| Build | [Build]({sheet}) |\n')
        self.write(sheet, '# Build\n')
        alias = self.root / 'build.md'
        os.link(self.root / sheet, alias)
        self.write('README.md', '[Build](build.md)\n')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertIn('README.md:1', '\n'.join(plan.notes))
        self.assertTrue(alias.samefile(self.root / sheet))

    def test_coarse_audit_blocks_unknown_syntax_in_untracked_text(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('setup.note', 'expand!(lookup&sol;BU&#73;LD&percnt;2Emd)\nlookup: TOPICS\n')
        self.write('.gitignore', '/local.note\n')
        self.write('local.note', 'expand!(lookup/build.md)\n')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertIn('setup.note:1', '\n'.join(plan.notes))
        self.assertIn('setup.note:2', '\n'.join(plan.notes))
        self.assertNotIn('local.note', '\n'.join(plan.notes))
        self.assertFalse((self.root / 'docs/rules').exists())

    def test_coarse_audit_lists_remote_urls_with_old_paths(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        url = 'https://example.org/repo/blob/main/docs/topics/build.md#build'
        self.write('README.md', f'[External]({url})\n')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertIn('README.md:1', '\n'.join(plan.notes))
        self.assertIn(url, '\n'.join(plan.notes))

    def test_move_blocks_on_an_inbound_symlink_alias(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('README.md', '[Build](docs/topic-alias/build.md#build)\n')
        alias = self.root / 'docs/topic-alias'
        alias.symlink_to('topics', target_is_directory=True)
        self.track('README.md', 'docs/topic-alias')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertRegex('\n'.join(plan.notes), r'README\.md:1.*symlink')
        self.assertEqual(alias.readlink(), Path('topics'))
        self.assertEqual((alias / 'build.md').read_bytes(), b'# Build\n')
        self.assertFalse((self.root / 'docs/rules').exists())

    def test_link_sweep_preserves_literal_examples_and_source_files(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        example = '[Build](docs/topics/build.md)'
        readme = (f'{example}\n\nLiteral: `{example}`.\n\n'
                  f'`Wrapped literal\n{example}`\n\n```markdown\n{example}\n```\n'
                  """<span data-example='href="docs/topics/build.md"'>Example</span>\n""")
        self.write('README.md', readme)
        self.write('script.py', f'HELP = "{example}"\n')
        blocked = self.plan()
        self.assertEqual(blocked.edits, [])
        self.assertIn('README.md:3', '\n'.join(blocked.notes))
        self.assertIn('script.py:1', '\n'.join(blocked.notes))
        readme = readme.replace('docs/topics/build.md', 'docs/examples/sample.md')
        readme = readme.replace('docs/examples/sample.md', 'docs/topics/build.md', 1)
        self.write('README.md', readme)
        self.write('script.py', 'HELP = "[Example](docs/examples/sample.md)"\n')
        edits = self.edits(self.plan())
        self.assertEqual(edits['README.md'][1], readme.replace('docs/topics/', 'docs/rules/', 1))
        self.assertNotIn('script.py', edits)

    def test_inbound_agents_anchors_keep_the_original_heading_identity(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n\n'
                   '## Reference\n\n### Instruction routing\n\nSpecific policy.\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('README.md', '[Tasks](AGENTS.md#task-guides), [Policy](AGENTS.md#instruction-routing).\n')
        plan = self.plan()
        edits = self.edits(plan)
        self.assertIn('## Task guides\n\n## Instruction routing', edits['AGENTS.md'][1])
        self.assertIn('### Instruction routing\n\nSpecific policy.', edits['AGENTS.md'][1])
        self.assertEqual(edits['README.md'][1],
                         '[Tasks](AGENTS.md#task-guides), [Policy](AGENTS.md#instruction-routing-1).\n')

    def test_claude_only_move_rebases_links_before_replacing_the_guide(self):
        self.write('CLAUDE.md', '# Project\n\n## Setup\n\nSetup guidance.\n\n[Setup](#setup).\n\n'
                   '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md#build) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('README.md', '[Task guides](CLAUDE.md#task-guides).\n')
        plan = self.plan(migrate_claude=True)
        revised = self.edits(plan)
        self.assertIn('[Setup](#setup)', revised['AGENTS.md'][1])
        self.assertIn('[Build](docs/rules/build.md#build)', revised['AGENTS.md'][1])
        self.assertIn('[Task guides](AGENTS.md#task-guides)', revised['README.md'][1])
        self.assertTrue(self.apply_preview(plan)['ok'])

    def test_common_ancestor_does_not_add_unrelated_manuals_to_sheet_inventory(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](handbook/development/build.md) |\n'
                   '| Deploy | [Deploy](handbook/operations/deploy.md) |\n')
        self.write('handbook/development/build.md', '# Build\n\n[Safety](safety.md).\n')
        self.write('handbook/development/safety.md', '# Safety\n')
        self.write('handbook/operations/deploy.md', '# Deploy\n')
        self.write('handbook/architecture.md', '# Architecture\n')
        plan = self.plan()
        self.assertEqual(plan.file_moves, {
            'handbook/development/build.md': 'docs/rules/development/build.md',
            'handbook/development/safety.md': 'docs/rules/development/safety.md',
            'handbook/operations/deploy.md': 'docs/rules/operations/deploy.md',
        })
        self.assertIn('handbook/architecture.md', '\n'.join(plan.notes))
        self.assertTrue(self.apply_preview(plan)['ok'])

    def test_ignored_routed_sheet_blocks_the_move_with_a_diagnostic(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n'
                   '| Local | [Local](docs/topics/local.md) |\n')
        self.write('.gitignore', '/docs/topics/local.md\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('docs/topics/local.md', '# Local\n')
        plan = self.plan()
        self.assertEqual(plan.edits, [])
        self.assertRegex('\n'.join(plan.notes), r'(?i)excluded.*docs/topics/local\.md')

    def test_keep_existing_path_rejects_renames(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write(migration.layout.CONFIG_NAME, 'keep_existing_rules_path = true\n')
        with self.assertRaisesRegex(ValueError, 'keep_existing_rules_path.*--rename'):
            self.plan(renames=['build.md=compile.md'])
        with self.assertRaisesRegex(ValueError, 'keep_existing_rules_path.*--rules-path'):
            self.plan(rules_path='other/rules')

    def test_completed_custom_layout_and_rename_are_idempotent(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/nested/build.md) |\n')
        self.write('docs/topics/nested/build.md', '# Build\n')
        options = {'rules_path': 'handbook/rules', 'renames': ['docs/topics/nested/build.md=compile.md']}
        first = self.plan(**options)
        self.assertTrue(self.apply_preview(first)['ok'])
        self.assertEqual(self.plan().edits, [])
        self.assertEqual(self.plan(renames=options['renames']).edits, [])
        self.assertEqual(self.plan(**options).edits, [])

    def test_legacy_ceiling_follows_renamed_sheet(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n\n' + 'x' * 14000 + '\n')
        self.write(migration.layout.CONFIG_NAME, 'root_budget_bytes = 9000\n\n[legacy_ceiling_bytes]\n'
                   '"docs/topics/build.md" = 15000\n"AGENTS.md" = 10000\n')
        plan = self.plan(renames=['build.md=compile.md'])
        config = tomllib.loads(self.edits(plan)[migration.layout.CONFIG_NAME][1])
        self.assertEqual(config['legacy_ceiling_bytes'], {'docs/rules/compile.md': 15000, 'AGENTS.md': 10000})
        self.assertEqual(config['root_budget_bytes'], 9000)
        self.assertTrue(self.apply_preview(plan)['ok'])

    def test_overlapping_rename_targets_fail_during_preview(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n'
                   '| Test | [Test](docs/topics/test.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('docs/topics/test.md', '# Test\n')
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            self.plan(renames=['build.md=Parent.md', 'test.md=parent.md/test.md'])

    def test_rules_path_and_config_can_keep_the_existing_folder(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        cli = self.plan(rules_path='docs/topics')
        self.write(migration.layout.CONFIG_NAME, 'keep_existing_rules_path = true\n')
        configured = self.plan()
        for plan in (cli, configured):
            edits = self.edits(plan)
            self.assertNotIn('docs/topics/build.md', edits)
            self.assertIn('](docs/topics/build.md)', edits['AGENTS.md'][1])
            self.assertEqual(tomllib.loads(edits[migration.layout.CONFIG_NAME][1])['rules_path'], 'docs/topics')

    def test_routing_label_with_inline_comment_is_preserved(self):
        self.write('AGENTS.md', '## Task guides <!-- rationale for this section -->\n\n'
                   '| Task | Guide |\n| --- | --- |\n| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        revised = self.edits(self.plan())['AGENTS.md'][1]
        self.assertIn('## Task guides <!-- rationale for this section -->\n', revised)
        self.assertIn('## Instruction routing\n', revised)

    def test_lone_package_license_table_is_not_routing(self):
        source = '| Package | License |\n| --- | --- |\n| Dependency | [Terms](docs/licenses/terms.md) |\n'
        self.write('AGENTS.md', source)
        self.write('docs/licenses/terms.md', '# Terms\n')
        edits = self.edits(self.plan())
        self.assertTrue(edits['AGENTS.md'][1].startswith(source))
        self.assertEqual(tomllib.loads(edits[migration.layout.CONFIG_NAME][1])['rules_path'], 'docs/rules')
        self.assertNotIn('docs/licenses/terms.md', edits)

    def test_merging_claude_table_keeps_routing_heading_with_comment(self):
        self.write('AGENTS.md', '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        heading = '## Task guides <!-- Keep the approval reminder here. -->\n'
        self.write('CLAUDE.md', '@AGENTS.md\n\n' + heading + '\n| Task | Guide |\n| --- | --- |\n'
                   '| Review | [Review](docs/topics/review.md) |\n')
        self.write('docs/topics/build.md', '# Build\n')
        self.write('docs/topics/review.md', '# Review\n')
        plan = self.plan(migrate_claude=True)
        revised = self.edits(plan)['AGENTS.md'][1]
        self.assertIn(heading, revised)
        self.assertEqual(revised.count('| Task | Guide |'), 1)

    def test_claude_links_rebase_to_their_original_heading_after_merge(self):
        self.write('AGENTS.md', '## Setup\n\nRoot setup.\n\n[Root setup](#setup).\n\n'
                   '[Claude guides](CLAUDE.md#task-guides).\n')
        self.write('CLAUDE.md', '@AGENTS.md\n\n## Setup\n\nClaude setup.\n\n[Local setup](#setup).\n'
                   '\n## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                   '| Build | [Build](docs/topics/build.md) |\n')
        self.write('docs/topics/build.md', '# Build\n\n[Setup](../../CLAUDE.md#setup).\n')
        self.write('docs/README.md', '[Setup](../CLAUDE.md#setup).\n')
        plan = self.plan(migrate_claude=True)
        edits = self.edits(plan)
        revised = edits['AGENTS.md'][1]
        self.assertIn('[Root setup](#setup)', revised)
        self.assertIn('[Local setup](#setup-1)', revised)
        self.assertIn('[Claude guides](AGENTS.md#task-guides)', revised)
        self.assertIn('](../AGENTS.md#setup-1)', edits['docs/README.md'][1])
        self.assertIn('](../../AGENTS.md#setup-1)', edits['docs/rules/build.md'][1])
        self.assertIn('CLAUDE.md#task-guides', '\n'.join(plan.notes))
        report = self.apply_preview(plan)
        self.assertTrue(report['ok'], report)

    def test_unresolved_inbound_claude_anchor_pauses_migration(self):
        self.write('AGENTS.md', '[Unresolved](CLAUDE.md#unknown).\n')
        self.write('CLAUDE.md', '@AGENTS.md\n\n## Setup\n\nClaude setup.\n')
        plan = self.plan(migrate_claude=True)
        self.assertFalse(plan.edits)
        self.assertIn('CLAUDE.md#unknown', '\n'.join(plan.notes))

    def test_empty_root_table_is_replaced_by_populated_claude_table(self):
        self.write('AGENTS.md', '## Instruction routing\n\n| When | Read |\n| --- | --- |\n')
        self.write('CLAUDE.md', '@AGENTS.md\n\n## Task guides\n\n| File | Contents |\n| --- | --- |\n'
                   '| `docs/topics/build.md` | Build guidance |\n')
        self.write('docs/topics/build.md', '# Build\n')
        plan = self.plan(migrate_claude=True)
        revised = self.edits(plan)['AGENTS.md'][1]
        self.assertIn('## Instruction routing\n\n| File | Contents |', revised)
        self.assertNotIn('| When | Read |', revised)
        report = self.apply_preview(plan)
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['reachable_rules'], ['docs/rules/build.md'])

    def test_conflicting_route_keys_are_reported_before_merging(self):
        for guide, name in (('AGENTS.md', 'build'), ('CLAUDE.md', 'compile')):
            self.write(guide, '## Task guides\n\n| Task | Guide |\n| --- | --- |\n'
                       f'| Build | [Guide](docs/topics/{name}.md) |\n')
            self.write(f'docs/topics/{name}.md', '# Build guidance\n')
        plan = self.plan(migrate_claude=True)
        self.assertFalse(plan.edits)
        for value in ('AGENTS.md', 'CLAUDE.md', 'docs/topics/build.md', 'docs/topics/compile.md'):
            self.assertIn(value, '\n'.join(plan.notes))


if __name__ == '__main__':
    unittest.main()
