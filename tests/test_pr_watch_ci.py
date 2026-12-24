"""Replay the #208 cancellation via the normal watcher with a fake gh."""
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


FIXTURE = Path(__file__).parent / 'fixtures/pr-watch/project-a-208.json'
CASE = json.loads(FIXTURE.read_text())
REPO = CASE['repository']
HEAD = CASE['head']
CANCELLED = CASE['cancelled_run']
REPLACEMENT = CASE['replacement_run']
OLD_CHECKS = CASE['cancelled_checks']
NEW_CHECKS = CASE['replacement_checks']
UNRELATED_PASS = {'name': 'External check', 'bucket': 'pass'}

FAKE_GH = '''
import json
import os
from pathlib import Path
import sys

scenario = json.loads(Path(os.environ["CI_SCENARIO"]).read_text())
counter = Path(os.environ["CI_SCENARIO"]).with_name("poll")
poll = int(counter.read_text()) if counter.exists() else -1
args = sys.argv[1:]
base = "repos/" + scenario["repository"] + "/actions"
pr = str(scenario["pr"])
if args[:2] == ["pr", "view"]:
    assert args[:-1] == ["pr", "view", pr, "-R", scenario["repository"], "--json"]
    assert args[-1] in ("headRefOid", "headRefOid,state")
    result = {"headRefOid": scenario["head"], "state": "OPEN"}
elif args[:2] == ["pr", "checks"]:
    expected = ["pr", "checks", pr, "-R", scenario["repository"]]
    projection = "--required" in args and not scenario["required"]
    if scenario["required"] or projection:
        expected.append("--required")
    assert args == expected + ["--json", "name,state,bucket,link,workflow"]
    if not projection:
        poll += 1
        counter.write_text(str(poll))
    snapshot = scenario["polls"][min(poll, len(scenario["polls"]) - 1)]
    result = snapshot["required_checks" if projection else "checks"]
elif args[0] == "api":
    snapshot = scenario["polls"][min(poll, len(scenario["polls"]) - 1)]
    if snapshot.get("api_error"):
        print("Actions run metadata unavailable", file=sys.stderr)
        sys.exit(1)
    active = snapshot["runs"]
    if args[1].startswith(base + "/runs/"):
        assert len(args) == 2
        run_id = int(args[1].rsplit("/", 1)[-1])
        result = next(run for run in active if run["id"] == run_id)
    else:
        workflow_id = int(args[1].split("/workflows/", 1)[1].split("/", 1)[0])
        endpoint = base + f"/workflows/{workflow_id}/runs?head_sha={scenario['head']}&per_page=100"
        assert args == ["api", endpoint, "--paginate", "--slurp"]
        result = [{"workflow_runs": active}]
elif args[:2] == ["run", "view"]:
    assert args[3:] == ["-R", scenario["repository"], "--log-failed"]
    print("Error: fake log for workflow run " + args[2])
    sys.exit(0)
else:
    raise AssertionError(args)

print(json.dumps(result))
if args[:2] == ["pr", "checks"]:
    if any(check["bucket"] in ("fail", "cancel") for check in result):
        sys.exit(1)
    if any(check["bucket"] == "pending" for check in result):
        sys.exit(8)
'''


def poll(checks, replacement=REPLACEMENT, cancelled=CANCELLED):
    return {'checks': checks, 'runs': [replacement, cancelled]}


class SupersededWorkflowTests(IsolatedTestCase):
    def invoke(self, polls, *, required=False):
        args = ['--repo', REPO, '--pr', str(CASE['pr']), '--notify', 'agent',
                '--dry-run', '--no-post', '--review-wait', '0s', '--timeout', '4m']
        if required:
            args.append('--required-only')
        opts = watch.parser().parse_args(args)
        out = io.StringIO()
        clock = [0]

        def sleep(seconds):
            clock[0] += seconds

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gh = root / 'gh'
            gh.write_text('#!' + sys.executable + '\n' + FAKE_GH)
            gh.chmod(0o755)
            scenario = root / 'scenario.json'
            scenario.write_text(json.dumps({**CASE, 'polls': polls, 'required': required}))
            env = {'PATH': directory + os.pathsep + os.environ['PATH'], 'GH_HOST': 'github.com',
                   'CI_SCENARIO': str(scenario)}
            fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
            with patch.dict(os.environ, env), patch.object(watch.machine, 'project_overlay', return_value={}), \
                    patch.object(watch, 'time', fake_time), contextlib.redirect_stdout(out):
                self.assertEqual(watch.watch(opts, None), 0)
            count = int((root / 'poll').read_text()) + 1
        return out.getvalue(), count

    def test_optional_review_run_requires_proof_of_green_pr_workflow(self):
        refresh = {**CANCELLED, 'event': 'pull_request_review', 'workflow_id': 7002}
        cancelled = {**OLD_CHECKS[0], 'name': 'Review metadata refresh'}
        failed = {**cancelled, 'bucket': 'fail', 'state': 'FAILURE'}
        for label, check, run, qa, required, expected in (
            ('optional', cancelled, refresh, REPLACEMENT, NEW_CHECKS, 'pass'),
            ('required', cancelled, refresh, REPLACEMENT, NEW_CHECKS + [cancelled], 'cancelled'),
            ('no protection proof', cancelled, refresh, REPLACEMENT, [], 'cancelled'),
            ('wrong QA head', cancelled, refresh, {**REPLACEMENT, 'head_sha': 'a' * 40}, NEW_CHECKS, 'cancelled'),
            ('failed refresh', failed, {**refresh, 'conclusion': 'failure'}, REPLACEMENT, NEW_CHECKS, 'fail'),
            ('failed job in cancelled run', failed, refresh, REPLACEMENT, NEW_CHECKS, 'fail'),
        ):
            with self.subTest(case=label):
                sample = poll([check, *NEW_CHECKS], qa, refresh)
                report, _ = self.invoke([{**sample, 'required_checks': required}])
                self.assertIn(f'Overall: {expected}', report)

    def test_optional_cancelled_review_with_green_required_push(self):
        refresh = {**CANCELLED, 'event': 'pull_request_review', 'workflow_id': 7002}
        cancelled = {**OLD_CHECKS[0], 'name': 'Review metadata refresh'}
        push = {**REPLACEMENT, 'event': 'push'}
        for label, fields, status in (
            ('unassociated push', {}, 'pass'),
            ('associated push', {'pull_requests': [{'number': CASE['pr']}]}, 'pass'),
            ('other PR', {'pull_requests': [{'number': 207}]}, 'cancelled'),
            ('other head', {'head_sha': 'a' * 40}, 'cancelled'),
        ):
            with self.subTest(case=label):
                sample = poll([cancelled, *NEW_CHECKS], {**push, **fields}, refresh)
                report, _ = self.invoke([{**sample, 'required_checks': NEW_CHECKS}])
                self.assertIn(f'Overall: {status}', report)
                self.assertIn('Cancelled check: Review metadata refresh', report)
                self.assertNotIn('Failing check:', report)

    def test_cancellation_only_is_distinct_from_failure_and_success(self):
        cancelled = OLD_CHECKS[0]
        report, _ = self.invoke([poll([cancelled], cancelled=CANCELLED,
                                      replacement={**REPLACEMENT, 'head_sha': 'a' * 40})])
        self.assertIn('Overall: cancelled', report)
        self.assertIn('Cancelled check: ' + cancelled['name'], report)
        self.assertNotIn('Failing check:', report)
        self.assertNotIn('fake log', report)

    def test_waits_for_same_head_replacement_after_old_rows_disappear(self):
        queued = {**REPLACEMENT, 'status': 'queued', 'conclusion': None}
        running = {**queued, 'status': 'in_progress'}
        report, count = self.invoke([
            poll(OLD_CHECKS + [UNRELATED_PASS], queued),
            poll([UNRELATED_PASS], running),
            poll(NEW_CHECKS + [UNRELATED_PASS], running),
            poll(NEW_CHECKS + [UNRELATED_PASS]),
        ])
        self.assertEqual(count, 5, report)
        self.assertIn('cancelled run 8001 superseded by 8002', report)
        self.assertIn('Overall: pass', report)
        self.assertNotIn('Failing check:', report)

    def test_detached_restart_keeps_waiting_for_a_queued_replacement(self):
        queued = {**REPLACEMENT, 'status': 'queued', 'conclusion': None}
        polls = [poll(OLD_CHECKS + [UNRELATED_PASS], queued), poll([UNRELATED_PASS], queued),
                 poll(NEW_CHECKS + [UNRELATED_PASS]), poll(NEW_CHECKS + [UNRELATED_PASS])]
        args = ['--repo', REPO, '--pr', str(CASE['pr']), '--review-wait', '0s', '--timeout', '4m']
        opts = watch.parser().parse_args(args)
        watch_id = 'e' * 32
        out = io.StringIO()
        clock = [0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gh = root / 'gh'
            gh.write_text('#!' + sys.executable + '\n' + FAKE_GH)
            gh.chmod(0o755)
            scenario = root / 'scenario.json'
            scenario.write_text(json.dumps({**CASE, 'polls': polls, 'required': False}))
            env = {'PATH': directory + os.pathsep + os.environ['PATH'], 'GH_HOST': 'github.com',
                   'CI_SCENARIO': str(scenario), 'HEAVY_STATE_DIR': str(root / 'outbox')}
            with patch.dict(os.environ, env), patch.object(watch.machine, 'project_overlay', return_value={}), \
                    patch.object(watch, 'review_arrivals', return_value=({'reviews': {}}, [])), \
                    patch.object(watch.policy, 'review_evidence', return_value=watch.policy.ReviewEvidence()), \
                    patch.object(watch, 'thread_state', return_value={'threads': {}}), \
                    patch.object(watch.events, 'drain'), contextlib.redirect_stdout(out):
                with watch.events.record(watch_id) as (path, _):
                    watch.notifications.save(path, {'id': watch_id, 'repo': REPO, 'pr': CASE['pr'], 'head': HEAD,
                                                    'pid': os.getpid(), 'events': [], 'snapshot': {}, 'state': 'watching'})
                crashed = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: sys.exit(1))
                with patch.object(watch, 'time', crashed), self.assertRaises(SystemExit):
                    watch.watch_events(opts, watch_id)
                pending = watch.events.recover(watch_id)
                self.assertEqual(pending['snapshot']['ci'], 'pending')
                self.assertEqual(pending['snapshot']['check_tracking']['superseded'],
                                 {str(CANCELLED['id']): REPLACEMENT['id']})
                clock[0] = 60
                restarted = SimpleNamespace(monotonic=lambda: clock[0],
                                            sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
                with patch.object(watch, 'time', restarted):
                    self.assertEqual(watch.watch_events(opts, watch_id), 0)
                result = watch.events.recover(watch_id)
                self.assertEqual([row['kind'] for row in result['events']], ['ci'])
                self.assertEqual(result['snapshot']['ci'], 'pass')
                self.assertEqual(int((root / 'poll').read_text()), 3)

    def test_optional_refresh_needs_same_head_evidence_for_every_required_workflow(self):
        refresh = {**CANCELLED, 'event': 'pull_request_review', 'workflow_id': 7002}
        cancelled = {**OLD_CHECKS[0], 'name': 'Review metadata refresh'}
        metadata = {**REPLACEMENT, 'id': 8003, 'workflow_id': 7003}
        metadata_check = {**NEW_CHECKS[0], 'name': 'PR metadata',
                          'link': NEW_CHECKS[0]['link'].replace('/8002/', '/8003/')}
        for head, expected in ((HEAD, 'pass'), ('b' * 40, 'cancelled')):
            with self.subTest(head=head):
                required = [metadata_check, *NEW_CHECKS]
                report, _ = self.invoke([{'checks': [cancelled, *required], 'required_checks': required,
                                          'runs': [metadata, {**REPLACEMENT, 'head_sha': head}, refresh]}])
                self.assertIn(f'Overall: {expected}', report)

    def test_optional_cancelled_replacement_clears_after_required_ci_passes(self):
        first = {**CANCELLED, 'event': 'pull_request_review', 'workflow_id': 7002}
        second = {**first, 'id': 8003, 'run_number': 56, 'status': 'queued', 'conclusion': None}
        refresh = {**OLD_CHECKS[0], 'name': 'Review metadata refresh'}
        refreshed = {**refresh, 'link': refresh['link'].replace('/8001/', '/8003/')}
        pending_qa = {**NEW_CHECKS[0], 'state': 'IN_PROGRESS', 'bucket': 'pending'}
        polls = [
            {'checks': [refresh, pending_qa], 'required_checks': [pending_qa], 'runs': [first, second]},
            {'checks': [refreshed, *NEW_CHECKS], 'required_checks': NEW_CHECKS,
             'runs': [REPLACEMENT, {**second, 'status': 'completed', 'conclusion': 'cancelled'}]},
        ]
        report, count = self.invoke(polls)
        self.assertIn('cancelled run 8001 superseded by 8003', report)
        self.assertIn('Overall: pass', report)
        self.assertEqual(count, 2, report)

    def test_required_projection_can_contain_only_failed_summary_from_cancelled_run(self):
        report, count = self.invoke([poll(OLD_CHECKS[1:] + NEW_CHECKS)], required=True)
        self.assertEqual(count, 2, report)
        self.assertIn('Overall: pass', report)
        self.assertNotIn('Failing check:', report)

    def test_unrelated_or_older_run_does_not_replace_cancelled_run(self):
        for field, value in (('head_sha', 'a' * 40), ('workflow_id', 1),
                             ('run_number', 54), ('pull_requests', [{'number': 207}])):
            with self.subTest(field=field):
                report, count = self.invoke([poll(OLD_CHECKS, {**REPLACEMENT, field: value})])
                self.assertEqual(count, 1, report)
                self.assertIn('Overall: fail', report)
                self.assertIn('Failing check: QA Summary', report)

    def test_genuine_failure_is_not_replaced(self):
        failure = {**CANCELLED, 'conclusion': 'failure'}
        report, count = self.invoke([poll(OLD_CHECKS[1:] + NEW_CHECKS, cancelled=failure)])
        self.assertEqual(count, 1, report)
        self.assertIn('Overall: fail', report)
        self.assertIn('Failing check: QA Summary', report)

    def test_replacement_job_failure_is_reported_without_old_job_failures(self):
        current = {**REPLACEMENT, 'conclusion': 'failure'}
        failed = {**NEW_CHECKS[0], 'bucket': 'fail', 'state': 'FAILURE'}
        report, count = self.invoke([poll(OLD_CHECKS + [failed], replacement=current)])
        self.assertEqual(count, 1, report)
        self.assertIn('Overall: fail', report)
        self.assertIn('Failing check: QA Summary', report)
        final_report = report[report.index('PR watch:'):]
        self.assertNotIn(str(CANCELLED['id']), final_report)
        self.assertIn(str(REPLACEMENT['id']), final_report)

    def test_completion_rereads_selected_checks_before_passing(self):
        complete = {**REPLACEMENT, 'conclusion': 'failure'}
        early_pass = {**NEW_CHECKS[0], 'name': 'PR Metadata'}
        late_failure = {**NEW_CHECKS[0], 'bucket': 'fail', 'state': 'FAILURE'}
        for required in (False, True):
            with self.subTest(required=required):
                report, count = self.invoke([
                    poll(OLD_CHECKS + [early_pass], replacement=complete),
                    poll([early_pass, late_failure], replacement=complete),
                ], required=required)
                self.assertEqual(count, 2, report)
                self.assertIn('Overall: fail', report)
                self.assertIn('Failing check: QA Summary', report)

    def test_completed_replacement_waits_for_projected_checks(self):
        report, count = self.invoke([poll(OLD_CHECKS + [UNRELATED_PASS]), poll([UNRELATED_PASS])])
        self.assertEqual(count, 5, report)
        self.assertIn('Overall: timeout', report)
        self.assertNotIn('Failing check:', report)

    def test_external_failure_still_fails_fast(self):
        link = OLD_CHECKS[0]['link'].replace('github.com', 'checks.example.test')
        failure = {'name': 'External check', 'bucket': 'fail', 'link': link}
        report, count = self.invoke([poll(OLD_CHECKS + [failure])])
        self.assertEqual(count, 1, report)
        self.assertIn('Overall: fail', report)
        self.assertIn('Failing check: External check', report)
        self.assertIn('Remaining checks were not awaited: QA Gates replacement run', report)

    def test_external_failure_still_fails_fast_when_actions_metadata_unavailable(self):
        failure = {'name': 'External check', 'bucket': 'fail', 'link': 'https://checks.example.test/1'}
        unavailable = {**poll(OLD_CHECKS + [failure]), 'api_error': True}
        report, count = self.invoke([unavailable])
        self.assertEqual(count, 1, report)
        self.assertIn('Overall: fail', report)
        self.assertIn('Failing check: External check', report)
        self.assertNotIn('Failing check: QA Summary', report)
