"""Plan and publish the optional Impeccable install through the setup journal."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
import zipfile

from tools import board_store, command_link, impeccable, machine_setup
from tools.impeccable_files import CLAUDE_AGENTS, CODEX_FILES, SKILL_FILES
from tools.setup_agent import BuiltinSteps, SetupStop, Step

NAME = 'impeccable-install'
VERSION = impeccable.SKILL_VERSION
ENGINE_VERSION = impeccable.ENGINE_VERSION
SKILL_URL = f'https://github.com/pbakaus/impeccable/releases/download/skill-v{VERSION}/universal.zip'
SKILL_SUM = '40b0df40318a0ab6be0d5665aa03700ee8e214ac806c8d27a798ada4ceddfcc5'
CLI_URL = f'https://registry.npmjs.org/impeccable/-/impeccable-{VERSION}.tgz'
CLI_SUM = '7w0rV6XECFj+ku7ukBWKCAV20gh0BIIyHu1cnvORRFFN+AzwG5lmKYd0l0sb/bhGGrHix0ArgRbleLAz+xyMfQ=='
ENGINE_SUMS = {
    'darwin-arm64': 'wJvHND86TRVNUSRjzWydNVmcoT8CAAWy4eoI6R9GM61x8lWUqTXfmHhqpwqFNx5NwNokq3ZCCZgNj1cMCh5Qrg==',
    'darwin-x64': 'lEt5gL1ba8QoP/JvBZ+GaQitFqwHcwl274FptND+pyirKaxra506KmWfh8iijYgXVr/UCsoyc798jveqBEwQTQ==',
    'linux-arm64': 'mn1Hwai9cX3MRtGJD+ksPizT9R45GNqXEDIcEGX8Sq/Rvrd/bXixZjfmvBWFgy1kftzRxTyvNxc7D72td1mlvA==',
    'linux-x64': 'jFbFp2+0qMLWESimF+Pr9nUUTHKH/AjgmgY1rVTK/aokptQN+eqXEQ+W+T/K3eIUYpH8seJqkmCldDwAr1VDEA==',
}
MAX_ARTIFACT = 48 * 1024 * 1024
LAUNCHER = 'scripts/impeccable'
RECEIPT = 'impeccable-receipt'


def steps(session):
    options = session.inputs['extensions'].get('impeccable', {})
    if options.keys() - {'enabled'} or type(options.get('enabled', False)) is not bool:
        raise SetupStop('Use a boolean enabled setting for the Impeccable extension.')
    return {NAME: lambda: plan(session)} if options.get('enabled') else {}


def skill_dirs(config):
    return {
        'claude': config['claude'].parent / 'skills/impeccable',
        'codex': Path.home() / '.agents/skills/impeccable',
    }


def skill_files(provider):
    return SKILL_FILES if provider == 'claude' else [*SKILL_FILES, *CODEX_FILES]


def skill_key(provider, name):
    return 'impeccable-' + provider + '-' + name.replace('/', '~')


def journal_targets(config):
    root = impeccable.install_root()
    result = {f'impeccable-runtime-{index}': root / name
              for index, name in enumerate((*impeccable.CLI_FILES, impeccable.ENGINE))}
    result.update({
        RECEIPT: root / 'install.json',
        'impeccable-claude-hooks': config['claude'],
        'impeccable-codex-hooks': config['codex'].with_name('hooks.json'),
    })
    for provider, directory in skill_dirs(config).items():
        result.update({skill_key(provider, name): directory / name for name in skill_files(provider)})
    result.update({skill_key('claude', f'agents/{name}'): config['claude'].parent / 'agents' / name
                   for name in CLAUDE_AGENTS})
    return result


def target_platform():
    arch = {'arm64': 'arm64', 'aarch64': 'arm64', 'x86_64': 'x64', 'amd64': 'x64'}.get(platform.machine().lower())
    return f'{sys.platform}-{arch}'


def sources(target):
    package = f'cli-{target}'
    return {
        'skill': {'url': SKILL_URL, 'sha256': SKILL_SUM},
        'npm_entrypoint': {'url': CLI_URL, 'sha512': CLI_SUM},
        'engine': {'url': f'https://registry.npmjs.org/@impeccable/{package}/-/{package}-{ENGINE_VERSION}.tgz',
                   'sha512': ENGINE_SUMS[target]},
    }


def download(source):
    try:
        with urllib.request.urlopen(source['url'], timeout=30) as response:
            payload = response.read(MAX_ARTIFACT + 1)
    except urllib.error.HTTPError as error:
        raise SetupStop(f'An Impeccable download returned HTTP {error.code}. Replan before retrying.') from None
    except OSError:
        raise SetupStop('Could not reach an Impeccable download source. Check access to GitHub Releases and npm, then replan.') from None
    if 'sha256' in source:
        actual = hashlib.sha256(payload).hexdigest()
        expected = source['sha256']
    else:
        actual = base64.b64encode(hashlib.sha512(payload).digest()).decode('ascii')
        expected = source['sha512']
    if len(payload) > MAX_ARTIFACT or actual != expected:
        raise SetupStop('An Impeccable download failed its pinned integrity check. Check the release source and replan.')
    return payload


def npm_files(payload, names):
    with tarfile.open(fileobj=io.BytesIO(payload), mode='r:gz') as archive:
        result = {}
        for name in names:
            member = archive.getmember(f'package/{name}')
            if not member.isfile() or not 0 < member.size <= MAX_ARTIFACT:
                raise ValueError('invalid pinned npm member')
            with archive.extractfile(member) as content:
                result[name] = content.read()
        return result


def verified_runtime(downloads, target):
    cli = npm_files(download(downloads['npm_entrypoint']), impeccable.CLI_FILES)
    package = json.loads(cli['package.json'])
    if (package['version'] != VERSION or package['bin']['impeccable'] != impeccable.CLI_FILES[1]
            or package['optionalDependencies'][f'@impeccable/cli-{target}'] != ENGINE_VERSION):
        raise ValueError('unexpected pinned npm metadata')
    member = 'bin/impeccable'
    engine = npm_files(download(downloads['engine']), (member,))[member]
    manifest_line = f'{ENGINE_VERSION} impeccable-{target} {hashlib.sha256(engine).hexdigest()}'.encode()
    if manifest_line not in cli[impeccable.CLI_FILES[2]].splitlines():
        raise SetupStop('The pinned engine did not match the entrypoint’s engine checksum manifest.')
    return {**cli, impeccable.ENGINE: engine}


def runner(root, launcher, background):
    # Use the approved Python entry point independently of the hook's project and shell.
    environment = {
        'AGENT_KIT_CONFIG_HOME': str(root.parent),
        **background,
    }
    assignments = ' '.join(f'{name}={shlex.quote(value)}' for name, value in environment.items())
    return f'{assignments} exec {shlex.quote(str(launcher))}'


def hooks_for(provider, command, git):
    state = shlex.quote(str(board_store.board_directory().parents[1]))
    command = f'XDG_STATE_HOME={state} {command} _impeccable-hook {provider} {shlex.quote(git)}'
    if provider == 'codex':
        codex_home = shlex.quote(str(machine_setup.locations()[0]['codex'].parent))
        command = f'CODEX_HOME={codex_home} {command}'
    command = shlex.join(['/bin/sh', '-c', command])
    edit = 'Edit|Write' if provider == 'claude' else 'Edit|Write|apply_patch'
    return {
        'PostToolUse': [{'matcher': edit, 'hooks': [{'type': 'command', 'command': command, 'timeout': 5}]}],
        'Stop': [{'hooks': [{'type': 'command', 'command': command, 'timeout': 30}]}],
    }


def hook_settings(before, provider, command, git, *, installed=False):
    settings = machine_setup.json_object(before.data, 'provider hook settings')
    hooks = settings.setdefault('hooks', {})
    if not isinstance(hooks, dict):
        raise SetupStop('Repair the provider’s hooks settings before applying Impeccable.')
    for event, managed in hooks_for(provider, command, git).items():
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list) or not all(isinstance(group, dict) for group in groups):
            raise SetupStop('Repair the provider’s hook event entries before applying Impeccable.')
        if installed:
            if managed[0] not in groups:
                raise SetupStop('The managed Impeccable hook changed. Reconcile the files before continuing.')
        elif managed[0] in groups:
            raise SetupStop('An Impeccable hook already uses the managed command. Review the earlier setup backup.')
        else:
            groups.extend(managed)
    return machine_setup.Snapshot(machine_setup.json_bytes(settings), 0o600 if before.mode is None else before.mode)


def skill_payload(archive, provider, directory, runner_command):
    prefix = '.claude' if provider == 'claude' else '.agents'
    prefix += '/skills/impeccable/'
    names = [name for name in archive.namelist() if name.startswith(prefix)
             and not name.endswith('/') and name != prefix + 'scripts/impeccable.cmd']
    if sorted(names) != sorted(prefix + name for name in skill_files(provider)):
        raise ValueError('unexpected pinned skill inventory')
    if archive.read(prefix + 'scripts/VERSION').decode().strip() != ENGINE_VERSION:
        raise ValueError('unexpected skill engine version')
    for name in skill_files(provider):
        info = archive.getinfo(prefix + name)
        if stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG) or info.file_size > MAX_ARTIFACT:
            raise ValueError('invalid pinned skill member')
        content = archive.read(info)
        if name == 'SKILL.md':
            front_matter = content.split(b'---', 2)
            version = f'\nversion: {VERSION}\n' if provider == 'claude' else f'\nmetadata:\n  version: {VERSION}\n'
            if len(front_matter) != 3 or not content.startswith(b'---\n') or version.encode() not in front_matter[1]:
                raise SetupStop('The pinned skill bundle has unexpected version metadata for ' + provider + '.')
            hint = f' (on Windows without `sh`, call `{prefix}{LAUNCHER}.cmd`)'
            content = content.replace(hint.encode(), b'')
            content = content.replace(f'{prefix}{LAUNCHER}'.encode(),
                                      shlex.quote(str(directory / LAUNCHER)).encode())
        elif name == LAUNCHER:
            command = f'{runner_command} _impeccable-skill {provider} "$@"'
            content = f'#!/bin/sh\n{command}\n'.encode()
        yield skill_key(provider, name), machine_setup.Snapshot(content, 0o700 if name == LAUNCHER else 0o600)
    if provider == 'claude':
        for name in CLAUDE_AGENTS:
            data = archive.read(f'.claude/agents/{name}')
            yield skill_key(provider, f'agents/{name}'), machine_setup.Snapshot(data, 0o600)


def check_skill_dir(directory, allowed):
    try:
        with machine_setup.directory_fd(directory) as fd:
            entries = os.listdir(fd)
    except FileNotFoundError:
        return
    for entry in entries:
        children = [name.split('/', 1)[1] for name in allowed if name.startswith(entry + '/')]
        if children:
            check_skill_dir(directory / entry, children)
        elif entry not in allowed:
            raise SetupStop('An unmanaged Impeccable skill already exists. Keep it or move it aside before setup.')


def plan(session):
    config, _ = machine_setup.locations()
    root = impeccable.install_root()
    providers = session.inputs['providers']
    directories = {provider: skill_dirs(config)[provider] for provider in providers}
    journal, targets = BuiltinSteps(session).file_journal()
    target = target_platform()
    if target not in ENGINE_SUMS:
        raise SetupStop('The pinned Impeccable install supports macOS and Linux on arm64 and x64.')
    node = shutil.which('node')
    if not node:
        raise SetupStop('Impeccable needs Node.js 18.19 or later on PATH. Install Node and replan.')
    node = impeccable.node_identity(Path(node).absolute())
    git_path = shutil.which('git')
    if not git_path:
        raise SetupStop('Git is unavailable for the managed Impeccable hooks. Restore it and replan.')
    if not Path(git_path).is_absolute():
        raise SetupStop('Select Git from an absolute PATH directory before setting up Impeccable.')
    git = git_path
    try:
        launcher = command_link.installed_launcher(Path(__file__).resolve().parents[1] / 'agent-kit')
        background = command_link.background_environment()
        command = runner(root, launcher, background)
    except ValueError as error:
        raise SetupStop(str(error)) from None
    downloads = sources(target)
    review = {
        'skill_release': VERSION, 'engine_version': ENGINE_VERSION, 'sources': downloads,
        'private_install': str(root), 'private_home': str(root / 'home'), 'node': node, 'git': git,
        'command_link': str(launcher), 'python': background['AGENT_KIT_PYTHON'],
        'providers': {provider: {'skill': str(directory), 'hooks': str(targets[f'impeccable-{provider}-hooks']),
                                 'events': list(hooks_for(provider, command, git))}
                      for provider, directory in directories.items()},
        'hook_scope': 'User hooks require an effective design.impeccable = true and the project owner’s Yes in Work Board.',
        'detector_fallback': 'Run agent-kit impeccable detect on changed UI files before finishing.',
        'environment': 'Telemetry and update checks are off for managed Impeccable invocations.',
        'rollback': 'Setup backs up all published files. The private runtime home is retained.',
    }
    if 'codex' in providers:
        review['codex_trust'] = ('Codex user settings must trust the current worktree. '
                                 'Separately approve the exact user hooks in /hooks.')
    if 'claude' in providers:
        review['claude_sources'] = 'Use SDK settings sources user, project, and local.'
        review['providers']['claude']['agents'] = str(config['claude'].parent / 'agents')
    summary = 'Install pinned Impeccable skills, CLI and design hooks for the selected providers.'
    try:
        machine_setup.check_private_directory(root)
        machine_setup.check_private_directory(root / 'home')
    except FileNotFoundError:
        pass
    receipt = machine_setup.snapshot(targets[RECEIPT], private=True)
    skill_names = {skill_key(provider, name) for provider in providers for name in skill_files(provider)}
    if 'claude' in providers:
        skill_names.update(skill_key('claude', f'agents/{name}') for name in CLAUDE_AGENTS)
    hook_names = {f'impeccable-{provider}-hooks': provider for provider in providers}
    runtime_names = {f'impeccable-runtime-{index}': name
                     for index, name in enumerate((*impeccable.CLI_FILES, impeccable.ENGINE))}
    result = {'backup_stamp': None}
    try:
        machine_setup.check_pending(journal, targets, skill_names | runtime_names.keys() | hook_names.keys() | {RECEIPT},
                                    result)
    except machine_setup.SetupError:
        stamp = result['backup_stamp']
        if not stamp:
            raise
        return Step(summary, 'blocked', {
            **review, 'stop': 'An Impeccable setup backup may be incomplete. Review rollback before retrying.',
            'recovery': BuiltinSteps.rollback_instruction(stamp),
        })
    managed = {name: machine_setup.snapshot(targets[name]) for name in sorted(skill_names | runtime_names.keys())}
    hook_before = {name: machine_setup.snapshot(targets[name]) for name in hook_names}
    for provider, directory in directories.items():
        check_skill_dir(directory, skill_files(provider))
    hook_after = {name: hook_settings(hook_before[name], provider, command, git, installed=receipt.data is not None)
                  for name, provider in hook_names.items()}
    if receipt.data is not None:
        saved = machine_setup.json_object(receipt.data, 'Impeccable install receipt')
        if (saved.get('skills') != {provider: str(directory) for provider, directory in directories.items()}
                or saved.get('version') != VERSION or saved.get('engine') != ENGINE_VERSION
                or not isinstance(saved.get('node'), dict)
                or impeccable.node_identity(saved['node'].get('path', '')) != saved['node']
                or saved.get('managed') != {name: snapshot.fingerprint() for name, snapshot in managed.items()}):
            raise SetupStop('The managed Impeccable install has changed. Review its original setup rollback.')
        return Step(summary, 'complete', {**review, 'node': saved['node']})
    if any(snapshot.data is not None for snapshot in managed.values()):
        raise SetupStop('An earlier Impeccable setup has files without a receipt. Review its guarded rollback first.')
    fingerprint = {
        'runner': command,
        'before': {name: snapshot.fingerprint() for name, snapshot in {**managed, **hook_before}.items()},
        'hooks': {name: snapshot.fingerprint() for name, snapshot in hook_after.items()},
        'targets': {name: str(targets[name]) for name in (*managed, *hook_before, RECEIPT)},
    }

    def run():
        env = impeccable.runner_env(root, next(iter(directories.values())))
        env.pop('NODE_OPTIONS', None)
        try:
            if impeccable.node_identity(node['path']) != node:
                raise SetupStop('The selected Node executable changed during approval. Replan before retrying.')
            version = subprocess.run([node['resolved'], '--version'], env=env, capture_output=True, timeout=5, check=True)
            node_version = tuple(map(int, version.stdout.decode().strip().removeprefix('v').split('.')))
        except SetupStop:
            raise
        except (OSError, ValueError, subprocess.SubprocessError):
            raise SetupStop('Could not verify the selected Node executable. Restore Node 18.19 or later and replan.') from None
        if node_version < (18, 19, 0):
            raise SetupStop('Impeccable needs Node.js 18.19 or later on PATH. Update Node and replan.')
        try:
            runtime = verified_runtime(downloads, target)
            with zipfile.ZipFile(io.BytesIO(download(downloads['skill']))) as archive:
                payload = dict(entry for provider, directory in directories.items()
                               for entry in skill_payload(archive, provider, directory, command))
            payload.update({name: machine_setup.Snapshot(runtime[file], 0o700 if file == impeccable.ENGINE else 0o600)
                            for name, file in runtime_names.items()})
        except SetupStop:
            raise
        except (OSError, ValueError, KeyError, tarfile.TarError, zipfile.BadZipFile, subprocess.SubprocessError):
            raise SetupStop('Could not fetch and verify the pinned Impeccable artifacts. Check access to GitHub Releases and npm, then replan.') from None

        metadata = machine_setup.Snapshot(machine_setup.json_bytes({
            'version': VERSION, 'engine': ENGINE_VERSION, 'node': node,
            'skills': {provider: str(directory) for provider, directory in directories.items()},
            'files': {file: payload[name].fingerprint() for name, file in runtime_names.items()},
            'managed': {name: snapshot.fingerprint() for name, snapshot in payload.items()},
        }), 0o600)
        # Publish the receipt last so in-flight hooks cannot use a partial install.
        original = {**managed, **hook_before, RECEIPT: receipt}
        changes = {name: machine_setup.Change(targets[name], original[name], after)
                   for name, after in {**payload, **hook_after, RECEIPT: metadata}.items()}
        preset = providers[0] if len(providers) == 1 else 'mixed'
        result = {'ok': False, 'backup_stamp': None, 'reload_required': False, 'changed_files': [], 'preset': preset}
        try:
            with machine_setup.machine_lock(), machine_setup.transaction_lock(journal, fence_ancestry=True):
                machine_setup.check_pending(journal, targets, changes, result)
                current = plan(session)
                if current.state != 'ready' or current.fingerprint != fingerprint or current.review != review:
                    raise SetupStop('Local Impeccable destinations changed during approval. Generate a new plan.')
                with machine_setup.directory_fd(root / 'home', create=True) as home:
                    machine_setup.require_private_directory(home)
                machine_setup.check_private_directory(root)
                machine_setup.apply(journal, changes, result)
            result.update(ok=True, changed_files=[str(change.path) for change in changes.values()])
        except SetupStop:
            raise
        except (OSError, ValueError):
            result['stop'] = 'Impeccable setup did not confirm the write. Review any returned backup and replan.'
        if result['backup_stamp']:
            result['rollback'] = BuiltinSteps.rollback_instruction(result['backup_stamp'])
        return result

    return Step(summary, 'ready', review, fingerprint, run)
