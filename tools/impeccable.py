"""Run the optional machine-managed Impeccable release."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from tools import machine, machine_setup

SKILL_VERSION = '4.13.11'
ENGINE_VERSION = '0.1.46'
HOOK_LIMIT = 4 * 1024 * 1024
CLI_FILES = ('package.json', 'cli/bin/cli.js', 'skill/scripts/engine-checksums.txt')
ENGINE = 'engine/impeccable'
PATCH_PATH = re.compile(r'^\*\*\* (?:Add|Update) File: (.+)$')
PATCH_LINE_BREAK = re.compile(r'[\r\n\u2028\u2029]')
GIT_OVERRIDES = ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')


def install_root():
    return machine.config_dir().absolute() / 'impeccable'


def runner_env(root, skill, provider=None):
    env = {
        **os.environ,
        'DO_NOT_TRACK': '1',
        'IMPECCABLE_NO_TELEMETRY': '1',
        'IMPECCABLE_NO_UPDATE_CHECK': '1',
        'IMPECCABLE_HOME': str(root / 'home'),
        'IMPECCABLE_BIN': str(root / ENGINE),
        'IMPECCABLE_SKILL_DIR': str(skill),
        'IMPECCABLE_ENGINE_MANIFEST': str(root / CLI_FILES[2]),
        'IMPECCABLE_CLI_VERSION': SKILL_VERSION,
        'IMPECCABLE_SELF': 'agent-kit impeccable',
    }
    if provider:
        env['IMPECCABLE_PROVIDER_ID'] = 'claude-code' if provider == 'claude' else 'codex'
    return env


def installed_command(provider=None, *, hook=False):
    root = install_root()
    machine_setup.check_private_directory(root)
    machine_setup.check_private_directory(root / 'home')
    receipt = machine_setup.json_object(
        machine_setup.snapshot(root / 'install.json', private=True).data, 'Impeccable install receipt')
    if (receipt.get('version') != SKILL_VERSION or receipt.get('engine') != ENGINE_VERSION
            or not isinstance(receipt.get('skills'), dict) or not receipt['skills']
            or not isinstance(receipt.get('files'), dict)):
        raise ValueError('invalid Impeccable install receipt')
    skill = Path(receipt['skills'][provider or next(iter(receipt['skills']))])
    files = (ENGINE,) if hook else (*CLI_FILES, ENGINE)
    for name in files:
        installed = machine_setup.snapshot(root / name)
        if installed.data is None or installed.fingerprint() != receipt['files'].get(name):
            raise ValueError('managed Impeccable file changed')
    env = runner_env(root, skill, provider)
    if hook:
        env['IMPECCABLE_HOOK_HARNESS'] = provider
        return [str(root / ENGINE), 'hook'], env
    node = Path(receipt['node'])
    if not node.is_absolute() or not node.is_file() or not os.access(node, os.X_OK):
        raise ValueError('managed Impeccable Node executable is unavailable')
    return [str(node), str(root / CLI_FILES[1])], env


def main(argv, provider=None):
    if (argv and (argv[0] in {'install', 'update', 'uninstall', 'hook', 'hook-before-edit', 'login'}
                  or (argv[0] in {'hooks', 'hook-admin'} and argv[1:2] in (['on'], ['off'], ['reset']))
                  or (argv[0] == 'doctor' and '--fix' in argv[1:]))):
        print('Manage the kit’s Impeccable installation and hook wiring through guided setup.', file=sys.stderr)
        return 2
    try:
        command, env = installed_command(provider)
        # Node flags can load external code before the pinned entrypoint.
        env.pop('NODE_OPTIONS', None)
        env.pop('NODE_PATH', None)
        if argv[:1] == ['context']:
            # Upstream context can repair hook manifests when a project has
            # prior local consent. Guided setup owns this installation's wiring.
            env['IMPECCABLE_HOOK_DISABLED'] = '1'
        os.execve(command[0], [*command, *argv], env)
    except (OSError, ValueError, KeyError, TypeError):
        print('The managed Impeccable installation is missing or changed. Review guided setup.', file=sys.stderr)
        return 2


def event_in_worktree(event, git, identity):
    if (not isinstance(event, dict) or event.get('hook_event_name') not in ('PostToolUse', 'Stop')
            or any(name in os.environ for name in GIT_OVERRIDES)):
        return False
    cwd = Path(event['cwd'])
    if not cwd.is_absolute():
        return False
    cwd = cwd.resolve(strict=True)
    root, common = identity(cwd, git_executable=git)
    if (not cwd.is_dir() or not cwd.is_relative_to(root)
            or identity(Path.cwd(), git_executable=git) != (root, common)):
        return False
    tool_input = event.get('tool_input')
    if not isinstance(tool_input, dict):
        tool_input = {}
    paths = [event.get('file_path'), tool_input.get('file_path'), tool_input.get('path')]
    if event.get('tool_name') == 'apply_patch' and isinstance(tool_input.get('command'), str):
        for line in PATCH_LINE_BREAK.split(tool_input['command']):
            match = PATCH_PATH.fullmatch(line)
            if match:
                paths.append(match[1].strip())
    if any(path is not None and (not isinstance(path, str)
                                or not (cwd / path).resolve().is_relative_to(root)) for path in paths):
        return False
    context = machine.project_context(cwd, git_executable=git)
    design = context['overlay'].get('design', {})
    return context['id'] == str(common) and isinstance(design, dict) and design.get('impeccable') is True


def hook(provider, git, identity):
    try:
        raw = sys.stdin.buffer.read(HOOK_LIMIT + 1)
        if not Path(git).is_absolute() or len(raw) > HOOK_LIMIT or not event_in_worktree(json.loads(raw), git, identity):
            return 0
        command, env = installed_command(provider, hook=True)
        return subprocess.run(command, input=raw, env=env).returncode
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
        return 0
