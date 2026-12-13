"""Non-interactive setup for an agent in the owner’s Paseo chat."""

import argparse
import json
import os
import re
import shutil

from tools import machine_setup
from tools.orchestrator import bounded_paseo
from tools.setup import supported_version

SCHEMA_VERSION = 1
AGENT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')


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
        current = guide.paseo('inspect', agent)
    except ValueError:
        current = None
    if (not isinstance(current, dict) or current.get('id') != agent or current.get('archived')
            or current.get('archivedAt') or current.get('archived_at')):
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
    parser = argparse.ArgumentParser(prog='agent-kit setup preflight', allow_abbrev=False)
    parser.add_argument('--json', action='store_true', required=True, help='emit a machine-readable result')
    parser.parse_args(argv[1:])
    result = preflight(guide)
    print(json.dumps(result, indent=2))
    return 0 if result['ok'] else 2
