"""Pinned approval and trusted predicate regressions."""
from datetime import timezone
import sys
import tempfile
from test_isolation import IsolatedTestCase

from tools.merge_train_approval import parse_utc, pinned_approvers, approval_allowed


HEAD = 'a' * 40
OLD = 'b' * 40


def review(login, state, sequence, commit=HEAD):
    return {'user': {'login': login}, 'state': state, 'commit_id': commit,
            'submitted_at': f'2026-01-02T03:04:{sequence:02d}Z', 'id': sequence}


class MergeTrainApprovalTests(IsolatedTestCase):
    def approvers(self, *reviews):
        return pinned_approvers(reviews, head=HEAD, author='Author',
                                allowed={'REVIEWER', 'second', 'author'})

    def test_exact_head_and_no_self_approval(self):
        self.assertEqual(self.approvers(
            review('author', 'APPROVED', 1),
            review('unknown', 'APPROVED', 2),
            review('reviewer', 'APPROVED', 3, OLD),
        ), frozenset())

    def test_only_latest_effective_review_counts(self):
        self.assertEqual(self.approvers(
            review('reviewer', 'APPROVED', 1),
            review('Reviewer', 'CHANGES_REQUESTED', 2),
            review('Reviewer', 'APPROVED', 3),
            review('Reviewer', 'COMMENTED', 4),
            review('Reviewer', 'APPROVED', 5, OLD),
        ), frozenset())

    def test_authorized_changes_request_vetoes_another_approval(self):
        self.assertEqual(self.approvers(
            review('reviewer', 'APPROVED', 1),
            review('Second', 'CHANGES_REQUESTED', 2),
        ), frozenset())

    def test_dismissal_revokes_and_comment_preserves_approval(self):
        self.assertEqual(self.approvers(
            review('SECOND', 'APPROVED', 3),
            review('reviewer', 'APPROVED', 1),
            review('REVIEWER', 'DISMISSED', 2),
            review('SECOND', 'COMMENTED', 4),
        ), {'second'})

    def test_duplicate_review_ids_must_agree_in_both_orders(self):
        approval = review('reviewer', 'APPROVED', 1)
        self.assertEqual(self.approvers(approval, dict(approval)), {'reviewer'})
        for conflict in ({**approval, 'state': 'DISMISSED'}, {**approval, 'commit_id': OLD}):
            for pair in ((approval, conflict), (conflict, approval)):
                with self.subTest(pair=pair):
                    self.assertEqual(self.approvers(*pair), frozenset())

    def test_invalid_effective_metadata_denies(self):
        invalid = review('second', 'CHANGES_REQUESTED', 2)
        invalid.pop('submitted_at')
        self.assertEqual(self.approvers(review('reviewer', 'APPROVED', 1), invalid), frozenset())

    def test_hook_requires_strict_true_and_receives_safe_stdin(self):
        check = (
            'import json, os, sys; '
            'print(json.dumps(json.load(sys.stdin)["head"] == "a"*40 '
            'and "GH_TOKEN" not in os.environ and "GITHUB_ENV" not in os.environ))'
        )
        with tempfile.TemporaryDirectory() as tree:
            self.assertTrue(approval_allowed((sys.executable, '-c', check), {'head': HEAD}, tree))
            for code in ('print("1")', 'print("false")', 'print("true"); raise SystemExit(1)',
                         'print(" "*10000 + "true")'):
                with self.subTest(code=code):
                    self.assertFalse(approval_allowed((sys.executable, '-c', code), {}, tree))

    def test_timestamp_requires_timezone(self):
        self.assertEqual(parse_utc('2026-01-02T04:04:00+01:00').tzinfo, timezone.utc)
        with self.assertRaises(ValueError):
            parse_utc('2026-01-02T04:04:00')
