"""Run the optional machine-managed Impeccable release."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tomllib

from tools import board_store, design_enrollment, machine, machine_setup

SKILL_VERSION = '4.13.11'
ENGINE_VERSION = '0.1.46'
HOOK_LIMIT = 4 * 1024 * 1024
CLI_FILES = ('package.json', 'cli/bin/cli.js', 'skill/scripts/engine-checksums.txt')
ENGINE = 'engine/impeccable'
PATCH_FILE = re.compile(r'^\*\*\* (Add|Update|Delete) File: (.+)$')
GIT_OVERRIDES = ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')


def install_root():
    return machine.config_dir().absolute() / 'impeccable'


def node_identity(executable):
    executable = Path(executable)
    if not executable.is_absolute():
        raise ValueError('the approved Node executable path must be absolute')
    resolved = executable.resolve(strict=True)
    info = resolved.stat()
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise ValueError('the approved Node executable is unavailable')
    return {'path': str(executable), 'resolved': str(resolved), 'device': info.st_dev, 'inode': info.st_ino,
            'mode': info.st_mode, 'size': info.st_size, 'mtime_ns': info.st_mtime_ns, 'ctime_ns': info.st_ctime_ns}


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
    node = receipt['node']
    if node_identity(node['path']) != node:
        raise ValueError('the approved Node executable changed')
    return [node['resolved'], str(root / CLI_FILES[1])], env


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


def patch_paths(command):
    """Collect all paths in a native apply_patch envelope, without running it."""
    if not isinstance(command, str):
        raise ValueError('missing apply_patch command')
    command = command.replace('\r\n', '\n')
    if any(char in command for char in ('\r', '\u2028', '\u2029')):
        raise ValueError('unsupported apply_patch line separator')
    lines = command.strip().split('\n')
    if lines[0].rstrip() != '*** Begin Patch' or lines[-1].strip() != '*** End Patch':
        raise ValueError('invalid apply_patch envelope')
    paths = []
    kind, body, moved, eof, context = None, False, False, False, False
    for line in lines[1:-1]:
        marker = PATCH_FILE.fullmatch(line)
        if marker:
            if context or (kind in ('Add', 'Update') and not body and not moved):
                raise ValueError('empty apply_patch hunk')
            kind, body, moved, eof, context = marker[1], False, False, False, False
            paths.append(marker[2].strip())
        elif line.startswith('*** Move to: ') and kind == 'Update' and not (body or moved or context):
            moved = True
            paths.append(line.removeprefix('*** Move to: ').strip())
        elif kind == 'Add' and line.startswith('+'):
            body = True
        elif kind == 'Update' and not eof:
            if line == '*** End of File' and body and not context:
                eof = True
            elif (line == '@@' or line.startswith('@@ ')) and not context:
                context = True
            elif line.startswith(('+', '-', ' ')) and not line.lstrip().startswith('***'):
                body = True
                context = False
            else:
                raise ValueError('unknown apply_patch update line')
        elif line:
            raise ValueError('unknown apply_patch directive')
    if (not paths or context or (kind in ('Add', 'Update') and not body and not moved)
            or any(not path or '://' in path for path in paths)):
        raise ValueError('missing or unsupported apply_patch paths')
    return paths


def codex_trusts(root):
    config = machine_setup.locations()[0]['codex']
    if config.is_relative_to(root):
        return False
    data = machine_setup.snapshot(config).data
    if data is None:
        return False
    projects = tomllib.loads(data.decode()).get('projects')
    project = projects.get(str(root)) if isinstance(projects, dict) else None
    return isinstance(project, dict) and project.get('trust_level') == 'trusted'


def event_in_worktree(event, provider, git, identity):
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
    if event.get('tool_name') == 'apply_patch':
        paths.extend(patch_paths(tool_input.get('command')))
    if any(path is not None and (not isinstance(path, str)
                                or not (cwd / path).resolve().is_relative_to(root)) for path in paths):
        return False
    context = machine.project_context(cwd, git_executable=git)
    overlay = context['overlay']
    design = overlay.get('design', {})
    return (context['id'] == str(common) and isinstance(design, dict) and design.get('impeccable') is True
            and not board_store.board_directory().is_relative_to(root)
            and design_enrollment.recorded_choice(common, overlay) == 'Yes'
            and (provider != 'codex' or codex_trusts(root)))


def hook(provider, git, identity):
    try:
        raw = sys.stdin.buffer.read(HOOK_LIMIT + 1)
        if (not Path(git).is_absolute() or len(raw) > HOOK_LIMIT
                or not event_in_worktree(json.loads(raw), provider, git, identity)):
            return 0
        command, env = installed_command(provider, hook=True)
        return subprocess.run(command, input=raw, env=env).returncode
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
        return 0
