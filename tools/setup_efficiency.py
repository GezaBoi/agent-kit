"""Plan separately approved, local efficiency setup operations."""
import argparse
import hashlib
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys

from tools import command_link, machine_setup, weekly_usage
from tools.quota_log import state_directory

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'plugins/dev-insights'
PLUGIN_ID = 'dev-insights'
QUOTA_LABEL = 'io.agent-kit.quota-log'
SCHEDULE_NAME = 'agent-kit-weekly-efficiency'
CRON = '0 7 * * 1'
OPTIONS = {'dev_insights', 'quota_launch_agent', 'weekly_schedule'}


def steps(session):
    from tools.setup_agent import SetupStop, Step

    options = session.inputs.get('extensions', {}).get('efficiency', {})
    if (set(options) - OPTIONS - {'timezone'}
            or any(type(options.get(key, False)) is not bool for key in OPTIONS)
            or ('timezone' in options and (not isinstance(options['timezone'], str)
                                           or not options['timezone'] or len(options['timezone']) > 128))):
        raise SetupStop('Use efficiency opt-in booleans and an optional IANA timezone string.')

    guide = session.guide

    def optional(key, summary, operation):
        def plan():
            if not options.get(key, False):
                return Step(summary, 'complete', {'selected': False})
            state, review, fingerprint, run = operation()
            return Step(summary, state, review, fingerprint, run)
        return plan

    return {
        'efficiency-dev-insights': optional('dev_insights', 'Install the optional Dev Insights plugin.',
                                           lambda: plugin_plan(guide)),
        'efficiency-quota-launch-agent': optional('quota_launch_agent', 'Collect macOS quota history.',
                                                  lambda: quota_plan(guide.home)),
        'efficiency-weekly-schedule': optional('weekly_schedule', 'Schedule a weekly efficiency summary.',
                                              lambda: schedule_plan(guide, session.inputs['providers'][0],
                                                                    options.get('timezone'))),
    }


def blocked(reason):
    return 'blocked', {'stop': reason}, None, None


def one_named(rows, key, value):
    if len(rows) > 500:
        raise ValueError('The Paseo list is too large to verify this setup step.')
    matches = [row for row in rows if row.get(key) == value]
    if len(matches) > 1:
        raise ValueError('Several existing Paseo entries use the requested name.')
    return matches[0] if matches else None


def plugin_source_digest():
    paths = [PLUGIN / 'paseo-plugin.json', PLUGIN / 'package.json', PLUGIN / 'package-lock.json',
             PLUGIN / 'index.client.tsx', PLUGIN / 'index.server.ts', PLUGIN / 'tsconfig.json']
    for part in ('client', 'server', 'shared'):
        paths.extend(path for path in (PLUGIN / part).glob('*') if path.suffix in ('.ts', '.tsx', '.json'))
    digest = hashlib.sha256()
    for path in sorted(paths):
        if path.resolve() != path or not path.is_file():
            raise ValueError('Dev Insights source must be a regular file in the kit checkout.')
        digest.update(path.relative_to(PLUGIN).as_posix().encode() + b'\0')
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def plugin_plan(guide):
    def lookup():
        return one_named(guide.rows('plugin', 'ls'), 'id', PLUGIN_ID)

    row = lookup()
    if row is not None:
        if row.get('enabled') is True and row.get('status') == 'running':
            return 'complete', {'status': 'already running'}, None, None
        return blocked('A Dev Insights registration already exists. Review it in Paseo before changing it.')
    if guide.pending_reload() or not guide.plugin_gate():
        return blocked('Enable trusted local Paseo plugins and finish any pending reload before installing Dev Insights.')
    source = plugin_source_digest()
    review = {
        'path': str(PLUGIN),
        'effects': [
            'Trust and install the local unsandboxed Dev Insights plugin and reload that plugin.',
            'Read usage, local project and agent metadata, and GitHub pull request status for registered repositories.',
        ],
    }

    def apply():
        with guide.reload_lock():
            if guide.pending_reload() or not guide.plugin_gate() or lookup() is not None or plugin_source_digest() != source:
                raise ValueError('Dev Insights source or Paseo configuration changed. Review a new plan.')
            guide.paseo('plugin', 'install', str(PLUGIN), as_json=False, timeout=60)
            installed = lookup()
            if installed is None or installed.get('enabled') is not True:
                raise ValueError('Paseo did not confirm an enabled Dev Insights registration.')
            guide.paseo('plugin', 'reload', PLUGIN_ID, as_json=False, timeout=60)
            running = lookup()
            if running is None or running.get('enabled') is not True or running.get('status') != 'running':
                raise ValueError('Dev Insights did not reach running status. Check its Paseo logs.')
        return {'ok': True, 'status': 'running'}

    return 'ready', review, {'source': source, 'plugins_enabled': True}, apply


def quota_destination():
    return Path.home().absolute() / 'Library/LaunchAgents' / (QUOTA_LABEL + '.plist')


def launch_service():
    return f'gui/{os.getuid()}/{QUOTA_LABEL}'


def launchctl(*args, missing_ok=False):
    executable = shutil.which('launchctl')
    if not executable or not Path(executable).is_absolute():
        raise ValueError('launchctl is unavailable for this macOS login session.')
    result = subprocess.run([executable, *args], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE if args[0] == 'print' else subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, encoding='utf-8', timeout=15, check=False)
    if missing_ok and result.returncode == 113:
        return None
    if result.returncode:
        raise ValueError('launchctl could not confirm the requested operation in the current login session.')
    return result.stdout


def quota_loaded(path, argv=None):
    output = launchctl('print', launch_service(), missing_ok=True)
    if output is None:
        return False
    if argv is None:
        raise ValueError('The quota label is loaded without a managed plist. Review it in launchctl.')
    if len(output) > 65536:
        raise ValueError('The loaded quota job could not be verified.')
    origins = re.findall(r'(?m)^[ \t]+path = ([^\r\n]+)$', output)
    programs = re.findall(r'(?m)^[ \t]+program = ([^\r\n]+)$', output)
    blocks = re.findall(r'(?m)^([ \t]+)arguments = \{\n([\s\S]*?)^\1\}\s*$', output)
    if (origins != [str(path)] or programs not in ([], [argv[0]]) or len(blocks) != 1
            or [line.strip() for line in blocks[0][1].splitlines()] != argv):
        raise ValueError('The loaded quota job has an unexpected origin or program arguments.')
    return True


def quota_config(home, state):
    launcher = command_link.installed_launcher(ROOT / 'agent-kit')
    program = [str(launcher), 'usage', 'quota', 'record',
               '--paseo-home', str(home), '--state-dir', str(state)]
    return machine_setup.Snapshot(plistlib.dumps({
        'Label': QUOTA_LABEL, 'ProgramArguments': program, 'StartInterval': 900,
        'EnvironmentVariables': command_link.background_environment(),
        'RunAtLoad': True, 'ProcessType': 'Background',
    }), 0o600)


def quota_plan(home):
    if sys.platform != 'darwin':
        return blocked('The quota LaunchAgent requires a macOS login session.')
    path = quota_destination()
    state = state_directory().absolute()
    before = machine_setup.snapshot(path, private=True)
    try:
        desired = quota_config(home, state)
    except ValueError as error:
        return blocked(str(error))
    if before not in (machine_setup.ABSENT, desired):
        return blocked('A different quota LaunchAgent file exists at the managed path. Review it before changing it.')
    argv = plistlib.loads(desired.data)['ProgramArguments']
    if quota_loaded(path, argv if before == desired else None):
        return 'complete', {'status': 'already installed and loaded'}, None, None
    review = {
        'path': str(path), 'history': str(state / 'usage/quota.jsonl'),
        'effects': ['Load the per-user LaunchAgent and record cached quota once at login and every 15 minutes.'],
        'uninstall': 'agent-kit usage quota uninstall',
    }

    def apply():
        with machine_setup.machine_lock():
            if (quota_config(home, state) != desired or machine_setup.snapshot(path, private=True) != before
                    or quota_loaded(path, argv if before == desired else None)):
                raise ValueError('The quota LaunchAgent changed. Review a new plan.')
            if before == machine_setup.ABSENT:
                machine_setup.atomic_write(path, desired, before)
            launchctl('bootstrap', f'gui/{os.getuid()}', str(path))
            if not quota_loaded(path, argv):
                raise ValueError('The quota LaunchAgent was written but its load was not confirmed. Review a new plan.')
        return {'ok': True, 'status': 'loaded'}

    return 'ready', review, {'plist': hashlib.sha256(desired.data).hexdigest(),
                             'existing': before == desired}, apply


def uninstall(argv):
    parser = argparse.ArgumentParser(prog='agent-kit usage quota uninstall', allow_abbrev=False)
    parser.parse_args(argv)
    if sys.platform != 'darwin':
        parser.error('the quota LaunchAgent requires macOS')
    path = quota_destination()
    with machine_setup.machine_lock():
        before = machine_setup.snapshot(path, private=True)
        if before == machine_setup.ABSENT:
            quota_loaded(path)
            print('The managed quota LaunchAgent is already absent.')
            return 0
        try:
            config = plistlib.loads(before.data)
            program = config['ProgramArguments']
            if (config['Label'] != QUOTA_LABEL or not isinstance(program, list)
                    or any(not isinstance(argument, str) or not argument or argument != argument.strip()
                           or any(ord(char) < 32 for char in argument) for argument in program)):
                raise ValueError()
            default = command_link.default_destination()
            stable_launcher = default.parent.resolve() / default.name
            stable = program[:4] == [str(stable_launcher), 'usage', 'quota', 'record']
            legacy = program[1:6] == ['-B', str(ROOT / 'sync.py'), 'usage', 'quota', 'record']
            if (not (stable and len(program) == 8 or legacy and len(program) == 10)
                    or program[-4::2] != ['--paseo-home', '--state-dir']
                    or any(not Path(program[index]).is_absolute() for index in (0, -3, -1))):
                raise ValueError()
        except (ValueError, KeyError, TypeError, plistlib.InvalidFileException):
            raise ValueError('The quota LaunchAgent file is foreign or belongs to a different kit checkout.') from None
        if quota_loaded(path, program):
            if machine_setup.snapshot(path, private=True) != before:
                raise ValueError('The quota LaunchAgent changed during uninstall.')
            launchctl('bootout', launch_service())
            if quota_loaded(path, program):
                raise ValueError('The quota LaunchAgent is still loaded.')
        machine_setup.atomic_write(path, machine_setup.ABSENT, before)
    print('Removed the managed quota LaunchAgent. Local quota history is retained.')
    return 0


def schedule_plan(guide, provider, requested_timezone=None):
    if provider not in ('claude', 'codex'):
        raise ValueError('Select an available Claude or Codex provider for the weekly schedule.')
    def verified_destination():
        return weekly_usage.verified_recipient(
            guide.rows(*weekly_usage.RECIPIENT_ARGS), lambda identifier: guide.paseo('agent', 'inspect', identifier),
        )

    try:
        timezone = weekly_usage.zone(requested_timezone).key
        destination = verified_destination()
    except ValueError as error:
        return blocked(str(error))
    cli = shutil.which('paseo')
    if not cli or not Path(cli).is_absolute():
        return blocked('The weekly schedule requires a local Paseo CLI at an absolute path.')
    try:
        launcher = command_link.installed_launcher(ROOT / 'agent-kit')
        python = command_link.background_python()
    except ValueError as error:
        return blocked(str(error))
    argv = [str(launcher), 'usage', 'weekly',
            '--paseo-home', str(guide.home), '--recipient', destination, '--timezone', timezone,
            '--paseo-cli', cli]
    if any(re.search(r'[\x00-\x1f\x7f]', value) for value in [python, *argv]):
        return blocked('The weekly schedule requires local paths without control characters.')
    command = f'AGENT_KIT_PYTHON={shlex.quote(python)} exec {shlex.join(argv)}'
    prompt = ('Run the exact local command below once. It handles report collection and approved delivery. '
              'Report its exit status in this run. Do not retry delivery, send messages yourself, or change files.\n\n'
              + shlex.join(['/bin/sh', '-c', command]))
    review = {
        'name': SCHEDULE_NAME, 'cron': CRON, 'timezone': timezone, 'provider': provider,
        'recipient': {'id': destination, 'role': weekly_usage.MAIN_ROLE, 'daemon': str(guide.home)},
        'effects': ['Run usage report, cross-project weekly friction digest, and context audit.',
                    'Send a numeric summary to the approved agent after revalidating its role and full ID.'],
    }

    def lookup():
        return one_named(guide.rows('schedule', 'ls', '--all'), 'name', SCHEDULE_NAME)

    def matches(row):
        identifier = row.get('id')
        if not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', identifier):
            raise ValueError('Paseo returned an invalid weekly schedule ID.')
        details = guide.paseo('schedule', 'inspect', identifier)
        if (not isinstance(details, dict) or details.get('id') != identifier
                or details.get('name') != SCHEDULE_NAME or details.get('status') != 'active'
                or details.get('expiresAt') is not None or details.get('maxRuns') is not None):
            return False
        cadence = details.get('cadence')
        target = details.get('target')
        if not isinstance(cadence, dict) or not isinstance(target, dict) or not isinstance(target.get('config'), dict):
            return False
        config = target['config']
        return (cadence.get('type') == 'cron' and cadence.get('expression') == CRON
                and cadence.get('timezone') == timezone and details.get('prompt') == prompt
                and target.get('type') == 'new-agent' and config.get('provider') == provider
                and config.get('cwd') == str(ROOT) and config.get('archiveOnFinish') is True)

    existing = lookup()
    if existing is not None:
        if matches(existing):
            return 'complete', {**review, 'status': 'already scheduled'}, None, None
        return blocked('A weekly efficiency schedule already exists. Review or remove it in Paseo before recreating it.')

    def apply():
        with guide.reload_lock():
            if (lookup() is not None or verified_destination() != destination
                    or shutil.which('paseo') != cli or weekly_usage.zone(requested_timezone).key != timezone
                    or command_link.installed_launcher(ROOT / 'agent-kit') != launcher
                    or command_link.background_python() != python):
                raise ValueError('The weekly schedule inputs changed. Review a new plan.')
            guide.paseo('schedule', 'create', '--name', SCHEDULE_NAME, '--cron', CRON, '--timezone', timezone,
                        '--provider', provider, '--archive-on-finish', '--cwd', str(ROOT), prompt, timeout=30)
            created = lookup()
            if created is None or not matches(created):
                raise ValueError('Paseo could not verify the created weekly schedule. Inspect its configuration before retrying.')
        return {'ok': True, 'status': 'scheduled'}

    return 'ready', review, {'argv': argv, 'python': python, 'cron': CRON, 'provider': provider}, apply
