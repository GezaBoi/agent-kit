"""Non-interactive setup for an agent in the owner’s Paseo chat."""

import argparse
from dataclasses import dataclass
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Callable

from tools import machine_setup
from tools.orchestrator import bounded_paseo
from tools.setup import supported_version

SCHEMA_VERSION = 1
AGENT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
STEP_NAME = re.compile(r'[a-z][a-z0-9-]*(?:/[1-9][0-9]*)?')
DIGEST = re.compile(r'[0-9a-f]{64}')
INPUT_LIMIT = 64 * 1024
EXTENSIONS = ('orchestrator', 'efficiency')


class SetupStop(ValueError):
    """A message safe to display in the owner’s setup chat."""


@dataclass(frozen=True)
class Step:
    """A reviewable operation. Only ready steps supply a run callback.

    Review is public to the entry point; fingerprint is hashed locally.
    A run callback must guard writes against changes since the planner ran.
    It returns a JSON object with optional ok, stop and recovery fields.
    """

    summary: str
    state: str
    review: dict
    fingerprint: object = None
    run: Callable[[], dict] | None = None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def read_inputs():
    if sys.stdin.isatty():
        raise SetupStop('Pass the setup interview as JSON on stdin from the setup entry point.')
    raw = sys.stdin.buffer.read(INPUT_LIMIT + 1)
    if len(raw) > INPUT_LIMIT:
        raise SetupStop('The setup interview exceeds the supported input size.')
    try:
        data = json.loads(raw, object_pairs_hook=machine_setup.unique_object)
        canonical(data)
    except (ValueError, RecursionError):
        raise SetupStop('Pass a valid setup interview JSON object on stdin.') from None
    if not isinstance(data, dict) or set(data) - {'technical_level', 'owner_name', 'providers', 'projects', 'extensions'}:
        raise SetupStop('The setup interview contains unrecognized fields.')
    if data.get('technical_level') not in ('technical', 'non-technical'):
        raise SetupStop('Choose technical or non-technical for technical_level in the setup chat.')
    owner = data.get('owner_name')
    if (not isinstance(owner, str) or not owner.strip() or len(owner) > 160
            or any(ord(char) < 32 or ord(char) == 127 for char in owner)):
        raise SetupStop('Provide a nonempty display name on one line for owner_name in the setup chat.')
    providers = data.get('providers')
    if (not isinstance(providers, list) or not providers
            or any(name not in machine_setup.PROVIDERS for name in providers)
            or len(set(providers)) != len(providers)):
        raise SetupStop('Select one or both available providers in the setup chat.')
    projects = data.get('projects', [])
    if not isinstance(projects, list) or len(projects) > 20:
        raise SetupStop('Pass projects as an array of up to 20 local Git folders.')
    for project in projects:
        if not isinstance(project, dict) or set(project) != {'path'}:
            raise SetupStop('Each project must contain its local Git folder in path.')
        path = project['path']
        if not isinstance(path, str) or not path.startswith('/') or '\0' in path:
            raise SetupStop('Use absolute local Git folder paths for projects.')
    extensions = data.get('extensions', {})
    if (not isinstance(extensions, dict) or set(extensions) - set(EXTENSIONS)
            or any(not isinstance(value, dict) for value in extensions.values())):
        raise SetupStop('Pass extension settings as objects keyed by orchestrator or efficiency.')
    return {
        'technical_level': data['technical_level'], 'owner_name': owner.strip(),
        'providers': [name for name in machine_setup.PROVIDERS if name in providers],
        'projects': projects, 'extensions': extensions,
    }


class Session:
    def __init__(self, guide, inputs, checks):
        self.guide = guide
        self.runner = guide.sync_runner
        self.inputs = inputs
        self.checks = checks
        available = {row['id'] for row in checks['providers'] if row['available']}
        if set(inputs['providers']) - available:
            raise SetupStop('A selected provider is unavailable on the setup daemon. Review the selection and replan.')

    def planners(self):
        planners = {}
        for extension in EXTENSIONS:
            module_name = f'tools.setup_{extension}'
            try:
                module = importlib.import_module(module_name)
            except ModuleNotFoundError as error:
                if error.name != module_name:
                    raise
                continue
            for name, planner in module.steps(self).items():
                if not STEP_NAME.fullmatch(name) or name in planners or not callable(planner):
                    raise SetupStop('A setup extension registered an invalid or duplicate step.')
                planners[name] = planner
        return planners

    def project(self, index):
        """Return the Git root and common Git directory for a one-based project."""
        projects = self.inputs['projects']
        if not 1 <= index <= len(projects):
            raise SetupStop('Choose a project from the setup interview.')
        try:
            return self.runner.identity(Path(projects[index - 1]['path']))
        except (OSError, ValueError, subprocess.SubprocessError):
            raise SetupStop('Choose an accessible local Git folder for this project and replan.') from None

    def approval(self, name, step):
        paths, backup_root = machine_setup.locations()
        return hashlib.sha256(canonical({
            'schema_version': SCHEMA_VERSION, 'step': name,
            'summary': step.summary, 'review': step.review, 'state': step.fingerprint,
            'interview': self.inputs, 'agent': os.environ['PASEO_AGENT_ID'],
            'cli_version': self.checks['cli_version'], 'daemon_version': self.checks['daemon_version'],
            'paseo_cli': shutil.which('paseo'), 'home': str(self.guide.home),
            'kit': str(Path(__file__).resolve().parents[1]),
            'kit_paths': [str(path.absolute()) for path in self.runner.locations()],
            'config_paths': {key: str(path) for key, path in paths.items()}, 'backup_root': str(backup_root),
        })).hexdigest()

    def describe(self, name, planner):
        try:
            step = planner()
        except SetupStop as error:
            step = Step('Review this step before continuing setup.', 'blocked', {'stop': str(error)})
        except (ValueError, OSError, subprocess.SubprocessError, RecursionError):
            step = Step('Review this step before continuing setup.', 'blocked',
                        {'stop': 'Could not verify local state for this step. Check its configuration and replan.'})
        view = {'id': name, 'summary': step.summary, 'state': step.state, 'review': step.review}
        if step.state == 'ready' and callable(step.run):
            view['approval'] = self.approval(name, step)
        elif step.state not in ('complete', 'blocked') or step.run is not None:
            raise SetupStop('A setup extension returned an invalid step.')
        return step, view

    def plan(self):
        return {'steps': [self.describe(name, planner)[1] for name, planner in self.planners().items()]}

    def apply(self, name, approval):
        planner = self.planners().get(name)
        if planner is None:
            raise SetupStop('This step is unavailable. Run setup plan again.')
        step, view = self.describe(name, planner)
        if view.get('approval') != approval:
            raise SetupStop('The approval does not match the current step. Generate a new plan and review it in chat.')
        return step.run()


def preflight(guide):
    result = {
        'ok': False, 'schema_version': SCHEMA_VERSION, 'action': 'preflight',
        'cli_version': None, 'daemon_version': None, 'providers': [],
        'gh_available': shutil.which('gh') is not None,
    }

    def stop(message):
        return {**result, 'stop': message}

    agent = os.environ.get('PASEO_AGENT_ID', '')
    if not AGENT_ID.fullmatch(agent):
        return stop('Open an agent chat on the machine being set up and invoke the setup entry point there.')
    if 'PASEO_HOST' in os.environ:
        return stop('Open the setup agent on the target machine with local Paseo targeting and PASEO_HOST unset.')
    if not shutil.which('git'):
        return stop('Install Git on the setup machine and rerun preflight in the setup chat.')
    try:
        cli = bounded_paseo(['paseo', '--version'], 'Paseo CLI version', env=guide.env).decode().strip()
    except (ValueError, UnicodeError):
        cli = None
    if not supported_version(cli):
        return stop('Install or update the Paseo CLI to 0.20.0 or later and rerun preflight.')
    result['cli_version'] = cli

    try:
        status = guide.paseo('status')
    except ValueError:
        status = None
    if (not isinstance(status, dict) or status.get('connectedDaemon') != 'reachable'
            or status.get('localDaemon') != 'running' or not supported_version(status.get('daemonVersion'))):
        return stop('Start or update the local Paseo daemon for this chat to 0.20.0 or later, then rerun preflight.')
    result['daemon_version'] = status['daemonVersion']
    try:
        current = guide.paseo('agent', 'inspect', agent)
    except ValueError:
        current = None
    current = {key.lower(): value for key, value in current.items()} if isinstance(current, dict) else {}
    if (current.get('id') != agent or current.get('archived')
            or current.get('archivedat') or current.get('archived_at')):
        return stop('The selected local daemon could not verify this setup agent. Reopen the setup chat on the target daemon.')

    try:
        rows = guide.paseo('provider', 'ls')
        if isinstance(rows, dict):
            rows = rows.get('providers')
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError
    except ValueError:
        return stop('Paseo provider availability could not be verified. Check provider setup and rerun preflight.')
    result['providers'] = [
        {'id': name, 'available': any(row.get('provider', row.get('id')) == name and machine_setup.advertised(row)
                                      for row in rows),
         'cli_available': shutil.which(name) is not None}
        for name in machine_setup.PROVIDERS
    ]
    if not any(provider['available'] for provider in result['providers']):
        return stop('Enable Claude or Codex on this Paseo daemon and rerun preflight.')
    return {**result, 'ok': True}


def main(argv, guide):
    action = argv[0]
    parser = argparse.ArgumentParser(prog=f'agent-kit setup {action}', allow_abbrev=False)
    parser.add_argument('--json', action='store_true', required=action != 'apply',
                        help='emit a machine-readable result')
    if action == 'apply':
        parser.add_argument('step', metavar='STEP')
        parser.add_argument('--approve', required=True, metavar='DIGEST', help='approval from the reviewed step')
    args = parser.parse_args(argv[1:])
    if action == 'preflight':
        result = preflight(guide)
    else:
        result = {'schema_version': SCHEMA_VERSION, 'action': action, 'ok': False}
        try:
            if action == 'apply':
                if not STEP_NAME.fullmatch(args.step) or not DIGEST.fullmatch(args.approve):
                    raise SetupStop('Pass a valid step name and its approval digest from setup plan.')
                result['step'] = args.step
            inputs = read_inputs()
            checks = preflight(guide)
            if not checks['ok']:
                raise SetupStop(checks['stop'])
            session = Session(guide, inputs, checks)
            details = session.plan() if action == 'plan' else session.apply(args.step, args.approve)
            result.update({'ok': True, **details})
        except SetupStop as error:
            result['stop'] = str(error)
        except (ValueError, OSError, subprocess.SubprocessError, RecursionError):
            result['stop'] = 'Setup could not verify completion. Check local state and generate a new plan before retrying.'
    print(json.dumps(result, indent=2))
    return 0 if result['ok'] else 2
