import datetime as dt
import json
import os
import plistlib
from pathlib import Path
import subprocess
import sys
import tempfile
from test_isolation import IsolatedTestCase
from contextlib import chdir, nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

from tools import quota_log, setup_efficiency, usage, weekly_usage

ROOT = Path(__file__).resolve().parents[1]
APPROVED = '00000000-0000-4000-8000-000000000001'
OTHER = '00000000-0000-4000-8000-000000000002'
ROLE = 'Main Orchestrator'
FIXTURE_SCHEDULE = 'fixture-schedule'


def listed(identifier=APPROVED, **fields):
    return {'id': identifier, 'labels': {'role': ROLE}, 'status': 'idle', **fields}


def inspected(identifier=APPROVED, **fields):
    return {'Id': identifier, 'Status': 'Idle', 'ParentAgentId': None, 'Archived': False, 'ArchivedAt': None, **fields}


class FakeGuide:
    def __init__(self, home):
        self.home = home
        self.agents = [listed()]
        self.details = inspected()
        self.schedules = []
        self.schedule_details = None
        self.plugins = []
        self.writes = []
        self.gate = True

    def rows(self, *args):
        if args == weekly_usage.RECIPIENT_ARGS:
            return self.agents
        if args == ('schedule', 'ls', '--all'):
            return self.schedules
        if args == ('plugin', 'ls'):
            return self.plugins
        raise AssertionError(args)

    def paseo(self, *args, **kwargs):
        if args == ('agent', 'inspect', APPROVED):
            return self.details
        if args == ('schedule', 'inspect', FIXTURE_SCHEDULE):
            return self.schedule_details
        self.writes.append(args)
        if args[:2] == ('plugin', 'install'):
            self.plugins = [{'id': 'dev-insights', 'enabled': True, 'status': 'loading'}]
        elif args == ('plugin', 'reload', 'dev-insights'):
            self.plugins[0]['status'] = 'running'
        elif args[:2] == ('schedule', 'create'):
            self.schedules = [{'id': FIXTURE_SCHEDULE, 'name': setup_efficiency.SCHEDULE_NAME,
                               'cadence': 'weekly', 'target': 'new agent'}]
            self.schedule_details = {
                'id': FIXTURE_SCHEDULE, 'name': setup_efficiency.SCHEDULE_NAME, 'prompt': args[-1], 'status': 'active',
                'cadence': {'type': 'cron', 'expression': args[args.index('--cron') + 1],
                            'timezone': args[args.index('--timezone') + 1]},
                'target': {'type': 'new-agent', 'config': {
                    'provider': args[args.index('--provider') + 1], 'cwd': args[args.index('--cwd') + 1],
                    'archiveOnFinish': '--archive-on-finish' in args,
                }},
            }
        else:
            raise AssertionError(args)

    def pending_reload(self):
        return False

    def reload_lock(self):
        return nullcontext()

    def plugin_gate(self):
        return self.gate


FAKE_PASEO = r'''
import json
import os
import plistlib
from pathlib import Path
import sys

args = sys.argv[1:]
assert 'PASEO_HOST' not in os.environ
assert args[args.index('--home') + 1] == os.environ['FIXTURE_PASEO_HOME']
assert '--json' in args
identifier = '00000000-0000-4000-8000-000000000001'
role = {'role': 'Main Orchestrator'}
if args[:2] == ['agent', 'ls']:
    assert args[args.index('--label') + 1] == 'role=Main Orchestrator'
    result = [{'id': identifier, 'labels': role, 'status': 'idle'}]
elif args[:3] == ['agent', 'inspect', identifier]:
    marker = Path(os.environ['FIXTURE_INSPECT_MARKER'])
    inspections = int(marker.read_text()) if marker.exists() else 0
    parent = 'synthetic-parent' if inspections and os.environ.get('FIXTURE_REPLACE') else None
    marker.write_text(str(inspections + 1))
    result = {'Id': identifier, 'Status': 'Idle', 'ParentAgentId': parent, 'Archived': False, 'ArchivedAt': None}
elif args[:3] == ['agent', 'send', identifier]:
    assert args[args.index('--behavior') + 1] == 'queue'
    assert '--no-wait' in args
    text = Path(args[args.index('--prompt-file') + 1]).read_text()
    Path(os.environ['FIXTURE_DELIVERY']).write_text(text)
    result = {'ok': True}
else:
    raise AssertionError(args)
print(json.dumps(result))
'''


class EfficiencySetupTests(IsolatedTestCase):
    def setUp(self):
        launcher = Path('/example/.local/bin/agent-kit')
        self.enterContext(patch.object(setup_efficiency.command_link, 'installed_launcher', return_value=launcher))
        self.enterContext(patch.object(setup_efficiency.command_link, 'default_destination', return_value=launcher))
        self.enterContext(patch.object(setup_efficiency.command_link, 'background_python', return_value='/example/bin/python3'))

    def test_exact_recipient_requires_role_live_id_and_no_parent(self):
        verify = weekly_usage.verified_recipient
        self.assertEqual(verify([listed()], inspected), APPROVED)
        self.assertEqual(verify([listed(status='closed')], lambda _: inspected(Status='Closed')), APPROVED)
        for rows in ([], [listed(), listed(OTHER)], [listed(status='error')],
                     [listed(archivedAt='retired')], [listed(labels={'role': 'Lead'})],
                     [listed(identifier='00000000')],
                     [listed(labels={'role': ROLE, 'paseo.parent-agent-id': OTHER})],
                     [listed(labels={'role': ROLE, 'parent': OTHER})]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                verify(rows, inspected)
        missing_parent = inspected()
        del missing_parent['ParentAgentId']
        for details in (inspected(OTHER), inspected(ParentAgentId=OTHER), inspected(Archived=True),
                        inspected(Status='Error'), inspected(Parent=OTHER), missing_parent):
            with self.subTest(details=details), self.assertRaises(ValueError):
                verify([listed()], lambda _: details)

    def test_weekly_summary_formats_fractional_friction_minutes(self):
        usage = {'calls': 1, 'snapshot': {'totalCost': 0.2}}
        friction = {'actionable_items': 1, 'top': [{'count': 1, 'human_interruptions': 0, 'lost_minutes': 3.5}]}
        audit = {'invariant': {'sessionsChecked': 0},
                 'groups': {'top10': {'carryCost': 0}, 'random20': {'carryCost': 0}}}
        day = dt.date(2030, 1, 1)
        self.assertIn('3.5 minutes lost', weekly_usage.summary(day, day, usage, friction, audit))
        friction['top'][0]['lost_minutes'] = float('inf')
        with self.assertRaises(ValueError):
            weekly_usage.summary(day, day, usage, friction, audit)

    def test_each_schedule_provider_uses_fixed_args_and_does_not_write_during_plan(self):
        for providers in (['claude'], ['codex'], ['claude', 'codex']):
            with self.subTest(providers=providers), patch('tools.setup_efficiency.shutil.which', return_value='/example/paseo'):
                guide = FakeGuide(Path('/example/paseo-home'))
                state, review, fingerprint, apply = setup_efficiency.schedule_plan(guide, providers[0], 'UTC')
                self.assertEqual(state, 'ready')
                self.assertEqual(review['provider'], providers[0])
                self.assertEqual(review['recipient']['id'], APPROVED)
                self.assertEqual(fingerprint['argv'][-2:], ['--paseo-cli', '/example/paseo'])
                self.assertFalse(guide.writes)
                self.assertTrue(apply()['ok'])
                self.assertEqual(guide.writes[0][:2], ('schedule', 'create'))
                self.assertNotIn('--run-now', guide.writes[0])
                self.assertEqual(setup_efficiency.schedule_plan(guide, providers[0], 'UTC')[0], 'complete')
                guide.schedule_details['prompt'] = 'Different prompt'
                self.assertEqual(setup_efficiency.schedule_plan(guide, providers[0], 'UTC')[0], 'blocked')
                self.assertEqual(len(guide.writes), 1)

    def test_schedule_checks_post_create_configuration_and_does_not_retry(self):
        with patch('tools.setup_efficiency.shutil.which', return_value='/example/paseo'):
            guide = FakeGuide(Path('/example/paseo-home'))
            *_, apply = setup_efficiency.schedule_plan(guide, 'codex', 'UTC')
            original = guide.paseo

            def changed(*args, **kwargs):
                response = original(*args, **kwargs)
                if args[:2] == ('schedule', 'create'):
                    guide.schedule_details['target']['config']['provider'] = 'claude'
                return response

            with patch.object(guide, 'paseo', side_effect=changed):
                with self.assertRaisesRegex(ValueError, 'could not verify the created weekly schedule'):
                    apply()
            self.assertEqual(len(guide.writes), 1)
            self.assertEqual(setup_efficiency.schedule_plan(guide, 'codex', 'UTC')[0], 'blocked')

    def test_schedule_blocks_if_destination_changes_after_review(self):
        with patch('tools.setup_efficiency.shutil.which', return_value='/example/paseo'):
            guide = FakeGuide(Path('/example/paseo-home'))
            *_, apply = setup_efficiency.schedule_plan(guide, 'codex', 'UTC')
            guide.details = inspected(ParentAgentId=OTHER)
            with self.assertRaises(ValueError):
                apply()
            self.assertFalse(guide.writes)

    def test_dev_insights_requires_gate_and_only_reloads_itself(self):
        guide = FakeGuide(Path('/example/paseo-home'))
        guide.gate = False
        self.assertEqual(setup_efficiency.plugin_plan(guide)[0], 'blocked')
        guide.gate = True
        state, _, _, apply = setup_efficiency.plugin_plan(guide)
        self.assertEqual(state, 'ready')
        self.assertFalse(guide.writes)
        self.assertEqual(apply()['status'], 'running')
        self.assertEqual([args[:2] for args in guide.writes], [('plugin', 'install'), ('plugin', 'reload')])
        self.assertEqual(guide.writes[-1][-1], 'dev-insights')

    def test_quota_plan_install_uninstall_are_explicit_and_never_overwrite_foreign_file(self):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name).resolve()
            target = home / 'launch' / 'quota.plist'
            loaded = False
            foreign = None
            calls = []

            def launchctl(action, *args, missing_ok=False):
                nonlocal loaded
                calls.append(action)
                if action == 'bootstrap':
                    self.assertTrue(target.is_file())
                    loaded = True
                elif action == 'bootout':
                    loaded = False
                elif loaded:
                    program = plistlib.loads(target.read_bytes())['ProgramArguments']
                    origin = target if foreign != 'path' else target.with_name('other.plist')
                    if foreign == 'arguments':
                        program[-1] += '-other'
                    argv = ''.join('\t\t' + value + '\n' for value in program)
                    return f'gui/domain/job = {{\n\tpath = {origin}\n\tprogram = {program[0]}\n' + (
                        '\targuments = {\n' + argv + '\t}\n\tstate = waiting\n}\n'
                    )
                return None

            with patch.multiple(setup_efficiency, quota_destination=lambda: target,
                                launchctl=launchctl, state_directory=lambda: home / 'state'), \
                    patch.object(setup_efficiency.sys, 'platform', 'darwin'):
                state, _, _, apply = setup_efficiency.quota_plan(home / 'paseo')
                self.assertEqual(state, 'ready')
                self.assertEqual(calls, ['print'])
                self.assertFalse(target.exists())
                self.assertEqual(apply()['status'], 'loaded')
                self.assertEqual(setup_efficiency.quota_plan(home / 'paseo')[0], 'complete')
                for foreign in ('path', 'arguments'):
                    with self.subTest(foreign=foreign):
                        with self.assertRaisesRegex(ValueError, 'unexpected origin or program arguments'):
                            setup_efficiency.quota_plan(home / 'paseo')
                        with patch('builtins.print') as output:
                            self.assertEqual(usage.main(['quota', 'uninstall']), 2)
                            self.assertIn('unexpected origin or program arguments', output.call_args.args[0])
                        self.assertNotIn('bootout', calls)
                        self.assertTrue(target.exists())
                foreign = None
                with patch('builtins.print'):
                    self.assertEqual(setup_efficiency.uninstall([]), 0)
                    self.assertEqual(setup_efficiency.uninstall([]), 0)
                self.assertFalse(target.exists())
                target.write_text('foreign')
                target.chmod(0o600)
                self.assertEqual(setup_efficiency.quota_plan(home / 'paseo')[0], 'blocked')
                with self.assertRaises(ValueError):
                    setup_efficiency.uninstall([])
                self.assertEqual(target.read_text(), 'foreign')

    def test_quota_history_dedupes_and_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name).resolve()
            source = directory / 'input.json'
            source.write_text(json.dumps({'providers': {'codex': {'fetchedAt': 'fixture',
                              'readings': [{'kind': 'quota', 'percent': 10}]}}}))
            history = quota_log.history_path(state_dir=directory)
            self.assertEqual(quota_log.record(source, history), 1)
            self.assertEqual(quota_log.record(source, history), 0)
            history.unlink()
            history.symlink_to(source)
            with self.assertRaises(OSError):
                quota_log.record(source, history)
            self.assertIn('providers', json.loads(source.read_text()))


class WeeklyIntegrationTests(IsolatedTestCase):
    sunday = dt.datetime(2026, 12, 13, 21, 40, tzinfo=dt.timezone.utc)
    completed_week_end = dt.date(2026, 12, 6)

    def fixture(self, claude_home, codex_home, providers, day):
        written_at = dt.datetime.combine(day, dt.time(12), dt.timezone.utc).timestamp()
        if 'claude' in providers:
            path = claude_home / 'projects/example/session.jsonl'
            path.parent.mkdir(parents=True)
            data = [{'type': 'assistant', 'timestamp': f'{day}T12:00:{i:02}Z',
                     'message': {'model': 'example-claude', 'usage': {'input_tokens': 100, 'output_tokens': 10}}}
                    for i in range(30)]
            path.write_text(''.join(json.dumps(item) + '\n' for item in data))
            os.utime(path, (written_at, written_at))
        if 'codex' in providers:
            path = codex_home / 'sessions' / day.strftime('%Y/%m/%d') / 'session.jsonl'
            path.parent.mkdir(parents=True)
            data = [{'type': 'turn_context', 'payload': {'model': 'example-codex'}}]
            for i in range(30):
                item = {'input_tokens': 100, 'cached_input_tokens': 25, 'output_tokens': 10}
                data.append({'type': 'event_msg', 'timestamp': f'{day}T12:00:{i:02}Z',
                             'payload': {'type': 'token_count', 'info': {
                                 'last_token_usage': item,
                                 'total_token_usage': {key: value * (i + 1) for key, value in item.items()},
                             }}})
            path.write_text(''.join(json.dumps(item) + '\n' for item in data))
            os.utime(path, (written_at, written_at))

    def commands(self, providers, *, replace=False, symlink_temp=False):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name).resolve()
            scratch = home / 'scratch'
            scratch.mkdir()
            temp_root = scratch
            if symlink_temp:
                temp_root = home / 'temp-alias'
                temp_root.symlink_to(scratch, target_is_directory=True)
            paseo = home / 'paseo-home'
            readings = paseo / 'usage-limits'
            readings.mkdir(parents=True)
            (readings / 'model-rates.json').write_text(json.dumps({'rates': {
                'example-codex': {'inputPerToken': .00001},
                'example-claude': {'inputPerToken': .00001},
            }}))
            claude_home, codex_home = home / 'custom-claude', home / 'custom-codex'
            day = self.completed_week_end
            self.fixture(claude_home, codex_home, providers, day)
            cli = home / 'paseo'
            cli.write_text(f'#!{sys.executable}\n{FAKE_PASEO}')
            cli.chmod(0o700)
            delivery = home / 'message.txt'
            env = dict(PATH=os.environ.get('PATH', os.defpath), HOME=str(home), TZ='UTC',
                       TMPDIR=str(temp_root), XDG_STATE_HOME=str(home / 'state'),
                       CLAUDE_CONFIG_DIR=str(claude_home), CODEX_HOME=str(codex_home),
                       XDG_DATA_HOME=str(home / 'data'), GIT_CEILING_DIRECTORIES=str(home.parent),
                       XDG_CACHE_HOME=str(home / 'cache'), GIT_CONFIG_NOSYSTEM='1',
                       XDG_CONFIG_HOME=str(home / 'config'), AGENT_KIT_CONFIG_HOME=str(home / 'config'),
                       AGENT_KIT_FRICTION_DIR=str(home / 'friction'), PASEO_HOST='unexpected-host',
                       PASEO_HOME=str(home / 'wrong-daemon'), FIXTURE_PASEO_HOME=str(paseo),
                       FIXTURE_DELIVERY=str(delivery), FIXTURE_INSPECT_MARKER=str(home / 'inspect'),
                       FIXTURE_REPLACE='yes' if replace else '')
            base = [sys.executable, '-B', str(ROOT / 'sync.py'), 'usage']
            report = subprocess.run([*base, 'report', '--paseo-home', str(paseo),
                                     '--since', str(day), '--until', str(day), '--format', 'json'],
                                    cwd=home, env=env, capture_output=True, text=True, timeout=30, check=True)
            facts = json.loads(report.stdout)['facts']
            actual = {f['provider'].split('-', 1)[0] for f in facts}
            self.assertEqual(actual, set(providers))
            isolated = subprocess.run([*base, 'report', '--home', str(home), '--since', str(day),
                                       '--until', str(day), '--format', 'json'], cwd=home, env=env,
                                      capture_output=True, text=True, timeout=30, check=True)
            self.assertEqual(json.loads(isolated.stdout)['calls'], 0)
            stderr = StringIO()
            with chdir(home), patch.dict(os.environ, env, clear=True), \
                    patch.object(tempfile, 'tempdir', str(temp_root)), \
                    redirect_stdout(StringIO()), redirect_stderr(stderr):
                status = weekly_usage.main(['--paseo-home', str(paseo), '--recipient', APPROVED,
                                            '--timezone', 'UTC', '--paseo-cli', str(cli)],
                                           clock=self.sunday.astimezone)
            if replace:
                self.assertEqual(status, 2)
                self.assertEqual((home / 'inspect').read_text(), '2', stderr.getvalue())
                self.assertFalse(delivery.exists())
                return
            self.assertEqual(status, 0, stderr.getvalue())
            self.assertEqual((home / 'inspect').read_text(), '2')
            message = delivery.read_text()
            self.assertIn('Weekly efficiency summary for 2026-11-30 through 2026-12-06', message)
            self.assertIn(f'{30 * len(providers)} calls', message)
            self.assertIn('Cross-project friction:', message)
            self.assertIn('estimated tool-output carry', message)
            self.assertIn(f'covered {len(providers)} eligible', message)

    def test_weekly_uses_claude_codex_and_mixed_usage(self):
        for providers in (('claude',), ('codex',), ('claude', 'codex')):
            with self.subTest(providers=providers):
                self.commands(providers)

    def test_weekly_refuses_recipient_that_changed_during_collection(self):
        self.commands(('codex',), replace=True, symlink_temp=True)

    def test_weekly_sunday_delivers_completed_week_with_symlinked_temp_root(self):
        self.commands(('codex',), symlink_temp=True)
