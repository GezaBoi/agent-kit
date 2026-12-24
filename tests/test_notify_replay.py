"""Measure the same synthetic delivery with model polling and durable callbacks."""
import contextlib
import io
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
from test_isolation import IsolatedTestCase
from unittest.mock import patch

from test_pr_watch import HEAD, PASS, PENDING, watch

FIXTURE = Path(__file__).parent / 'fixtures/pr-watch/notify-not-poll.json'


def measure(actions, changes, wait_calls, resumes):
    latency = sorted(actions[key] - at for key, at in changes.items())

    def percentile(p):
        return latency[math.ceil(p * len(latency)) - 1]

    return {'model_wait_status_calls': wait_calls, 'model_resumes': resumes,
            'resumes_per_change': resumes / len(changes),
            'event_to_action_seconds': {'p50': percentile(.50), 'p90': percentile(.90)}}


def polling_baseline(fixture):
    step = fixture['poll_seconds']
    remaining = dict(fixture['pr_changes'])
    actions = dict(fixture['urgent_statuses'])
    waits = 0
    now = 0
    while remaining:
        waits += 1  # The model asks for current status.
        for key, at in list(remaining.items()):
            if at <= now:
                actions[key] = now
                del remaining[key]
        if remaining:
            waits += 1  # The model issues a wait and resumes on its result.
            now += step
    changes = {**fixture['pr_changes'], **fixture['urgent_statuses']}
    resumes = waits + len(fixture['routine_statuses']) + len(fixture['urgent_statuses'])
    return measure(actions, changes, waits, resumes)


def callback_replay(fixture, provider, connector, *, unavailable_threads=False, raw=False):
    pr = fixture['pr_changes']
    clock = [0]
    sends = []
    head_reads = {}
    watcher = f'{provider}-watcher'
    supervisor = 'claude-lead' if provider == 'codex' and connector == 'mixed' else f'{provider}-lead'
    opts = watch.parser().parse_args([
        '--repo', 'owner/repo', '--pr', '7', '--head', HEAD,
        '--interval', str(fixture['poll_seconds']), '--review-wait', '3m',
        '--timeout', fixture.get('timeout', '10m'),
    ])

    def advance(seconds):
        clock[0] += seconds

    def send(args, **_):
        if args[:2] != ['paseo', 'send'] or args[2] != watcher:
            raise AssertionError(args)
        body = args[3]
        if 'CI: PASS' in body:
            category = 'ci'
        elif 'CI: TIMEOUT' in body:
            category = 'timeout'
        elif 'PR is closed.' in body or 'PR is merged.' in body:
            category = 'closed'
        elif 'Codex review: carried from' in body:
            category = 'carried'
        elif 'Codex review: blocked from' in body:
            category = 'blocked'
        elif 'Exact-head Codex verdict supersedes carried review.' in body:
            category = 'superseded'
        elif 'New exact-head reviews:' in body:
            category = 'reviews'
            if connector:
                assert ('Codex review: findings' if connector == 'findings' else 'Codex review: clean') in body
        elif 'Exact-head review threads:' in body:
            category = 'threads'
        elif 'review threads: gh api timed out' in body:
            category = 'degraded'
        else:
            raise AssertionError(body)
        sends.append((category, clock[0]))
        return SimpleNamespace(returncode=0)

    def submitted(*_):
        seen = {'42': 'APPROVED'} if clock[0] >= pr['reviews'] else {}
        return {'reviews': seen}, []

    def codex(*_, **__):
        outcome = 'findings' if connector == 'findings' else 'clean'
        verdict = outcome if connector and clock[0] >= pr['reviews'] else None
        return watch.policy.ReviewEvidence(formal_verdict=verdict)

    def threads(*_):
        if unavailable_threads:
            raise subprocess.TimeoutExpired(['gh', 'api'], 30)
        return {'threads': {'t': clock[0] >= pr['threads']}}

    def ci_checks(_):
        rerun = fixture.get('rerun', [])
        pending = clock[0] < pr['ci'] or (rerun and rerun[0] <= clock[0] < rerun[1])
        return [PENDING if pending else PASS]

    def pr_state(*_):
        head_reads[clock[0]] = head_reads.get(clock[0], 0) + 1
        if clock[0] == fixture.get('verify_timeout_at') and head_reads[clock[0]] == 2:
            raise subprocess.TimeoutExpired(['gh', 'pr', 'view'], 30)
        closed = fixture.get('close', {})
        status = closed['state'] if closed and clock[0] >= closed['time'] else 'OPEN'
        return HEAD, status

    carried = {'carried_from': 'c' * 40, 'original_review_provenance': {'reviewedHeadSha': 'c' * 40}}
    carry_at = fixture.get('old_thread_opens')
    with tempfile.TemporaryDirectory() as directory:
        identifier = 'a' * 32
        with patch.dict(os.environ, {'HEAVY_STATE_DIR': directory}), \
                patch.object(watch, 'get_pr', side_effect=pr_state), \
                patch.object(watch, 'review_config', return_value={'codex_request': 'off'}), \
                patch.object(watch, 'review_root', return_value='/repo' if carry_at else None), \
                patch.object(watch, 'apply_review_policy', side_effect=lambda *args: (args[4], carried, False)), \
                patch.object(watch.policy, 'unresolved', side_effect=lambda *_: clock[0] >= carry_at), \
                patch.object(watch, 'json_cmd', side_effect=ci_checks), \
                patch.object(watch, 'review_arrivals', side_effect=submitted), \
                patch.object(watch.policy, 'review_evidence', side_effect=codex), \
                patch.object(watch, 'thread_state', side_effect=threads), \
                patch.object(watch, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=advance)), \
                patch.object(watch.notifications, 'inspect', return_value={'status': 'idle'}), \
                patch.object(watch.notifications.subprocess, 'run', side_effect=send), \
                contextlib.redirect_stdout(io.StringIO()):
            with watch.events.record(identifier) as (path, _):
                snapshot = {'carryover': carried, 'review_policy': watch.carryover_report(carried, 'carried')} \
                    if fixture.get('prior_carry') else {}
                watch.notifications.save(path, {'id': identifier, 'repo': 'owner/repo', 'pr': 7, 'head': HEAD,
                                                 'pid': os.getpid(), 'events': [], 'snapshot': snapshot, 'log': None,
                                                 'route': [watcher, supervisor, 'parent-at-submit'], 'state': 'watching'})
            if watch.watch_events(opts, identifier):
                raise AssertionError('watcher failed')
            receipt = watch.events.recover(identifier)
            receipts = receipt['events']
            if any(row['delivery'] != 'accepted' for row in receipts):
                raise AssertionError('missing accepted callback')
    urgent = fixture['urgent_statuses']
    if raw:
        return sends, clock[0], receipt['snapshot']
    if unavailable_threads:
        return sends
    actions = {**dict(sends), **urgent}
    if set(actions) != {*pr, *urgent} or len(sends) != len(pr):
        raise AssertionError(f'missing or duplicate callback: {sends}')
    return measure(actions, {**pr, **urgent}, 0, len(sends) + len(urgent))


class NotifyReplayTest(IsolatedTestCase):
    def test_closed_and_merged_pr_stop_without_other_polls(self):
        fixture = {'poll_seconds': 60, 'pr_changes': {'ci': 300, 'reviews': 360, 'threads': 380},
                   'urgent_statuses': {}}
        for state in ('CLOSED', 'MERGED'):
            with self.subTest(state=state):
                sends, duration, snapshot = callback_replay(
                    {**fixture, 'close': {'time': 45, 'state': state}}, 'codex', False, raw=True)
                self.assertEqual((sends, duration, snapshot['pr_state']), ([('closed', 60)], 60, state))

    def test_timeout_is_terminal_and_a_green_rerun_has_its_own_deadline(self):
        fixture = {'poll_seconds': 60, 'pr_changes': {'ci': 300, 'reviews': 1000, 'threads': 1000},
                   'urgent_statuses': {}, 'timeout': '1m'}
        sends, duration, snapshot = callback_replay(fixture, 'codex', False, raw=True)
        self.assertEqual((sends, duration, snapshot['ci']), ([('timeout', 60)], 60, 'timeout'))
        rerun = {**fixture, 'pr_changes': {**fixture['pr_changes'], 'ci': 20},
                 'rerun': [200, 290], 'timeout': '6m'}
        sends, duration, snapshot = callback_replay(rerun, 'codex', False, raw=True)
        self.assertEqual(sends, [('ci', 60), ('ci', 300)])
        self.assertEqual((duration, snapshot['ci']), (480, 'pass'))

    def test_older_thread_blocks_previously_carried_review(self):
        fixture = {'poll_seconds': 60, 'pr_changes': {'ci': 0, 'reviews': 1000, 'threads': 1000},
                   'urgent_statuses': {}, 'old_thread_opens': 119}
        sends, _, snapshot = callback_replay(fixture, 'codex', False, raw=True)
        self.assertEqual(sends, [('ci', 0), ('carried', 0), ('blocked', 120)])
        self.assertIn('Codex review: blocked from', snapshot['review_policy'])
        self.assertFalse(any(snapshot['threads'].values()))

    def test_failed_head_verification_cannot_discard_committed_carryover_state(self):
        fixture = {'poll_seconds': 60, 'pr_changes': {'ci': 0, 'reviews': 60, 'threads': 1000},
                   'urgent_statuses': {}, 'prior_carry': True, 'old_thread_opens': 1000, 'verify_timeout_at': 60}
        sends, _, snapshot = callback_replay(fixture, 'codex', 'findings', raw=True)
        self.assertEqual(sends, [('ci', 0), ('reviews', 120), ('superseded', 120)])
        self.assertIsNone(snapshot['carryover'])
        self.assertIn('Exact-head Codex verdict supersedes', snapshot['review_policy'])

    def test_changed_codex_findings_notify_without_a_new_formal_review(self):
        previous = {'codex': 'findings', 'codex_findings': [['file.py', 'P2']]}
        current = {'codex': 'findings', 'codex_findings': [['file.py', 'P1']]}
        (category, report), = watch.events.changes(previous, current)
        self.assertEqual(category, 'reviews')
        self.assertIn('file.py [P1]', report)
        self.assertEqual(list(watch.events.changes(current, current)), [])

    def test_unavailable_threads_do_not_stop_ci_and_review_delivery(self):
        fixture = {'poll_seconds': 60, 'pr_changes': {'ci': 300, 'reviews': 360, 'threads': 380},
                   'urgent_statuses': {}, 'routine_statuses': []}
        sends = callback_replay(fixture, 'codex', 'mixed', unavailable_threads=True)
        self.assertEqual(sends, [('degraded', 240), ('ci', 300), ('reviews', 360)])

    def test_wait_calls_resumes_and_latency_across_providers(self):
        fixture = json.loads(FIXTURE.read_text())
        baseline = polling_baseline(fixture)
        self.assertEqual(baseline, {'model_wait_status_calls': 9, 'model_resumes': 14, 'resumes_per_change': 2.8,
                                    'event_to_action_seconds': {'p50': 29, 'p90': 40}})
        for mode, provider, connector in [
            ('Claude-only', 'claude', False), ('Codex-only', 'codex', 'codex'), ('mixed', 'codex', 'mixed'),
        ]:
            with self.subTest(mode=mode):
                result = callback_replay(fixture, provider, connector)
                self.assertEqual(result, {'model_wait_status_calls': 0, 'model_resumes': 5, 'resumes_per_change': 1.0,
                                          'event_to_action_seconds': {'p50': 29, 'p90': 40}})
