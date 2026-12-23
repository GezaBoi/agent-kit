"""PR watch callbacks through the provider-neutral CLI and durable outbox."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest

from test_isolation import IsolatedTestCase
from unittest.mock import patch

from test_pr_watch import watch

TOOL = Path(__file__).resolve().parents[1] / 'tools/pr-watch'
HEAD = 'a' * 40
OTHER = 'b' * 40

FAKE_GH = '''
import json, os, sys
args = sys.argv[1:]
head = 'a' * 40
other = 'b' * 40
if args[:2] == ['pr', 'view']:
    result = {'headRefOid': head, 'state': os.environ.get('PR_STATE', 'OPEN')}
elif args[:2] == ['pr', 'checks']:
    result = [{'name': 'CI', 'bucket': os.environ.get('CI_BUCKET', 'pass')}]
elif args == ['api', 'repos/owner/repo/actions/workflows?per_page=100', '--paginate', '--slurp']:
    result = [{'total_count': 2, 'workflows': [{'id': 42, 'name': 'QA Gates'}, {'id': 43, 'name': 'Release'}]}]
elif args[0] == 'api' and args[1].startswith('repos/owner/repo/actions/workflows/'):
    assert args[1] in {f'repos/owner/repo/actions/workflows/{workflow}/runs?per_page=100&exclude_pull_requests=true'
                       for workflow in (42, 43)}
    assert args[2:] == ['--paginate', '--slurp']
    result = [{'total_count': 0, 'workflow_runs': []}]
    if os.environ.get('RELEASE_BUSY') and '/43/runs?' in args[1]:
        result = [{'total_count': 1, 'workflow_runs': [
            {'id': 64, 'status': 'in_progress', 'head_branch': 'other-branch'}]}]
elif args[:2] == ['api', 'graphql']:
    result = [{'data': {'repository': {'pullRequest': {'reviewThreads': {'nodes': [
        {'id': 'right', 'isResolved': True, 'comments': {'nodes': [{'originalCommit': {'oid': head}}]}},
        {'id': 'wrong', 'isResolved': True, 'comments': {'nodes': [{'originalCommit': {'oid': other}}]}},
    ]}}}}}]
elif args[0] == 'api':
    result = [[]]
    if args[1].endswith('/reviews'):
        result = [[
            {'id': 42, 'commit_id': head, 'state': 'APPROVED', 'submitted_at': '2026-01-01T00:00:00Z'},
            {'id': 43, 'commit_id': other, 'state': 'APPROVED', 'submitted_at': '2026-01-01T00:00:00Z'},
        ]]
    if args[1].endswith('/issues/7/comments') and os.environ.get('REVIEW_CONNECTOR'):
        body = '<!-- codex-review-state:v1 ' + json.dumps({'code_review': {
            'commit_sha': head, 'status': 'completed', 'has_any_findings': False,
            'has_unresolved_findings': False,
        }}) + ' -->'
        result = [[{'body': body, 'user': {'login': 'chatgpt-codex-connector[bot]'}}]]
else:
    raise AssertionError(args)
print(json.dumps(result))
'''

FAKE_PASEO = '''
import json, os, sys
args = sys.argv[1:]
if args[0] == 'inspect':
    print(json.dumps({'id': args[1], 'status': 'idle'}))
elif args[0] == 'send':
    with open(os.environ['SEND_LOG'], 'a') as log:
        print(json.dumps([*args[1:3], os.environ.get('PASEO_AGENT_ID'), args[3:]]), file=log)
else:
    raise AssertionError(args)
'''


class EventWatchTests(IsolatedTestCase):
    def setup_fixture(self, directory, caller, provider, connector):
        root = Path(directory)
        for name, body in [('gh', FAKE_GH), ('paseo', FAKE_PASEO)]:
            file = root / name
            file.write_text('#!' + sys.executable + '\n' + body)
            file.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if k not in ('PASEO_AGENT_ID', 'CLAUDE_SESSION_ID', 'CODEX_SESSION_ID', 'CODEX_THREAD_ID')}
        env.update(PATH=f'{root}{os.pathsep}{os.environ["PATH"]}', PASEO_HOME=str(root / 'paseo-home'),
                   HEAVY_STATE_DIR=str(root / 'outbox'), PR_WATCH_LOG_DIR=str(root / 'logs'),
                   SEND_LOG=str(root / 'sends'))
        if provider == 'paseo':
            env['PASEO_AGENT_ID'] = caller
        else:
            native = 'provider-session'
            agents = Path(env['PASEO_HOME']) / 'agents' / provider
            agents.mkdir(parents=True)
            (agents / f'{caller}.json').write_text(json.dumps({
                'id': caller, 'provider': provider, 'persistence': {'sessionId': native},
            }))
            env['CODEX_THREAD_ID' if provider == 'codex' else 'CLAUDE_SESSION_ID'] = native
        if connector:
            env['REVIEW_CONNECTOR'] = '1'
        return env

    def cli(self, env, *args):
        return subprocess.run([str(TOOL), *args], env=env, text=True, capture_output=True, timeout=20)

    def finished(self, env, identifier):
        for _ in range(60):
            receipt = self.cli(env, '--recover', identifier)
            self.assertEqual(receipt.returncode, 0, receipt.stderr)
            data = json.loads(receipt.stdout)
            if data['state'] == 'finished':
                return data
        self.fail(f'Watch did not finish: {data["state"]}')

    @contextmanager
    def watch_registration(self, env, *args):
        launch = watch.launch_watch

        def join(process):
            try:
                status = process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise
            self.assertEqual(status, 0)

        with contextlib.ExitStack() as children:
            def track(*args, **kwargs):
                process = launch(*args, **kwargs)
                children.callback(join, process)
                return process

            # Run the registration entry point here so this test owns the child process.
            stdout = io.StringIO()
            with (patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', [str(TOOL), *args]),
                  patch.object(watch, 'launch_watch', side_effect=track) as launcher, contextlib.redirect_stdout(stdout)):
                self.assertEqual(watch.main(), 0)
            self.assertEqual(launcher.call_count, 1, 'registration should start its own watcher')
            yield stdout.getvalue()

    def test_agent_defaults_and_read_only_recovery_in_all_provider_modes(self):
        for mode, provider, connector in [
            ('Claude-only', 'claude', False), ('Codex-only', 'codex', True), ('mixed', 'paseo', True),
        ]:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                caller = 'agent-' + provider
                env = self.setup_fixture(directory, caller, provider, connector)
                args = ('--repo', 'owner/repo', '--pr', '7', '--review-wait', '0s', '--no-post')
                with self.watch_registration(env, *args) as result:
                    command = next(line for line in result.splitlines()
                                   if line.startswith('Recovery: agent-kit pr-watch --recover '))
                    identifier = command.split()[-1]
                    self.finished(env, identifier)
                saved = Path(env['SEND_LOG']).read_text().splitlines()
                sends = [json.loads(line) for line in saved]
                self.assertTrue(all(target == identity == caller and flags == ['--no-wait', '--behavior', 'queue']
                                    for target, _, identity, flags in sends))
                self.assertEqual(len(sends), 3)

                with self.watch_registration(env, *args) as again:
                    self.assertIn(identifier, again)
                    snapshot = self.cli(env, '--repo', 'owner/repo', '--pr', '7', '--snapshot', '--head', HEAD)
                    self.assertEqual(snapshot.returncode, 0, snapshot.stderr)
                    data = json.loads(snapshot.stdout)
                    self.assertEqual(data['head'], HEAD)
                    self.assertEqual(data['threads'], {'right': True})
                    self.assertEqual(set(data['reviews']), {'42'})
                    self.assertEqual(data['codex'], 'clean' if connector else None)
                self.assertEqual(Path(env['SEND_LOG']).read_text().splitlines(), saved)

    def test_foreground_override_returns_a_report(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'agent-codex', 'paseo', False)
            result = self.cli(env, '--repo', 'owner/repo', '--pr', '7', '--foreground', '--review-wait', '0s')
            self.assertEqual(result.returncode, 0, result.stderr)
            sent = json.loads(Path(env['SEND_LOG']).read_text())
            self.assertEqual(sent[0], 'agent-codex')
            self.assertIn('Overall: pass', sent[1])
            self.assertNotIn('Recovery:', result.stdout)

    def test_idle_registration_sends_once_and_recovers_in_all_provider_modes(self):
        for provider, connector in [('claude', False), ('codex', True), ('paseo', True)]:
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                caller = 'agent-' + provider
                env = self.setup_fixture(directory, caller, provider, connector)
                args = ('--repo', 'owner/repo', '--pr', '7', '--head', HEAD)
                workflows = ('--idle-workflow', 'QA Gates', '--idle-workflow', 'Release')
                result = self.cli(env, *args, *workflows)
                self.assertEqual(result.returncode, 0, result.stderr)
                identifier = result.stdout.splitlines()[0].split()[-1]
                row = self.finished(env, identifier)
                self.assertEqual(row['snapshot']['idle_workflows'],
                                 {'names': ['QA Gates', 'Release'], 'state': 'idle', 'busy': []})
                self.assertEqual([event['kind'] for event in row['events']], ['watch'])
                delivered = Path(env['SEND_LOG']).read_text().splitlines()
                self.assertEqual(len(delivered), 1)
                target, report, identity, flags = json.loads(delivered[0])
                self.assertEqual((target, identity, flags), (caller, caller, ['--no-wait', '--behavior', 'queue']))
                self.assertIn('Workflows idle across all branches: QA Gates, Release', report)

    def test_idle_registration_rearms_after_finish_and_observes_new_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'caller', 'paseo', False)
            args = ('--repo', 'owner/repo', '--pr', '7', '--head', HEAD)
            workflows = ('--idle-workflow', 'QA Gates', '--idle-workflow', 'Release')
            started = self.cli(env, *args, *workflows, '--timeout', '0s')
            self.assertEqual(started.returncode, 0, started.stderr)
            identifier = started.stdout.splitlines()[0].split()[-1]
            row = self.finished(env, identifier)
            self.assertEqual(row['snapshot']['idle_workflows']['state'], 'idle')
            self.assertEqual(len(row['events']), 1)

            again = self.cli({**env, 'RELEASE_BUSY': '1'}, *args, '--idle-workflow', 'Release',
                             *workflows, '--timeout', '0s')
            self.assertIn(f'Watch: {identifier}', again.stdout)
            row = self.finished(env, identifier)
            self.assertEqual(row['snapshot']['idle_workflows']['state'], 'busy')
            self.assertEqual(len(row['events']), 2)
            self.assertIn('Still busy: Release', row['events'][-1]['report'])
            self.assertEqual(len(Path(env['SEND_LOG']).read_text().splitlines()), 2)

    def test_idle_restart_after_delivery_keeps_the_existing_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'caller', 'paseo', False)
            args = ('--repo', 'owner/repo', '--pr', '7', '--head', HEAD, '--idle-workflow', 'Release',
                    '--timeout', '0s')
            started = self.cli(env, *args)
            self.assertEqual(started.returncode, 0, started.stderr)
            identifier = started.stdout.splitlines()[0].split()[-1]
            row = self.finished(env, identifier)
            event_ids = [event['id'] for event in row['events']]
            # Model interruption after recording and sending the idle event,
            # before marking the worker finished.
            with patch.dict(os.environ, {'HEAVY_STATE_DIR': env['HEAVY_STATE_DIR']}):
                with watch.events.record(identifier) as (path, stored):
                    watch.notifications.save(path, {**stored, 'state': 'watching'})
            restarted = self.cli({**env, 'RELEASE_BUSY': '1'}, *args)
            self.assertIn(f'Watch: {identifier}', restarted.stdout)
            row = self.finished(env, identifier)
            self.assertEqual(row['snapshot']['idle_workflows']['state'], 'idle')
            self.assertEqual([event['id'] for event in row['events']], event_ids)
            self.assertEqual(len(Path(env['SEND_LOG']).read_text().splitlines()), 1)

    def test_idle_restart_after_timeout_resumes_receipt_without_polling(self):
        opts = watch.parser().parse_args(['--repo', 'owner/repo', '--pr', '7', '--head', HEAD,
                                          '--idle-workflow', 'Release', '--timeout', '0s'])
        identifier = 'e' * 32
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'HEAVY_STATE_DIR': directory}):
            with watch.events.record(identifier) as (path, _):
                watch.notifications.save(path, {'id': identifier, 'pid': os.getpid(), 'head': HEAD,
                                                'repo': 'owner/repo', 'pr': 7, 'events': [],
                                                'snapshot': {}, 'state': 'watching'})
            busy = {'idle_workflows': {'names': ['Release'], 'state': 'busy', 'busy': ['Release']}, 'errors': {}}
            with patch.object(watch, 'poll_idle_workflows', return_value=busy), \
                    patch.object(watch.events, 'drain'), \
                    patch.object(watch.events, 'finish', side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    watch.watch_events(opts, identifier)
            saved = watch.events.recover(identifier)
            self.assertIn('timed out', saved['events'][0]['report'])
            with patch.object(watch, 'poll_idle_workflows', return_value=busy) as poll, \
                    patch.object(watch.events, 'drain') as drain:
                self.assertEqual(watch.watch_events(opts, identifier), 0)
                drain.assert_called_once()
                poll.assert_not_called()
            finished = watch.events.recover(identifier)
            self.assertEqual(finished['state'], 'finished')
            self.assertEqual(finished['events'], saved['events'])

    def test_idle_snapshot_requires_explicit_head_and_does_not_send(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'caller', 'paseo', False)
            args = ('--repo', 'owner/repo', '--pr', '7', '--snapshot', '--idle-workflow', 'Release')
            invalid = self.cli(env, *args)
            self.assertIn('--idle-workflow requires --head FULL_SHA', invalid.stderr)
            snapshot = self.cli(env, *args, '--head', HEAD)
            self.assertEqual(snapshot.returncode, 0, snapshot.stderr)
            data = json.loads(snapshot.stdout)
            self.assertEqual(data['idle_workflows']['state'], 'idle')
            self.assertNotIn('ci', data)
            self.assertFalse(Path(env['SEND_LOG']).exists())

    def test_detached_ci_and_snapshot_distinguish_cancellation(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'caller', 'paseo', False)
            env['CI_BUCKET'] = 'cancel'
            args = ('--repo', 'owner/repo', '--pr', '7', '--head', HEAD)
            result = self.cli(env, *args, '--review-wait', '0s')
            self.assertEqual(result.returncode, 0, result.stderr)
            row = self.finished(env, result.stdout.splitlines()[0].split()[-1])
            report = next(event['report'] for event in row['events'] if event['kind'] == 'ci')
            self.assertIn('CI: CANCELLED', report)
            self.assertIn('Cancelled check: CI', report)
            snapshot = self.cli(env, *args, '--snapshot')
            self.assertEqual(snapshot.returncode, 0, snapshot.stderr)
            data = json.loads(snapshot.stdout)
            self.assertEqual(data['ci'], 'cancelled')
            self.assertEqual(data['cancelled_checks'], ['CI'])

    def test_running_watch_rejects_conflicting_options(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'agent-codex', 'paseo', False)
            args = ('--repo', 'owner/repo', '--pr', '7', '--review-wait', '10m')
            started = self.cli(env, *args)
            self.assertEqual(started.returncode, 0, started.stderr)
            fields = dict(line.split(': ', 1) for line in started.stdout.splitlines())
            try:
                again = self.cli(env, *args)
                self.assertIn(f"PID: {fields['PID']}", again.stdout)
                conflict = self.cli(env, *args, '--required-only', '--no-post')
                self.assertNotEqual(conflict.returncode, 0)
                self.assertIn('already running with different options', conflict.stderr)
                self.assertIn(fields['Watch'], conflict.stderr)
            finally:
                try:
                    os.kill(int(fields['PID']), signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def test_explicit_background_keeps_completion_receipt_and_review_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'caller', 'paseo', False)
            result = self.cli(env, '--repo', 'owner/repo', '--pr', '7', '--notify', 'recipient',
                              '--background', '--review-wait', '1s')
            self.assertEqual(result.returncode, 0, result.stderr)
            fields = dict(line.split(': ', 1) for line in result.stdout.splitlines())
            outbox = Path(env['HEAVY_STATE_DIR']) / 'notifications' / (fields['Notification'] + '.json')
            for _ in range(100):
                row = json.loads(outbox.read_text())
                if row['state'] == 'accepted':
                    break
                time.sleep(.025)
            self.assertEqual(row['state'], 'accepted')
            self.assertIn('Overall: review timeout', row['report'])
            self.assertNotIn('Watch', fields)
            delivered = [json.loads(line) for line in Path(env['SEND_LOG']).read_text().splitlines()]
            self.assertEqual(len(delivered), 2)
            self.assertTrue(all(target == 'recipient' and identity == 'caller' and flags == ['--no-wait']
                                for target, _, identity, flags in delivered))

    def test_explicit_event_target_uses_verified_native_caller_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'native-agent', 'codex', True)
            result = self.cli(env, '--repo', 'owner/repo', '--pr', '7', '--events', '--notify', 'other-agent',
                              '--review-wait', '0s')
            self.assertEqual(result.returncode, 0, result.stderr)
            fields = dict(line.split(': ', 1) for line in result.stdout.splitlines())
            self.finished(env, fields['Watch'])
            for line in Path(env['SEND_LOG']).read_text().splitlines():
                target, _, identity, flags = json.loads(line)
                self.assertEqual((target, identity, flags), ('other-agent', 'native-agent',
                                                             ['--no-wait', '--behavior', 'queue']))

    def test_reused_pid_without_a_lease_does_not_block_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'caller', 'paseo', False)
            args = ('--repo', 'owner/repo', '--pr', '7', '--review-wait', '0s')
            result = self.cli(env, *args)
            fields = dict(line.split(': ', 1) for line in result.stdout.splitlines())
            identifier = fields['Watch']
            self.finished(env, identifier)
            subscription = Path(env['HEAVY_STATE_DIR']) / 'notifications' / 'pr-watch' / (identifier + '.json')
            row = json.loads(subscription.read_text())
            row.update(state='watching', pid=os.getpid(), expires_at=time.time() + 60)
            subscription.write_text(json.dumps(row))
            receipt = self.cli(env, '--recover', identifier)
            self.assertEqual(json.loads(receipt.stdout)['state'], 'interrupted')
            restarted = self.cli(env, *args)
            self.assertEqual(restarted.returncode, 0, restarted.stderr)
            self.assertNotIn(f'PID: {os.getpid()}\n', restarted.stdout)
            self.assertEqual(len(self.finished(env, identifier)['events']), 3)

    def test_recovery_probe_and_restart_are_serialized(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.setup_fixture(directory, 'caller', 'paseo', False)
            env['GH_HOST'] = 'github.com'
            identifier = watch.events.subscription_id('github.com', 'owner/repo', 7, HEAD, 'caller')
            lease_entered = Event()
            release_lease = Event()
            real_lease = watch.events.lease

            @contextmanager
            def paused_lease(watch_id):
                with real_lease(watch_id) as lease:
                    lease_entered.set()
                    if not release_lease.wait(5):
                        raise TimeoutError('test did not release recovery lease')
                    yield lease

            with patch.dict(os.environ, {'HEAVY_STATE_DIR': env['HEAVY_STATE_DIR']}):
                with watch.events.record(identifier) as (path, _):
                    watch.notifications.save(path, {'id': identifier, 'pid': os.getpid(), 'state': 'watching',
                                                    'expires_at': time.time() + 60, 'events': [], 'snapshot': {}})
                with patch.object(watch.events, 'lease', side_effect=paused_lease), ThreadPoolExecutor() as pool:
                    recovery = pool.submit(watch.events.recover, identifier)
                    try:
                        self.assertTrue(lease_entered.wait(5))
                        args = [str(TOOL), '--repo', 'owner/repo', '--pr', '7', '--review-wait', '0s']
                        with subprocess.Popen(args, env=env, text=True, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE) as restart:
                            try:
                                with self.assertRaises(subprocess.TimeoutExpired):
                                    restart.communicate(timeout=.5)
                            finally:
                                release_lease.set()
                            stdout, stderr = restart.communicate(timeout=10)
                            self.assertEqual(restart.returncode, 0, stderr)
                    finally:
                        release_lease.set()
                    self.assertEqual(recovery.result(timeout=5)['state'], 'interrupted')
                self.assertIn(f'Watch: {identifier}', stdout)
                self.assertNotIn(f'PID: {os.getpid()}\n', stdout)
                self.assertEqual(len(self.finished(env, identifier)['events']), 3)


class IdlePollingTests(IsolatedTestCase):
    base = 'repos/owner/repo/actions/workflows'
    head = {'headRefOid': HEAD, 'state': 'OPEN'}
    empty = {'total_count': 0, 'workflow_runs': []}

    def runs_command(self, workflow):
        return ['gh', 'api', f'{self.base}/{workflow}/runs?per_page=100&exclude_pull_requests=true',
                '--paginate', '--slurp']

    def opts(self, *extra):
        return watch.parser().parse_args(['--repo', 'owner/repo', '--pr', '7', '--head', HEAD,
                                         '--idle-workflow', 'QA Gates', '--idle-workflow', 'Release', *extra])

    def test_newly_queued_run_is_seen_when_earlier_workflow_is_rechecked(self):
        out = io.StringIO()
        queued = False

        def fake_gh(args):
            nonlocal queued
            if args[1] == 'pr':
                return self.head
            if args[2] == f'{self.base}?per_page=100':
                return [{'total_count': 2, 'workflows': [
                    {'id': 42, 'name': 'QA Gates'}, {'id': 43, 'name': 'Release'}]}]
            if args[2].startswith(f'{self.base}/42/runs?'):
                if queued and 'status=in_progress' not in args[2]:
                    result = {'total_count': 1, 'workflow_runs': [
                        {'id': 64, 'status': 'queued', 'head_branch': 'other-branch'}]}
                else:
                    result = self.empty
                # The first response has already been sampled when a run queues.
                queued = True
            else:
                self.assertTrue(args[2].startswith(f'{self.base}/43/runs?'), args)
                result = self.empty
            return [result] if '--slurp' in args else result

        with patch.object(watch, 'json_cmd', side_effect=fake_gh) as gh, contextlib.redirect_stdout(out):
            self.assertEqual(watch.watch_events(self.opts('--snapshot')), 0)
        observation = json.loads(out.getvalue())['idle_workflows']
        self.assertEqual(observation['state'], 'busy')
        self.assertEqual(observation['busy'], ['QA Gates'])
        self.assertEqual([call.args[0] for call in gh.call_args_list[2:-1]],
                         [self.runs_command(number) for number in (42, 43, 43, 42)])

    def test_waits_for_cross_branch_runs_and_recovers_from_a_transient_poll(self):
        # The second named workflow only appears on page two.
        first_page = [{'id': number, 'name': f'Other {number}'} for number in range(1, 100)]
        first_page.append({'id': 100, 'name': 'QA Gates'})
        pages = [{'total_count': 101, 'workflows': first_page},
                 {'total_count': 101, 'workflows': [{'id': 101, 'name': 'Release'}]}]
        clock = [0]
        out = io.StringIO()
        fake_time = SimpleNamespace(monotonic=lambda: clock[0],
                                    sleep=lambda delay: clock.__setitem__(0, clock[0] + delay))

        def fake_gh(args):
            if args == ['gh', 'pr', 'view', '7', '-R', 'owner/repo', '--json', 'headRefOid,state']:
                return self.head
            if args == ['gh', 'api', f'{self.base}?per_page=100', '--paginate', '--slurp']:
                return pages
            self.assertIn(args, [self.runs_command(100), self.runs_command(101)])
            if args == self.runs_command(101):
                if clock[0] == 60:
                    raise subprocess.CalledProcessError(1, args)
                if clock[0] in (0, 120):
                    state = 'queued' if clock[0] == 0 else 'in_progress'
                    return [{'total_count': 1, 'workflow_runs': [
                        {'id': 501, 'status': state, 'head_branch': 'other-branch'}]}]
            return [self.empty]

        with patch.object(watch, 'json_cmd', side_effect=fake_gh), patch.object(watch, 'time', fake_time), \
                patch.object(watch.notifications, 'deliver') as deliver, contextlib.redirect_stdout(out):
            self.assertEqual(watch.watch(self.opts(), 'receipt'), 0)
        self.assertEqual(clock[0], 180)
        self.assertEqual(out.getvalue().count(' busy '), 2)
        self.assertEqual(out.getvalue().count(' unknown '), 1)
        deliver.assert_called_once()
        self.assertIn('Workflows idle across all branches', deliver.call_args.args[1])

    def test_incomplete_snapshots_never_report_idle(self):
        rows = [{'id': 42, 'name': 'QA Gates'}, {'id': 43, 'name': 'Release'}]
        for label, responses in (
            ('missing page', [[{'total_count': 3, 'workflows': rows}]]),
            ('unknown name', [[{'total_count': 1, 'workflows': rows[:1]}]]),
            ('truncated run list', [[{'total_count': 2, 'workflows': rows}],
                                    [{'total_count': 1, 'workflow_runs': []}]]),
            ('duplicate runs across pages', [[{'total_count': 2, 'workflows': rows}],
                                              [{'total_count': 2, 'workflow_runs': [
                                                  {'id': 64, 'status': 'completed'}]}] * 2]),
        ):
            with self.subTest(case=label):
                out = io.StringIO()
                with patch.object(watch, 'json_cmd', side_effect=[self.head, *responses, self.head]), \
                        contextlib.redirect_stdout(out):
                    self.assertEqual(watch.watch_events(self.opts('--snapshot')), 1)
                data = json.loads(out.getvalue())
                self.assertEqual(data['idle_workflows']['state'], 'unknown')
                self.assertIn('idle workflows', data['errors'])

    def test_idle_uses_old_run_pages_and_corroborates_a_multipage_workflow(self):
        newer = [{'id': number, 'status': 'completed'} for number in range(2, 102)]
        older = {'id': 1, 'status': 'completed'}
        first = [{'total_count': 101, 'workflow_runs': newer},
                 {'total_count': 101, 'workflow_runs': [older]}]
        second = [first[0], {'total_count': 101, 'workflow_runs': [{**older, 'status': 'in_progress'}]}]
        workflows = [{'total_count': 1, 'workflows': [{'id': 42, 'name': 'QA Gates'}]}]
        with patch.object(watch, 'json_cmd', side_effect=[workflows, first, second]) as gh:
            self.assertEqual(watch.busy_workflows('owner/repo', ['QA Gates']), ['QA Gates'])
        self.assertEqual([call.args[0] for call in gh.call_args_list[1:]], [self.runs_command(42)] * 2)

    def test_head_change_before_or_during_poll_takes_precedence(self):
        other = {'headRefOid': OTHER, 'state': 'OPEN'}
        workflows = [{'total_count': 2, 'workflows': [{'id': 42, 'name': 'QA Gates'}, {'id': 43, 'name': 'Release'}]}]
        for responses in ([other], [self.head, workflows, *([[self.empty]] * 4), other],
                          [self.head, subprocess.CalledProcessError(1, ['gh', 'api']), other]):
            with self.subTest(responses=responses):
                with patch.object(watch, 'json_cmd', side_effect=responses) as gh, \
                        patch.object(watch.notifications, 'deliver') as deliver:
                    self.assertEqual(watch.watch(self.opts(), 'receipt'), 0)
                self.assertEqual(gh.call_count, len(responses))
                deliver.assert_called_once()
                self.assertIn('Superseded head. Current head: ' + OTHER, deliver.call_args.args[1])
                self.assertNotIn('Workflows idle', deliver.call_args.args[1])


if __name__ == '__main__':
    unittest.main()
