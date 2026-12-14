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
import unittest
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


def callback_replay(fixture, provider, connector, *, unavailable_threads=False):
    pr = fixture['pr_changes']
    clock = [0]
    sends = []
    watcher = f'{provider}-watcher'
    supervisor = 'claude-lead' if provider == 'codex' and connector == 'mixed' else f'{provider}-lead'
    opts = watch.parser().parse_args([
        '--repo', 'owner/repo', '--pr', '7', '--head', HEAD,
        '--interval', str(fixture['poll_seconds']), '--review-wait', '3m',
    ])

    def advance(seconds):
        clock[0] += seconds

    def send(args, **_):
        if args[:2] != ['paseo', 'send'] or args[2] != watcher:
            raise AssertionError(args)
        body = args[3]
        if 'CI: PASS' in body:
            category = 'ci'
        elif 'New exact-head reviews:' in body:
            category = 'reviews'
            if connector:
                assert 'Codex review: clean' in body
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
        verdict = 'clean' if connector and clock[0] >= pr['reviews'] else None
        return watch.policy.ReviewEvidence(formal_verdict=verdict)

    def threads(*_):
        if unavailable_threads:
            raise subprocess.TimeoutExpired(['gh', 'api'], 30)
        return {'threads': {'t': clock[0] >= pr['threads']}}

    with tempfile.TemporaryDirectory() as directory:
        identifier = 'a' * 32
        with patch.dict(os.environ, {'HEAVY_STATE_DIR': directory}), \
                patch.object(watch, 'get_head', return_value=HEAD), \
                patch.object(watch, 'review_config', return_value={'codex_request': 'off'}), \
                patch.object(watch, 'json_cmd', side_effect=lambda _: [PASS if clock[0] >= pr['ci'] else PENDING]), \
                patch.object(watch, 'review_arrivals', side_effect=submitted), \
                patch.object(watch.policy, 'review_evidence', side_effect=codex), \
                patch.object(watch, 'thread_state', side_effect=threads), \
                patch.object(watch, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=advance)), \
                patch.object(watch.notifications, 'inspect', return_value={'status': 'idle'}), \
                patch.object(watch.notifications.subprocess, 'run', side_effect=send), \
                contextlib.redirect_stdout(io.StringIO()):
            with watch.events.record(identifier) as (path, _):
                watch.notifications.save(path, {'id': identifier, 'repo': 'owner/repo', 'pr': 7, 'head': HEAD,
                                                 'pid': os.getpid(), 'events': [], 'snapshot': {}, 'log': None,
                                                 'route': [watcher, supervisor, 'parent-at-submit'], 'state': 'watching'})
            if watch.watch_events(opts, identifier):
                raise AssertionError('watcher failed')
            receipts = watch.events.recover(identifier)['events']
            if any(row['delivery'] != 'accepted' for row in receipts):
                raise AssertionError('missing accepted callback')
    urgent = fixture['urgent_statuses']
    if unavailable_threads:
        return sends
    actions = {**dict(sends), **urgent}
    if set(actions) != {*pr, *urgent} or len(sends) != len(pr):
        raise AssertionError(f'missing or duplicate callback: {sends}')
    return measure(actions, {**pr, **urgent}, 0, len(sends) + len(urgent))


class NotifyReplayTest(unittest.TestCase):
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
