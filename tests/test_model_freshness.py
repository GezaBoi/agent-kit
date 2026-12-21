import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import board_store, machine_setup, model_freshness as freshness, model_schedule
from tools.setup_agent import BuiltinSteps


class ModelFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(self.home),
            'PASEO_HOME': str(self.home / 'paseo'),
            'XDG_STATE_HOME': str(self.home / 'state'),
            'AGENT_KIT_CONFIG_HOME': str(self.home / 'kit-config'),
        }))
        self.paths, self.root = machine_setup.locations()
        self.paths['paseo'].parent.mkdir()
        self.options = self.home / 'kit-config' / 'machine.toml'
        self.options.parent.mkdir()
        self.catalogs = {
            'codex': ['gpt-6.2-astra', 'gpt-6.3-astra', 'gpt-7-astra[1m]', 'gpt-8-sol', 'gpt-6-luna'],
            'claude': ['claude-fable-5', 'claude-fable-5-1', 'claude-fable-5-2', 'claude-fable-5-3[1m]',
                       'claude-fable-5-9-preview', 'claude-opus-5-5', 'claude-haiku-5-5'],
        }
        self.enterContext(patch.object(machine_setup, 'paseo_rows', side_effect=self.provider_rows))

    def provider_rows(self, home, command, provider=None, *, key):
        if command == 'ls':
            return [{'id': provider, 'status': 'available'} for provider in self.catalogs]
        rows = self.catalogs.get(provider)
        return [{'id': model, 'thinkingOptionIds': ['high']} for model in rows] if rows is not None else None

    def profiles(self, *rows):
        if rows:
            self.paths['paseo'].write_text(json.dumps({'daemon': {'agentProfiles': rows}, 'untouched': 42}))
        return json.loads(self.paths['paseo'].read_text())['daemon']['agentProfiles']

    def args(self, **overrides):
        return argparse.Namespace(**{
            'apply': False, 'approve_upgrade': [], 'expect_plan': None, 'scheduled_models': False, **overrides,
        })

    def run_check(self, **overrides):
        with contextlib.redirect_stderr(io.StringIO()):
            return freshness.run(self.args(**overrides), self.paths, self.root)

    def test_strict_same_family_and_variant_rules_for_both_providers(self):
        for provider, old, new in [
            ('codex', 'gpt-6.2-astra', 'gpt-6.3-astra'),
            ('claude', 'claude-fable-5-1', 'claude-fable-5-2'),
        ]:
            with self.subTest(provider=provider):
                self.profiles({'provider': provider, 'name': 'Reviewer', 'model': old},
                              {'provider': provider, 'name': 'Other', 'model': 'unrecognized'},
                              {'provider': provider, 'name': 'Long', 'model': old + '[1m]'})
                result = self.run_check()
                self.assertEqual(result['profiles'][0]['newer'], [new])
                self.assertEqual(result['profiles'][1]['status'], 'unknown model')
                self.assertEqual(result['profiles'][2]['status'], 'long-context variant')
                self.assertEqual(self.profiles()[0]['model'], old)

    def test_applies_only_eligible_profiles_and_reloads(self):
        self.profiles({'provider': 'codex', 'name': 'Reviewer', 'model': 'gpt-6.2-astra'},
                      {'provider': 'claude', 'name': 'Advisor', 'model': 'claude-fable-5-1',
                       'thinkingOptionId': 'high', 'extra': {'preserved': True}})
        with patch.object(freshness, 'reload_profiles', return_value=True) as reload:
            result = self.run_check(apply=True)
        self.assertTrue(result['reloaded'])
        reload.assert_called_once()
        self.assertEqual(result['profiles'][0]['status'], 'held for owner')
        self.assertEqual(self.profiles(), [
            {'provider': 'codex', 'name': 'Reviewer', 'model': 'gpt-6.2-astra'},
            {'provider': 'claude', 'name': 'Advisor', 'model': 'claude-fable-5-2',
             'thinkingOptionId': 'high', 'extra': {'preserved': True}},
        ])
        self.assertTrue((self.root / result['backup_stamp'] / 'paseo.before').exists())
        rollback = {'changed_files': []}
        with machine_setup.machine_lock(), machine_setup.transaction_lock(self.root):
            machine_setup.rollback(self.root, self.paths, result['backup_stamp'], rollback)
        self.assertEqual(self.profiles()[1]['model'], 'claude-fable-5-1')
        with patch.object(freshness, 'reload_profiles', return_value=True):
            again = self.run_check(apply=True)
        self.assertTrue(again['reloaded'])

    def test_exact_approval_and_failed_reload_restore_original_bytes(self):
        self.catalogs['codex'].append('gpt-6.4-astra')
        self.profiles({'provider': 'codex', 'name': 'Reviewer', 'model': 'gpt-6.2-astra'})
        before = self.paths['paseo'].read_bytes()
        preview = self.run_check()
        row = preview['profiles'][0]
        self.assertEqual(row['price_status'], 'price unknown')
        self.assertEqual(row['status'], 'held for owner')
        with patch.object(freshness, 'reload_profiles', side_effect=[False, True]) as reload:
            result = self.run_check(apply=True, expect_plan=preview['plan_id'], approve_upgrade=[row['candidate']])
        self.assertFalse(result['ok'])
        self.assertFalse(result['reload_required'])
        self.assertEqual(self.paths['paseo'].read_bytes(), before)
        self.assertEqual(reload.call_count, 2)
        with self.assertRaisesRegex(machine_setup.SetupError, 'no longer matches'):
            self.run_check(apply=True, expect_plan=preview['plan_id'], approve_upgrade=[row['candidate']])
        next_preview = self.run_check()
        with patch.object(freshness, 'reload_profiles', return_value=True):
            again = self.run_check(apply=True, expect_plan=next_preview['plan_id'],
                                   approve_upgrade=[row['candidate']])
        self.assertTrue(again['reloaded'])

    def test_explicit_reload_failure_takes_precedence_over_matching_paths(self):
        self.profiles({'provider': 'claude', 'name': 'Advisor', 'model': 'claude-fable-5-1'})
        before = self.paths['paseo'].read_bytes()
        response = {'appliedPaths': [freshness.PROFILE_PATH], 'restartRequiredPaths': [],
                    'overrideControlledPaths': []}
        with patch.object(freshness, 'paseo_json', side_effect=[
            {**response, 'ok': False}, {**response, 'error': 'reload failed'},
        ]):
            result = self.run_check(apply=True)
        self.assertFalse(result['ok'])
        self.assertTrue(result['reload_required'])
        self.assertIn('could not be confirmed', result['error'])
        self.assertEqual(self.paths['paseo'].read_bytes(), before)

    def test_scheduled_apply_respects_existing_reload_approval(self):
        self.profiles({'provider': 'claude', 'name': 'Advisor', 'model': 'claude-fable-5-1'})
        marker = self.paths['paseo'].parent / machine_setup.RELOAD_MARKER_NAME
        marker.write_text('1\n')
        before = self.paths['paseo'].read_bytes()
        with patch.object(freshness, 'reload_profiles') as reload:
            result = self.run_check(apply=True, scheduled_models=True)
        self.assertIn('waiting for approval', result['deferred'])
        self.assertIsNone(result['backup_stamp'])
        self.assertEqual(self.paths['paseo'].read_bytes(), before)
        self.assertEqual(marker.read_text(), '1\n')
        reload.assert_not_called()

    def test_scheduled_apply_defers_when_agents_are_active(self):
        self.profiles({'provider': 'claude', 'name': 'Advisor', 'model': 'claude-fable-5-1'})
        before = self.paths['paseo'].read_bytes()
        with patch.object(freshness, 'busy', side_effect=[False, True]), patch.object(freshness, 'reload_profiles') as reload:
            result = self.run_check(apply=True, scheduled_models=True)
        self.assertTrue(result['ok'])
        self.assertIn('retry', result['deferred'])
        self.assertEqual(self.paths['paseo'].read_bytes(), before)
        reload.assert_not_called()

    def test_missing_provider_does_not_block_the_other_provider(self):
        self.catalogs.pop('codex')
        self.profiles({'provider': 'codex', 'model': 'gpt-6.2-astra'},
                      {'provider': 'claude', 'model': 'claude-fable-5-1'})
        result = self.run_check()
        self.assertEqual(result['unavailable_catalogs'], ['codex'])
        self.assertEqual(result['profiles'][1]['newer'], ['claude-fable-5-2'])

    def test_work_board_owner_wait_is_deduplicated(self):
        repo = self.home / 'example-project'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        self.profiles({'provider': 'codex', 'name': 'Reviewer', 'model': 'gpt-6.2-astra'})
        result = self.run_check()
        options = {'board_repo': str(repo)}
        daemon_home = self.paths['paseo'].parent
        model_schedule.publish(options, result, daemon_home)
        _, _, context = board_store.context(repo)
        directory = board_store.board_directory()
        first = board_store.read_board(directory, context['repository_key'])
        self.assertEqual(len(first['items']), 2)
        host = board_store.origin_host(directory, create=False)
        for item in first['items'].values():
            self.assertEqual(item['status'], 'waiting_on_owner')
            self.assertEqual(item['owner_wait']['for_identity']['kind'], 'owner')
            self.assertEqual(item['activity'][0]['actor_identity'], {'kind': 'agent', 'id': 'agent-kit', 'host': host})
        model_schedule.publish(options, result, daemon_home)
        self.assertEqual(board_store.read_board(directory, context['repository_key']), first)

    def test_schedule_reconciles_then_removes_only_its_own_job(self):
        schedules = [{'id': 'unrelated', 'name': 'operator-schedule'}]
        mutations = []

        def command(home, category, action, *argv):
            self.assertEqual(category, 'schedule')
            if action == 'ls':
                return schedules
            if action == 'inspect':
                return next(row for row in schedules if row['id'] == argv[0])
            mutations.append(action)
            if action == 'create':
                provider, model = argv[argv.index('--provider') + 1].split('/')
                schedules.append({
                    'id': 'managed', 'name': argv[argv.index('--name') + 1],
                    'prompt': argv[-1], 'cadence': {'type': 'cron', 'expression': model_schedule.CRON,
                                                   'timezone': 'UTC'},
                    'status': 'active', 'target': {'type': 'new-agent', 'config': {
                        'provider': provider, 'model': model, 'cwd': argv[argv.index('--cwd') + 1],
                        'modeId': argv[argv.index('--mode') + 1],
                        'archiveOnFinish': True}},
                })
            elif action == 'delete':
                schedules[:] = [row for row in schedules if row['id'] != argv[0]]
            return None

        with (patch.object(model_schedule.command_link, 'installed_launcher', return_value=self.home / 'agent-kit'),
              patch.object(model_schedule.command_link, 'background_python', return_value='/bin/python3'),
              patch.object(model_schedule.shutil, 'which', return_value='/bin/paseo'),
              patch.object(freshness, 'paseo_json', side_effect=command)):
            (self.options.parent / 'setup-completed').write_text('1\n')
            setup_steps = BuiltinSteps(SimpleNamespace(
                guide=SimpleNamespace(home=self.paths['paseo'].parent), runner=None,
                inputs={'providers': [], 'projects': [], 'rollback': False},
            ))
            preview = setup_steps.planners()['model-schedule']()
            self.assertEqual(preview.review['model'], 'gpt-6-luna')
            self.assertEqual(preview.review['mode'], 'full-access')
            self.assertNotIn(str(self.home), json.dumps(preview.review))
            self.assertIn('scheduled', preview.run()['model_schedule'])
            self.assertEqual(schedules[-1]['target']['config']['model'], 'gpt-6-luna')
            self.assertIsNone(model_schedule.reconcile())
            self.options.write_text('[model_freshness]\nweekly = false\n')
            preview = setup_steps.planners()['model-schedule']()
            self.assertEqual(preview.review['effect'], 'remove')
            self.assertIn('removed', preview.run()['model_schedule'])
            self.assertIsNone(model_schedule.reconcile())
        self.assertEqual(mutations, ['create', 'delete'])
        self.assertEqual(schedules, [{'id': 'unrelated', 'name': 'operator-schedule'}])

    def test_scheduler_ignores_cheaper_unavailable_providers_with_cached_catalogs(self):
        self.catalogs['claude'] = ['claude-haiku-4-5']

        for fields in ({'enabled': False}, {'status': 'loading'}, {'status': 'pending', 'available': True}):
            with self.subTest(fields=fields):
                def discovery(home, command, provider=None, *, key):
                    if command == 'ls':
                        return [{'id': 'codex', **fields}, {'id': 'claude', 'status': 'available'}]
                    return self.provider_rows(home, command, provider, key=key)

                with patch.object(machine_setup, 'paseo_rows', side_effect=discovery):
                    self.assertEqual(model_schedule.cheap_model(self.paths['paseo'].parent),
                                     ('claude', 'claude-haiku-4-5'))
