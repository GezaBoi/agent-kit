"""Candidate filters, trusted failure markers, path rules, and holds."""
from datetime import datetime, timezone
import sys
import tempfile
from test_isolation import IsolatedTestCase

from tools.merge_train_candidates import (
    describe_candidate, failure_marker, held, is_single_lane, required_checks_pass,
    reported_failure,
)


HEAD = 'a' * 40
PR = {'number': 7, 'state': 'open', 'draft': False, 'user': {'login': 'Contributor'},
      'head': {'ref': 'queue/sample', 'sha': HEAD}, 'base': {'ref': 'main'},
      'created_at': '2026-01-02T03:04:05Z', 'labels': [{'name': 'merge-train:urgent'}]}


class MergeTrainCandidateTests(IsolatedTestCase):
    def describe(self, pr=PR, prefixes=(), authors=()):
        return describe_candidate(pr, base_branch='main', branch_prefixes=prefixes, authors=authors,
                                  urgent_label='merge-train:urgent', single_lane_label=None)

    def test_prefix_or_author_and_metadata_are_pinned(self):
        candidate = self.describe(prefixes=('queue/',))
        self.assertEqual(candidate.head_sha, HEAD)
        self.assertEqual(candidate.waiting_since, datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
        self.assertTrue(candidate.urgent)
        self.assertIsNotNone(self.describe(authors=('CONTRIBUTOR',)))
        self.assertIsNone(self.describe(prefixes=('other/',), authors=('reviewer',)))

    def test_draft_wrong_base_closed_and_invalid_head_are_excluded(self):
        for change in ({'draft': True}, {'base': {'ref': 'dev'}}, {'state': 'closed'},
                       {'head': {'sha': 'HEAD', 'ref': 'queue/sample'}}):
            self.assertIsNone(self.describe({**PR, **change}, ('queue/',)))

    def test_required_check_is_latest_from_configured_app_and_current_head(self):
        success = {'name': 'verification', 'head_sha': HEAD, 'id': 5,
                   'app': {'id': 11}, 'status': 'completed', 'conclusion': 'success'}
        newer = {**success, 'id': 6, 'conclusion': None, 'status': 'queued'}
        required = {'verification': 11}
        self.assertTrue(required_checks_pass([success], required, HEAD))
        self.assertFalse(required_checks_pass([success, newer], required, HEAD))
        self.assertFalse(required_checks_pass([{**success, 'app': {'id': 12}}], required, HEAD))
        self.assertFalse(required_checks_pass([{**success, 'head_sha': 'b' * 40}], required, HEAD))
        self.assertFalse(required_checks_pass([success], required, HEAD, trusted=lambda *_: False))

    def test_duplicate_check_ids_must_agree_in_both_orders(self):
        success = {'name': 'verification', 'head_sha': HEAD, 'id': 5,
                   'app': {'id': 11, 'slug': 'external-ci'}, 'status': 'completed', 'conclusion': 'success'}
        failure = {**success, 'conclusion': 'failure'}
        required = {'verification': 11}
        self.assertTrue(required_checks_pass([success, dict(success)], required, HEAD))
        self.assertFalse(required_checks_pass([success, failure], required, HEAD))
        self.assertFalse(required_checks_pass([failure, success], required, HEAD))

    def test_shared_actions_app_requires_a_workflow_binding(self):
        success = {'name': 'verification', 'head_sha': HEAD, 'id': 5, 'status': 'completed',
                   'app': {'id': 11, 'slug': 'github-actions'}, 'conclusion': 'success'}
        self.assertFalse(required_checks_pass([success], {'verification': 11}, HEAD))

    def test_report_block_requires_exact_bot_marker_for_current_head(self):
        line = ('<!-- agent-kit-merge-train:v1 {"head":"' + HEAD
                + '","reason":"test-failure","run_id":41,"run_attempt":2} -->')
        self.assertEqual(failure_marker(HEAD, 'test-failure', 41, 2), line)
        bot = {'login': 'github-actions[bot]', 'type': 'Bot'}

        def reported(body, user=bot, attest=lambda *args: args == ('test-failure', 41, 2)):
            return reported_failure([{'user': user, 'body': body}], HEAD, attest=attest)

        self.assertTrue(reported('Result\n\n' + line))
        self.assertFalse(reported(line, attest=lambda *_: False))
        for body in ('> ' + line, line.replace('test-failure', 'unknown'), line + ' ',
                     line.replace(HEAD, 'b' * 40), line.replace('"run_attempt":2', '"run_attempt":0')):
            self.assertFalse(reported(body))
        self.assertFalse(reported(line, {**bot, 'type': 'User'}))

    def test_single_lane_matches_changed_paths(self):
        self.assertTrue(is_single_lane(['docs/intro.md', 'db/migrations/change.sql'], ('db/**',)))
        self.assertFalse(is_single_lane(['docs/intro.md'], ('db/**',)))

    def test_hold_clears_only_with_null_or_a_named_pinned_approval(self):
        with tempfile.TemporaryDirectory() as tree:
            for output, expected in (('{"approver":null}', False), ('{"approver":"REVIEWER"}', False),
                                     ('{"approver":"other"}', True), ('{}', True), ('true', True),
                                     ('{"approver":null,"extra":false}', True)):
                with self.subTest(output=output):
                    command = (sys.executable, '-c', f'print({output!r})')
                    self.assertEqual(held(command, {'head': HEAD}, tree, {'reviewer'}), expected)
