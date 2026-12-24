"""Replay reduced GitHub payloads with fake gh and advance the watcher clock."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from test_isolation import IsolatedTestCase
from unittest.mock import patch

from test_pr_watch import watch

FIXTURES = Path(__file__).parent / 'fixtures/pr-watch'
LOGIN = 'chatgpt-codex-connector[bot]'


class ReviewRegressionTests(IsolatedTestCase):
    def setUp(self):
        self.case = json.loads((FIXTURES / 'project-a-205.json').read_text())
        self.case['review_wait'] = '1s'

    def invoke(self, case):
        opts = watch.parser().parse_args([
            '--repo', case['repo'], '--pr', str(case['pr']), '--notify', 'agent',
            '--review-wait', case['review_wait'], '--interval', '1800', '--dry-run', '--no-post',
        ])
        clock = [0]
        log = io.StringIO()

        def advance(seconds):
            clock[0] += seconds

        with tempfile.TemporaryDirectory() as directory:
            gh = Path(directory) / 'gh'
            gh.write_text('#!' + sys.executable + '\n' + '''
import json, os, sys
case = json.loads(os.environ['PR_WATCH_REVIEW_CASE'])
args = sys.argv[1:]
if args[:2] == ['pr', 'view']:
    value = {'headRefOid': case['head']}
elif args[:2] == ['pr', 'checks']:
    value = [{'name': 'CI', 'bucket': 'pass'}]
elif args[0] == 'api' and '-X' not in args:
    base = f"repos/{case['repo']}"
    number = case['pr']
    endpoint = args[1]
    if endpoint == f'{base}/pulls/{number}/reviews':
        value = [[], case.get('reviews', [])]
    elif endpoint == f'{base}/pulls/{number}/comments':
        value = [case.get('inline', [])]
    elif endpoint == f'{base}/issues/{number}/comments':
        value = [[], case.get('conversation', [])]
    elif endpoint == f'{base}/commits/' + case['head']:
        value = {'commit': {'committer': {'date': '2026-12-01T00:00:00Z'}}}
    else:
        sys.exit(2)
else:
    sys.exit(2)
print(json.dumps(value))
''')
            gh.chmod(0o755)
            env = {'PATH': directory + os.pathsep + os.environ['PATH'],
                   'PR_WATCH_REVIEW_CASE': json.dumps(case)}
            fake_clock = SimpleNamespace(monotonic=lambda: clock[0], sleep=advance)
            with patch.dict(os.environ, env), contextlib.redirect_stdout(log), \
                 patch.object(watch.machine, 'project_overlay', return_value={}), \
                 patch.object(watch, 'time', fake_clock):
                self.assertEqual(watch.watch(opts, None), 0)
        return log.getvalue().split('PR watch: ', 1)[1], clock[0]

    def marker(self, *, status='completed', sha=None, **flags):
        data = {'code_review': {'commit_sha': sha or self.case['head'], 'status': status, **flags}}
        return '<!-- codex-review-state:v1 ' + json.dumps(data) + ' -->'

    def test_project_a_205_exact_head_conversation_explicit_false(self):
        report, elapsed = self.invoke(self.case)
        self.assertIn('Codex review: completed — no findings', report)
        self.assertEqual(elapsed, 0)

    def test_app_three_missing_review_windows_keep_ci_green(self):
        cases = json.loads((FIXTURES / 'app-review-timeouts.json').read_text())
        for case in cases:
            with self.subTest(pr=case['pr']):
                report, elapsed = self.invoke(case)
                self.assertIn('Overall: review timeout\nCI: pass', report)
                self.assertIn('Codex review: window expired after 30m', report)
                self.assertIn('missing an exact-head Codex review', report)
                self.assertEqual(elapsed, 1800)

    def test_unscoped_conversation_and_stale_marker_do_not_finish_review(self):
        comment = self.case['conversation'][0]
        comment['body'] = self.marker(sha='a' * 40, has_any_findings=False,
                                      has_unresolved_findings=False)
        report, elapsed = self.invoke(self.case)
        self.assertIn('missing an exact-head Codex review', report)
        self.assertEqual(elapsed, 1)

    def test_invalid_finding_flags_remain_unknown(self):
        for any_findings, unresolved in ((None, False), ('false', False), (0, False),
                                         (False, None), (False, True)):
            with self.subTest(any_findings=any_findings, unresolved=unresolved):
                self.case['conversation'][0]['body'] = self.marker(
                    has_any_findings=any_findings, has_unresolved_findings=unresolved)
                report, elapsed = self.invoke(self.case)
                self.assertIn('missing a valid findings verdict', report)
                self.assertEqual(elapsed, 1)

    def test_formal_review_uses_commit_and_explicit_github_state(self):
        for state, expected in (('APPROVED', 'no findings'), ('CHANGES_REQUESTED', 'findings reported')):
            with self.subTest(state=state):
                self.case['conversation'] = []
                self.case['reviews'] = [
                    {'user': {'login': LOGIN}, 'commit_id': self.case['head'], 'state': state}
                ]
                report, elapsed = self.invoke(self.case)
                self.assertIn('Codex review: completed — ' + expected, report)
                self.assertEqual(elapsed, 0)

    def test_recently_edited_marker_controls_current_state(self):
        item = self.case['conversation'][0]
        self.case['conversation'].insert(0, {
            **item, 'id': item['id'] + 10, 'updated_at': '2026-12-12T16:31:00Z',
            'body': self.marker(status='running'),
        })
        report, elapsed = self.invoke(self.case)
        self.assertIn('still running', report)
        self.assertIn('missing completion', report)
        self.assertEqual(elapsed, 1)

    def test_exact_head_inline_finding_is_preserved_when_marker_disagrees(self):
        self.case['inline'] = [{
            'user': {'login': LOGIN}, 'commit_id': self.case['head'],
            'path': 'example.py',
            'body': '**<sub><sub>![P1 Badge](https://example.test/p1)</sub></sub> Finding**',
        }]
        report, elapsed = self.invoke(self.case)
        self.assertIn('Codex review: completed — findings reported', report)
        self.assertIn('example.py [priority: P1]', report)
        self.assertEqual(elapsed, 0)

    def test_spoofed_author_and_pending_review_do_not_prove_a_verdict(self):
        self.case['conversation'][0]['user']['login'] = 'someone-codex'
        self.case['reviews'] = [{
            'user': {'login': LOGIN}, 'commit_id': self.case['head'], 'state': 'PENDING',
        }]
        report, elapsed = self.invoke(self.case)
        self.assertIn('missing an exact-head Codex review', report)
        self.assertEqual(elapsed, 1)

    def test_known_failed_review_is_distinct_from_expired_window(self):
        self.case['conversation'][0]['body'] = self.marker(status='failed')
        report, elapsed = self.invoke(self.case)
        self.assertIn('Codex review: failed', report)
        self.assertNotIn('window expired', report)
        self.assertEqual(elapsed, 0)
