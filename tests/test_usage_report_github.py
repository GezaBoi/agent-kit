import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from test_isolation import IsolatedTestCase
from unittest.mock import patch

from tools.usage_report import merged_pr_counts


class GitHubMergeCountTests(IsolatedTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(directory)
        (root / '.git').mkdir()
        self.roots = {str(root): 'sample'}
        self.start = dt.date(2026, 10, 19)
        self.end = dt.date(2026, 10, 25)
        self.addCleanup(time.tzset)
        self.enterContext(patch.dict(os.environ, TZ='Europe/Paris'))
        time.tzset()
        self.merges = []
        self.incomplete = False
        self.available = True
        self.enterContext(patch('tools.usage_report.subprocess.run', side_effect=self.run_command))

    def run_command(self, command, **kwargs):
        if command[:3] == ['gh', 'api', 'rate_limit']:
            return subprocess.CompletedProcess(command, 0, '5000')
        if command[0] == 'git':
            return subprocess.CompletedProcess(command, 0, 'https://github.com/example/sample.git')
        if not self.available:
            return subprocess.CompletedProcess(command, 1, '')
        if command[:3] == ['gh', 'pr', 'list']:
            # The baseline searches only from the start date and fetches newest results first.
            search = command[command.index('--search') + 1]
            start = search.removeprefix('merged:>=')
            limit = int(command[command.index('--limit') + 1])
            matches = sorted((at for at in self.merges if at[:10] >= start), reverse=True)[:limit]
            return subprocess.CompletedProcess(command, 0, json.dumps([{'mergedAt': at} for at in matches]))

        self.assertEqual(command[:3], ['gh', 'api', 'search/issues'])
        query = next(arg.removeprefix('q=') for arg in command if arg.startswith('q='))
        self.assertIn('repo:example/sample', query.split())
        self.assertIn('is:pr', query.split())
        self.assertIn('is:merged', query.split())
        window = next(arg.removeprefix('merged:') for arg in query.split() if arg.startswith('merged:'))
        start, end = map(dt.datetime.fromisoformat, window.split('..'))
        self.search_window = (start, end)
        count = sum(start <= dt.datetime.fromisoformat(at) <= end for at in self.merges)
        return subprocess.CompletedProcess(command, 0, json.dumps({
            'total_count': count, 'incomplete_results': self.incomplete, 'items': [],
        }))

    def test_historical_merges_are_bounded_before_the_result_limit(self):
        self.merges = [
            '2026-10-18T21:59:59Z',  # Before local Monday
            '2026-10-18T22:00:00Z',  # Local Monday midnight
            '2026-10-25T22:59:59Z',  # Last second after the DST fallback
            '2026-10-25T23:00:00Z',  # Next local Monday midnight
            *['2026-11-02T12:00:00Z'] * 1000,
        ]
        self.assertEqual(merged_pr_counts(self.roots, self.start, self.end), {'sample': 2})
        self.assertEqual(self.search_window, (
            dt.datetime(2026, 10, 18, 22, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 10, 25, 22, 59, 59, tzinfo=dt.timezone.utc),
        ))

    def test_github_merge_count_uses_total_beyond_listing_cap(self):
        self.merges = ['2026-10-22T12:00:00Z'] * 1001
        self.assertEqual(merged_pr_counts(self.roots, self.start, self.end), {'sample': 1001})

    def test_incomplete_or_failed_github_search_is_unavailable(self):
        self.incomplete = True
        self.merges = ['2026-10-22T12:00:00Z']
        for self.available in (True, False):
            with self.subTest(api_success=self.available):
                self.assertEqual(merged_pr_counts(self.roots, self.start, self.end), {})

    def test_empty_successful_github_search_is_zero(self):
        self.assertEqual(merged_pr_counts(self.roots, self.start, self.end), {'sample': 0})
