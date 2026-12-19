#!/usr/bin/env python3
"""Pinned, offline agent-kit sync with machine-local repository visibility."""
from argparse import SUPPRESS
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib

if __name__ == '__main__':
    command_index = 2 if sys.argv[1:2] == ['_launch'] else 1
    if sys.argv[command_index:command_index+1] in (
            ['setup'], ['setup-orchestrator'], ['link'], ['instructions'], ['sync'], ['doctor'], ['release']):
        sys.dont_write_bytecode = True

from generate import BEGIN, END, GUIDE, is_generated_guide, outputs
from tools.cli import ArgumentParser
from tools.machine import config_dir, heavy_mode, private_overlay_path, registry_path
from tools.registry_paths import checkout_identity, git_checkout_env, registered_root, transient_checkout

ROOT = Path(__file__).resolve().parent
SETUP_MARKER = 'setup-completed'
TOOL_COMMANDS = {
    'heavy': 'run resource-intensive jobs',
    'friction': 'manage machine-local friction history',
    'checkpoint': 'write or validate a checkpoint',
    'pr-watch': 'watch pull request checks and review',
    'run-quiet': 'log command output',
}
CURRENT_COMMANDS = {'gate', 'integrate', 'deploy', 'sync', 'registry', 'doctor', 'versions', 'worktrees', 'link', 'setup', 'setup-orchestrator', 'release', 'usage', 'impeccable', 'merge-train',
                    '_impeccable-hook', '_impeccable-skill'}
HOOKS = ('applypatch-msg', 'pre-applypatch', 'post-applypatch', 'pre-commit', 'pre-merge-commit', 'prepare-commit-msg', 'commit-msg', 'post-commit', 'pre-rebase', 'post-checkout', 'post-merge', 'pre-push', 'pre-auto-gc', 'post-rewrite', 'sendemail-validate', 'reference-transaction', 'push-to-checkout', 'pre-receive', 'update', 'proc-receive', 'post-receive', 'post-update', 'fsmonitor-watchman', 'p4-changelist', 'p4-prepare-changelist', 'p4-post-changelist', 'p4-pre-submit', 'post-index-change')

RECEIVE_HOOKS = {'pre-receive', 'update', 'post-receive', 'post-update', 'push-to-checkout'}


def git(repo, *args, check=True, executable='git'):
    return subprocess.run([executable, '-C', str(repo), *args],
                          text=True, capture_output=True, check=check, env=git_checkout_env()).stdout.strip()

def locations():
    config = config_dir()
    cache = Path(os.environ.get('AGENT_KIT_DATA_HOME') or Path(os.environ.get('XDG_DATA_HOME') or Path.home()/'.local/share')/'agent-kit')
    return config, cache

def identity(repo, *, git_executable='git'):
    requested = Path(repo).resolve()
    repo = Path(git(requested, 'rev-parse', '--show-toplevel', executable=git_executable)).resolve()
    if not requested.is_relative_to(repo):
        raise ValueError(f'Git worktree root {repo} does not contain the requested path {requested}')
    common = Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir', executable=git_executable)).resolve()
    return repo, common

def digest(value): return hashlib.sha256(value).hexdigest()

def hashes(path):
    return {str(p.relative_to(path)): digest(p.read_bytes()) for p in sorted(path.rglob('*')) if p.is_file() and '.git' not in p.relative_to(path).parts and '__pycache__' not in p.parts and p.relative_to(path) != Path('MANIFEST.json')}

def load_registry():
    path = registry_path()
    return tomllib.loads(path.read_text()).get('repos', {}) if path.exists() else {}

def save_registry(repos):
    atomic(registry_path(), registry_text(repos))


def registry_text(repos):
    text = '# Machine-local repository choices. No credentials or remote URLs.\n[repos]\n'
    for key, item in sorted(repos.items()):
        text += '\n[repos.' + json.dumps(key) + ']\n'
        for k,v in sorted(item.items()): text += k + ' = ' + json.dumps(v) + '\n'
    return text

def atomic(path, text, *, replace_file=None):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.agent-kit-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb' if isinstance(text, bytes) else 'w') as f:
            f.write(text)
        if replace_file is None:
            os.replace(name, path)
        else:
            replace_file(Path(name), path)
    finally:
        if os.path.exists(name): os.unlink(name)

@contextlib.contextmanager
def registry_lock():
    path = registry_path().with_name('registry.lock'); path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX); yield


def prune_registry(apply):
    with registry_lock() if apply else contextlib.nullcontext():
        path = registry_path()
        original = path.read_bytes() if path.exists() else b''
        document = tomllib.loads(original.decode())
        registry = document.get('repos', {})
        missing = {key: entry for key, entry in sorted(registry.items())
                   if stale_registration(key, entry)}
        backup = None
        if apply and missing:
            remaining = {key: entry for key, entry in registry.items() if key not in missing}
            try:
                replacement = registry_text(remaining)
                equivalent = tomllib.loads(replacement) == {**document, 'repos': remaining}
            except (TypeError, ValueError):
                equivalent = False
            if not equivalent:
                raise ValueError('Registry contains additional TOML data. Review the prune preview and reconcile the stale entries manually.')
            timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
            backup = path.with_name(f'{path.name}.{timestamp}.bak')
            atomic(backup, original)
            atomic(path, replacement)
    print(json.dumps({'applied': apply, 'missing': missing, 'backup': str(backup) if backup else None}, indent=2))


def checkout_missing(path):
    # Permission and I/O errors must stop pruning instead of looking like deletion.
    try:
        path.stat()
    except FileNotFoundError:
        return True
    return False


def stale_registration(key, entry):
    # A missing recorded checkout may be an old linked worktree. A surviving
    # common directory can still hold an active pin for other worktrees.
    return bool(entry.get('repo') and checkout_missing(Path(entry['repo']))
                and checkout_missing(Path(key)))


def registration_checkout(repo, common):
    """Choose a durable registry anchor. Manual sync retains its own checkout."""
    if not transient_checkout(repo):
        return repo
    main = common.parent
    if not transient_checkout(main) and checkout_identity(main) == (main, common):
        return main
    raise ValueError(f'Cannot register a temporary or Paseo worktree: {repo}. Run agent-kit sync from a durable main checkout.')

def snapshot(source, version):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', version): raise ValueError('version must be a tag name')
    # Resolve tags, never arbitrary branch tips. Archive contains no Git metadata.
    commit = git(source, 'rev-parse', '--verify', f'refs/tags/{version}^{{commit}}')
    raw = subprocess.run(['git', '-C', str(source), 'archive', commit],
                         check=True, capture_output=True, env=git_checkout_env()).stdout
    with tempfile.TemporaryDirectory(prefix='agent-kit-archive-') as tmp:
        temp = Path(tmp)
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            for member in archive.getmembers():
                if member.issym() or member.islnk() or not (member.isfile() or member.isdir()) or not Path(member.name).parts or '..' in Path(member.name).parts or Path(member.name).is_absolute():
                    raise ValueError('unsafe release archive')
            archive.extractall(temp, filter='data') if sys.version_info >= (3,12) else archive.extractall(temp)
        release_hash = digest(json.dumps(hashes(temp),sort_keys=True).encode())
        target = locations()[1]/f'{version}-{release_hash[:16]}'
        manifest = {'version':version, 'commit':commit, 'hash':release_hash, 'files':hashes(temp)}
        if not os.path.lexists(target):
            target.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.agent-kit-install-', dir=target.parent) as stage:
                installed = Path(stage)/'release'
                shutil.copytree(temp,installed)
                atomic(installed/'MANIFEST.json',json.dumps(manifest,indent=2)+'\n')
                if not os.path.lexists(target):
                    try:
                        os.rename(installed, target)
                    except OSError:
                        if not os.path.lexists(target): raise
        receipt = target/'MANIFEST.json'
        if (target.is_symlink() or not target.is_dir() or receipt.is_symlink() or not receipt.is_file()
                or json.loads(receipt.read_text()) != manifest or hashes(target) != manifest['files']
                or any(path.is_symlink() for path in target.rglob('*'))):
            raise ValueError('installed release was modified')
    return target, manifest

def state_path(common, repo): return common/'agent-kit-state'/f'{digest(str(repo).encode())[:24]}.json'

def tracked(repo, name):
    return bool(git(repo,'ls-files','--',name))

def output_symlink(repo, name):
    path = repo/name
    while path != repo:
        if path.is_symlink():
            return path
        path = path.parent
    return None

def committed_shared_outputs(repo, vendor, manifest):
    # The incoming overlay may differ from the one that generated these files.
    receipt = git(repo, 'show', 'HEAD:.agent-kit/MANIFEST.json', check=False)
    config = git(repo, 'show', 'HEAD:agent-kit.toml', check=False)
    if not receipt or json.loads(receipt) != manifest or not config:
        return None
    with tempfile.TemporaryDirectory(prefix='agent-kit-overlay-') as tmp:
        overlay = Path(tmp)/'overlay.toml'
        overlay.write_text(config)
        return outputs(repo, vendor, overlay)


def validate_write(repo, out, private, old_state, *, fresh_shared=False):
    if private and out:
        names = git(repo, '--literal-pathspecs', 'ls-files', '-z', '--', *out)
        if names:
            raise ValueError(f'private output is tracked: {names.split(chr(0), 1)[0]}')
    for name, value in out.items():
        path = repo/name
        if symlink := output_symlink(repo, name):
            raise ValueError(f'refusing symlink: {symlink}')
        if not path.exists():
            continue
        differs = path.read_bytes() != value.encode() if fresh_shared else path.read_text() != value
        if differs:
            old_hash = old_state.get('outputs',{}).get(name)
            # Marked native instruction sections preserve owner text; role adapters are wholly owned.
            marked = name in ('AGENTS.md','CLAUDE.md','CLAUDE.local.md')
            if marked and fresh_shared and (repo/'.agent-kit').exists():
                # The baseline also preserves owner text outside the managed section.
                marked = not old_hash and BEGIN not in path.read_text()
            if not marked and old_hash != digest(path.read_bytes()):
                raise ValueError(f'unmanaged or modified output: {name}')
            if name == 'CLAUDE.local.md' and path.read_text().count(BEGIN) not in (0,1):
                raise ValueError('malformed local instructions')

def obsolete_guide(repo, out, private, old_state, *, fresh_shared=False):
    guide = repo/GUIDE
    if GUIDE in out or not (guide.exists() or guide.is_symlink()):
        return None
    owned = is_generated_guide(guide)
    old_hash = old_state.get('outputs', {}).get(GUIDE)
    if not owned and not old_hash:
        return None
    if not owned or ((old_hash or fresh_shared) and digest(guide.read_bytes()) != old_hash):
        raise ValueError(f'unmanaged or modified output: {GUIDE}')
    if private and tracked(repo, GUIDE):
        raise ValueError(f'private output is tracked: {GUIDE}')
    return guide

def check_hooks(repo, common):
    current = git(repo,'config','--local','--get','core.hooksPath',check=False)
    effective = git(repo,'config','--get','core.hooksPath',check=False)
    if effective and effective != current: raise ValueError('worktree/global hooksPath override: reconcile before sync')
    destination = common/'agent-kit-hooks'
    if destination.exists() and not (common/'agent-kit-hook.json').exists(): raise ValueError('unmanaged hook dispatcher directory')

def install_hooks(repo, common, kit, python):
    check_hooks(repo, common)
    destination = common/'agent-kit-hooks'
    current = git(repo,'config','--local','--get','core.hooksPath',check=False)
    meta = common/'agent-kit-hook.json'
    if current == str(destination):
        if not meta.exists(): raise ValueError('missing hook chain metadata')
        previous = json.loads(meta.read_text())['previous']
    else:
        previous = current or str(common/'hooks')
    # Worktree-local overrides would win over our common configuration.
    effective = git(repo,'config','--get','core.hooksPath',check=False)
    if effective and effective != current: raise ValueError('worktree/global hooksPath override: reconcile before sync')
    if destination.exists() and not meta.exists(): raise ValueError('unmanaged hook dispatcher directory')
    prior = Path(previous)
    if prior.is_absolute():
        prior_directories = [prior]
    else:
        # The dispatcher is common to all worktrees. Relative hooks still run
        # from their own checkout when Git calls the dispatcher.
        prior_directories = [tree/prior for tree in existing_worktrees(repo)
                             if checkout_identity(tree) == (tree, common)]
    destination.mkdir(exist_ok=True)
    metadata = {'previous':previous, 'kit':str(kit), 'config':str(locations()[0]), 'data':str(locations()[1])}
    atomic(meta,json.dumps(metadata)+'\n')
    import shlex
    for hook in HOOKS:
        # A receiver opened at the repository root runs these in its Git directory.
        hook_directories = [common/prior] if hook in RECEIVE_HOOKS else prior_directories
        if hook != 'post-checkout' and not any(
                (directory/hook).is_file() and os.access(directory/hook, os.X_OK)
                for directory in hook_directories):
            (destination/hook).unlink(missing_ok=True)
            continue
        script = '#!/bin/sh\nexec ' + shlex.join([python, '-EsB', str(kit/'sync.py'), '_hook', str(meta), hook]) + ' "$@"\n'
        atomic(destination/hook,script); (destination/hook).chmod(0o755)
    git(repo,'config','--local','core.hooksPath',str(destination))

def hook_run(meta, hook, args):
    data = json.loads(Path(meta).read_text())
    old = Path(data['previous'])/hook
    code = 0
    if old.is_file() and os.access(old,os.X_OK): code = subprocess.run([str(old),*args]).returncode
    if code: return code
    if hook == 'post-checkout' and len(args) >= 3 and args[2] == '1':
        os.environ['AGENT_KIT_CONFIG_HOME'] = data['config']; os.environ['AGENT_KIT_DATA_HOME'] = data['data']
        # Git exports GIT_DIR/GIT_WORK_TREE to hooks. Strip repository selectors so
        # identity comes from the new worktree's cwd, not its parent checkout.
        for name in ('GIT_DIR','GIT_WORK_TREE','GIT_INDEX_FILE','GIT_COMMON_DIR','GIT_PREFIX'):
            os.environ.pop(name,None)
        sync(Path.cwd(), materialize=True)
    return 0


def hooks_warning(repo, common):
    configured = git(repo, 'config', '--get', 'core.hooksPath', check=False)
    if not configured:
        return None
    path = repo / configured
    if path == common/'agent-kit-hooks' and (metadata := common/'agent-kit-hook.json').is_file():
        # Inspect the project hooks behind the kit dispatcher as well.
        hook = path/'post-checkout'
        if not hook.is_file() or not os.access(hook, os.X_OK):
            return f'Git hook dispatcher {hook} is missing or disabled. Run agent-kit sync to repair the hook setup.'
        try:
            path = repo / json.loads(metadata.read_text())['previous']
        except (OSError, ValueError, KeyError, TypeError):
            return f'Cannot read the Git hooks chain at {metadata}. Run agent-kit doctor and reconcile the hook setup.'
        if path == common/'hooks':
            return None  # The dispatcher chains the default directory without an explicit override.
    if path.is_dir() and any((path/name).is_file() and os.access(path/name, os.X_OK) for name in HOOKS):
        return None
    return f'Git hooks directory {path} is missing or has no executable hooks. Run the project hook setup and check core.hooksPath.'

def existing_worktrees(repo):
    records = git(repo,'worktree','list','--porcelain','-z').split('\0\0')
    for record in records:
        fields = record.split('\0')
        if 'bare' in fields or any(f == 'prunable' or f.startswith('prunable ') for f in fields): continue  # stale registration; nothing to materialize
        for field in fields:
            if field.startswith('worktree '): yield Path(field[len('worktree '):]).resolve()

def sync_overlay_path(repo, common, mode):
    if mode == 'private':
        return private_overlay_path(common)
    return repo/'agent-kit.toml'


def prepare_sync(repo, common, mode, kit, config, *, first_overlay=None):
    overlay_path = sync_overlay_path(repo, common, mode)
    config_text = first_overlay if first_overlay is not None else (
        Path(config).read_text() if config else
        overlay_path.read_text() if overlay_path.exists() else
        (kit/'core/templates/agent-kit.toml').read_text())
    # Validate before touching the repository.
    with tempfile.TemporaryDirectory(prefix='agent-kit-overlay-') as tmp:
        validation = Path(tmp)/'overlay.toml'; validation.write_text(config_text)
        out = outputs(repo,kit,validation,mode == 'private')
    state = state_path(common,repo)
    old_state = json.loads(state.read_text()) if state.exists() else {}
    return overlay_path, config_text, out, state, old_state


def write_sync(repo, common, mode, kit, manifest, registry, prepared, *, register=True, keep_overlay=False,
               replace_file=None, replace_vendor=None, remove_file=None, registered_repo=None):
    overlay_path, config_text, out, state, old_state = prepared
    fresh_shared = mode == 'shared' and not state.exists()
    vendor = repo/'.agent-kit'
    if mode == 'shared' and vendor.exists():
        if not (vendor/'MANIFEST.json').exists(): raise ValueError('unmanaged .agent-kit directory')
        old_manifest = json.loads((vendor/'MANIFEST.json').read_text())
        if hashes(vendor) != old_manifest['files']: raise ValueError('vendored files modified; preserve and reconcile them')
        if fresh_shared:
            previous = committed_shared_outputs(repo, vendor, old_manifest)
            if previous is not None:
                old_state = {'outputs': {name: digest(value.encode()) for name, value in previous.items()}}
    validate_write(repo,out,mode == 'private',old_state,fresh_shared=fresh_shared)
    remove_guide = obsolete_guide(repo,out,mode == 'private',old_state,fresh_shared=fresh_shared)
    if mode == 'private':
        check_hooks(repo, common)
        if register:
            from tools.command_link import background_python
            python = background_python()
    if mode == 'shared':
        if replace_vendor is not None:
            replace_vendor(kit, vendor)
        else:
            if vendor.exists():
                shutil.rmtree(vendor)
            shutil.copytree(kit,vendor,ignore=shutil.ignore_patterns('__pycache__'))
    else:
        exclude = common/'info/exclude'; existing = exclude.read_text() if exclude.exists() else ''
        exclusions = list(out)
        missing = ['/'+name for name in exclusions if '/'+name not in existing.splitlines()]
        if missing: atomic(exclude,existing.rstrip()+'\n# agent-kit local instruction files\n'+'\n'.join(missing)+'\n',
                           replace_file=replace_file)
    if not keep_overlay: atomic(overlay_path,config_text,replace_file=replace_file)
    for name,text in out.items(): atomic(repo/name,text,replace_file=replace_file)
    removed_guide = None
    if remove_guide:
        if remove_file is None:
            remove_guide.unlink()
        else:
            remove_file(remove_guide)
        removed_guide = old_state.get('outputs', {}).get(GUIDE)
    elif mode == 'shared' and GUIDE not in out and not os.path.lexists(repo/GUIDE):
        removed_guide = old_state.get('removed_guide')
    receipt = {'mode': mode, 'version': manifest['version'], 'hash': manifest['hash'],
               'outputs': {name: digest(value.encode()) for name, value in out.items()}}
    if mode == 'shared' and removed_guide and tracked(repo, GUIDE):
        receipt['removed_guide'] = removed_guide
    atomic(state, json.dumps(receipt, indent=2)+'\n')
    if register:
        root = registered_repo or str(repo)
        registry[str(common)] = {'mode':mode,'version':manifest['version'],'kit':str(kit),'repo':root}
        save_registry(registry)
        if mode == 'private': install_hooks(repo, common, kit, python)


def sync(path, mode=None, version=None, source=ROOT, config=None, materialize=False, *, first_overlay=None):
    repo, common = identity(path)
    registration = None if materialize else registration_checkout(repo, common)
    with registry_lock():
        registry = load_registry(); key = str(common); entry = registry.get(key,{})
        mode = mode or entry.get('mode')
        if mode not in ('private','shared'): raise ValueError('first sync requires --mode shared|private')
        if entry and mode != entry['mode']: raise ValueError('mode transition requires explicit removal of prior generated files/registry entry; never remove tracked files automatically')
        overlay_path = sync_overlay_path(repo, common, mode)
        keep_overlay = False
        if first_overlay is not None:
            if entry or overlay_path.is_symlink() or (mode == 'private' and os.path.lexists(repo/'agent-kit.toml')):
                raise ValueError('project registration or overlay conflicts with first setup')
            keep_overlay = overlay_path.exists()
            if keep_overlay and overlay_path.read_text() != first_overlay:
                raise ValueError('project overlay changed since the setup preview')
        if materialize:
            if not entry or mode != 'private': return
            kit = Path(entry['kit']); manifest = json.loads((kit/'MANIFEST.json').read_text())
            if hashes(kit) != manifest['files']: raise ValueError('installed release was modified')
        else:
            version = version or entry.get('version') or 'v'+(source/'VERSION').read_text().strip()
            kit, manifest = snapshot(source,version)
        prepared = prepare_sync(repo, common, mode, kit, config, first_overlay=first_overlay)
        if materialize:
            registered_repo = None
        elif mode == 'private':
            root = registered_root(common, entry.get('repo', registration), fallback=registration)
            registered_repo = str(registration if transient_checkout(root) else root)
        else:
            registered_repo = str(registration)
        write_sync(repo, common, mode, kit, manifest, registry, prepared,
                   register=not materialize, keep_overlay=keep_overlay or (materialize and overlay_path.exists()),
                   registered_repo=registered_repo)
    if warning := hooks_warning(repo, common):
        print(f'warning: {warning}', file=sys.stderr)
    print(f'{repo}: {mode} {manifest["version"]} {manifest["hash"][:12]}')
    if mode == 'private' and not materialize:
        print('Private installation is a one-time human/orchestrator step: it installs local Git hooks. New worktrees are materialized automatically; agents need no follow-up sync.')
    if mode == 'private' and first_overlay is not None:
        # Guided setup explicitly approves materializing the existing worktrees.
        completed = [str(repo)]
        failures = []
        for worktree in existing_worktrees(repo):
            if worktree == repo: continue
            try:
                if identity(worktree) != (worktree, common):
                    raise ValueError('registered worktree identity changed')
                sync(worktree, materialize=True)
                completed.append(str(worktree))
            except (ValueError,OSError,subprocess.CalledProcessError) as e:
                failures.append({'worktree':str(worktree),'error':str(e)})
        print(json.dumps({'private_worktrees':{'materialized':completed,'failed':failures}},indent=2))
        if failures: raise ValueError('some existing worktrees need human/orchestrator reconciliation; existing files were preserved')


def refresh_board_reminder_worker(path):
    from tools import board_reminder_worker, board_store

    directory = board_store.board_directory()
    if not directory.exists():
        return
    _, common = identity(path)
    with registry_lock():
        # Re-read the pin under the registry lock so a concurrent sync cannot
        # elect a worker from an install superseded by another pin write.
        install = Path(load_registry()[str(common)]['kit'])
        if (install/'tools'/'board_reminder_worker.py').is_file():
            board_reminder_worker.refresh(directory, install, locations()[1])


def refresh_published_reminder_worker(repo, tag, commit):
    from tools import board_reminder_worker, board_store

    if git(repo, 'rev-parse', '--verify', f'refs/tags/{tag}^{{commit}}') != commit:
        raise ValueError('published reminder worker tag changed')
    directory = board_store.board_directory()
    if not directory.exists() or os.environ.get('AGENT_KIT_BOARD_REMINDER_AUTOSTART') == '0':
        return
    with registry_lock():
        install, manifest = snapshot(repo, tag)
        if manifest['commit'] != commit:
            raise ValueError('published reminder worker commit changed')
        if (install/'tools'/'board_reminder_worker.py').is_file():
            board_reminder_worker.refresh(directory, install, locations()[1])


def doctor_report(path):
    registry = load_registry()
    resolved = Path(path).resolve()
    if checkout_missing(resolved):
        for entry in registry.values():
            if entry.get('repo') and Path(entry['repo']).resolve() == resolved:
                return {'repo': str(resolved), 'ok': False, 'errors': [missing_checkout_error(resolved)],
                        'warnings': [], 'heavy': heavy_mode()}
    repo,common = identity(path); entry = registry.get(str(common))
    errors=[]
    warnings=[]
    if warning := hooks_warning(repo, common):
        warnings.append(warning)
    if not entry: errors.append('not registered; run sync --mode shared|private')
    else:
        state = state_path(common,repo); mode=entry['mode']
        if entry.get('repo'):
            registered = Path(entry['repo'])
            if checkout_missing(registered):
                errors.append(missing_checkout_error(registered))
            elif mode == 'shared' and registered.resolve() == repo and not (repo/'agent-kit.toml').is_file():
                errors.append(f'Registered checkout {repo} lacks agent-kit.toml. Run agent-kit sync with the intended checkout path.')
        materialized = state.exists()
        if not materialized and mode != 'shared': errors.append('worktree not materialized; run sync')
        else:
            data=json.loads(state.read_text()) if materialized else None
            kit=Path(entry['kit']) if mode=='private' else repo/'.agent-kit'
            manifest = None
            if not (kit/'MANIFEST.json').exists(): errors.append('release missing')
            else:
                manifest=json.loads((kit/'MANIFEST.json').read_text())
                files = hashes(kit)
                if (files != manifest['files'] or (materialized and manifest['hash'] != data['hash']) or
                    digest(json.dumps(files, sort_keys=True).encode()) != manifest['hash']):
                    errors.append('release drift')
            for tool in ('heavy','pr-watch','checkpoint'):
                executable=kit/'tools'/tool
                if not executable.is_file() or not os.access(executable,os.X_OK): errors.append('tool missing or not executable: '+tool)
            config=sync_overlay_path(repo, common, mode)
            try:
                if materialized:
                    expected=outputs(repo,kit,config,mode=='private')
                else:
                    expected = committed_shared_outputs(repo, kit, manifest) if manifest else None
                    if expected is None:
                        raise ValueError('committed shared release or overlay missing or modified')
                for name,value in expected.items():
                    p=repo/name
                    if (output_symlink(repo, name) or not p.is_file() or
                            (p.read_text() != value if materialized else p.read_bytes() != value.encode())):
                        errors.append('missing or stale: '+name)
                    if mode=='private':
                        if tracked(repo,name): errors.append('tracked private file: '+name)
                        if not git(repo,'check-ignore','--no-index','--',name,check=False): errors.append('not excluded: '+name)
                if GUIDE in expected:
                    # The expected guide links to the outputs checked above and
                    # to the release files already checked against the manifest.
                    if kit.is_symlink():
                        errors.append('symlinked release: '+str(kit))
                    for rule in (kit/'core/rules').glob('*.md'):
                        if output_symlink(kit, rule.relative_to(kit)):
                            errors.append('symlinked rule: '+rule.name)
                    runner = kit/'tools/run-quiet'
                    if not runner.is_file() or not os.access(runner,os.X_OK):
                        errors.append('tool missing or not executable: run-quiet')
                elif is_generated_guide(repo/GUIDE):
                    errors.append('stale: '+GUIDE)
                if mode=='private' and git(repo,'config','--get','core.hooksPath',check=False)!=str(common/'agent-kit-hooks'): errors.append('worktree materialization hook inactive')
                if mode=='private':
                    dispatcher=common/'agent-kit-hooks/post-checkout'
                    metadata=common/'agent-kit-hook.json'
                    if not dispatcher.is_file() or not os.access(dispatcher,os.X_OK) or not metadata.exists(): errors.append('worktree hook missing or not executable')
            except (ValueError,OSError) as e: errors.append(str(e))
    try:
        heavy = heavy_mode()
        if heavy['path']:
            executable = shutil.which(heavy['path'])
            if not executable: errors.append('heavy scheduler missing or not executable: '+heavy['path'])
    except (OSError,ValueError) as e:
        heavy = {'mode':'invalid','source':str(config_dir()/'machine.toml'),'path':None}
        errors.append('heavy configuration: '+str(e))
    return {'repo':str(repo),'ok':not errors,'errors':errors,'warnings':warnings,'heavy':heavy}


def missing_checkout_error(path):
    return f'Registered checkout {path} is missing. Run agent-kit registry prune to preview removal, or sync from the main checkout.'

def doctor(path):
    from tools.versions import compatibility_warnings, paseo_compatibility
    report = doctor_report(path)
    report['paseo'] = paseo_compatibility(ROOT)
    report['warnings'].extend(compatibility_warnings(report['paseo']))
    print(json.dumps(report,indent=2))
    return not report['ok']

def json_output(args):
    flags = args[:args.index('--')] if '--' in args else args
    if not flags:
        return False
    if ('--json' in flags or '--format=json' in flags
            or any(pair == ('--format', 'json') for pair in zip(flags, flags[1:]))):
        return True
    if flags[0] in ('doctor', 'status'):
        return True
    if flags[0] == 'friction':
        tail = iter(flags[1:])
        for flag in tail:
            if flag == '--project':
                next(tail, None)
            elif not flag.startswith('-'):
                return flag in ('add', 'amend', 'show', 'set-state', 'import-md', 'import-json')
    return False

def run_tool(kit, command, args):
    script = kit / 'tools' / command
    os.environ.pop('AGENT_KIT_LAUNCHED_BY_RUNNER', None)
    os.execv(sys.executable, [sys.executable, str(script), *args])


def command_parser():
    p=ArgumentParser(prog='agent-kit',description=__doc__); sub=p.add_subparsers(dest='action',required=True)
    s=sub.add_parser('sync'); s.add_argument('repo',type=Path); s.add_argument('--mode',choices=('shared','private')); s.add_argument('--version'); s.add_argument('--source',type=Path,default=ROOT); s.add_argument('--overlay',type=Path)
    s.add_argument('--release-guard', nargs=4, help=SUPPRESS)
    s=sub.add_parser('doctor'); s.add_argument('repo',type=Path)
    sub.add_parser('status')
    s = sub.add_parser('versions', help='show the machine and registered project kit versions')
    s.add_argument('--json', action='store_true', help='emit the version report as JSON')
    r = sub.add_parser('registry', help='maintain the machine-local repository registry')
    prune = r.add_subparsers(dest='operation', required=True).add_parser(
        'prune', help='list entries with a missing checkout and common Git directory')
    prune.add_argument('--apply', action='store_true', help='back up the registry and remove listed entries')
    sub.add_parser('gate', help='run or inspect a declared project gate')
    sub.add_parser('integrate', help='gate, inspect or publish one ordered GitHub PR batch')
    sub.add_parser('deploy', help='plan or execute a Work Board-approved deployment')
    sub.add_parser('release',help='plan or publish an approved release; release --help for options')
    sub.add_parser('merge-train',help='enable, disable, or inspect the merge-train gate')
    sub.add_parser('pr-size',help='report PR size; pr-size --help for options')
    sub.add_parser('spec-hygiene',help='report specification change hygiene; spec-hygiene --help for options')
    for name, description in TOOL_COMMANDS.items():
        sub.add_parser(name, help=description)
    sub.add_parser('instructions',help='scaffold and check repository instructions')
    sub.add_parser('board',help='machine-local work board; board --help for commands')
    sub.add_parser('preview', help='share loopback previews over Tailscale')
    sub.add_parser('agents',help='safe Paseo children, reparent and archive; agents --help for commands')
    sub.add_parser('design',help='manage optional project design review; design --help for commands')
    sub.add_parser('evidence',help='print a durable evidence path; evidence --help')
    sub.add_parser('worktrees',help='classify or safely archive linked worktrees; worktrees --help')
    sub.add_parser('orchestrator',help='print or launch a project orchestrator kickoff; orchestrator --help for options')
    sub.add_parser('machine-setup',help='preview or configure machine-local agent profiles and settings')
    sub.add_parser('setup',help='guide the first machine and project setup')
    sub.add_parser('setup-orchestrator',help='plan or apply Main Orchestrator setup')
    sub.add_parser('usage',help='local usage reporting and optional efficiency tooling')
    sub.add_parser('impeccable',help='run the optional pinned Impeccable CLI')
    link = sub.add_parser('link', help='preview, install, or check the stable PATH entry point')
    link.add_argument('--bin-dir', type=Path, help='directory for the link (default: ~/.local/bin)')
    operation = link.add_mutually_exclusive_group()
    operation.add_argument('--apply', action='store_true', help='create the link after reviewing the preview')
    operation.add_argument('--check', action='store_true', help='verify that this process finds the installed link on PATH')
    return p, sub.choices


def launch(args):
    """Select the kit for a call through the stable link in this worktree."""
    command = args[0] if args else None
    if command not in CURRENT_COMMANDS and command not in (None, '-h', '--help'):
        try:
            repo, common = identity(Path.cwd())
        except subprocess.CalledProcessError:
            return main(args)
        entry = load_registry().get(str(common))
        if entry is not None:
            mode = entry.get('mode')
            if mode == 'private' and entry.get('kit'):
                kit = Path(entry['kit'])
            elif mode == 'shared':
                kit = repo / '.agent-kit'
            else:
                raise ValueError(f'invalid agent-kit registry entry for {repo}')
            launcher = kit / 'agent-kit'
            target = kit / 'tools' / command if command in TOOL_COMMANDS else launcher
            if not target.is_file() or not os.access(target, os.X_OK):
                repair = shlex.join(['agent-kit', 'sync', str(repo)])
                raise ValueError(f'agent-kit {entry["version"]} is missing executable {target}. Restore the pin with {repair}.')
            if command in TOOL_COMMANDS:
                run_tool(kit, command, args[1:])
            if launcher.resolve() != (ROOT / 'agent-kit').resolve():
                if not (kit/'tools/cli.py').is_file():
                    # Old releases predate stable aliases and argparse guidance.
                    # Validate their command lines here and leave execution to the pin.
                    parser, commands = command_parser()
                    if command not in commands:
                        parser.parse_args(args)
                    if command == 'board' and '-h' not in args and '--help' not in args:
                        from tools.board import parse_cli
                        parse_cli(args[1:])
                os.execv(str(launcher), [str(launcher), *args])
    return main(args)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ['_launch']:
        return launch(args[1:])
    from_runner = os.environ.pop('AGENT_KIT_LAUNCHED_BY_RUNNER', None) == '1'
    if args[:1] == ['setup']:
        from tools.setup import main as setup_main
        return setup_main(args[1:], sys.modules[__name__])
    if args[:1] == ['setup-orchestrator']:
        from tools.setup_orchestrator import main as setup_orchestrator_main
        return setup_orchestrator_main(args[1:])
    if args[:1] == ['impeccable']:
        from tools.impeccable import main as impeccable_main
        return impeccable_main(args[1:])
    if args[:2] in (['_impeccable-skill', 'claude'], ['_impeccable-skill', 'codex']):
        from tools.impeccable import main as impeccable_main
        return impeccable_main(args[2:], provider=args[1])
    if len(args) == 3 and args[:2] in (['_impeccable-hook', 'claude'], ['_impeccable-hook', 'codex']):
        from tools.impeccable import hook as impeccable_hook
        return impeccable_hook(args[1], args[2], identity)
    if (from_runner and args[:1] not in (['_hook'], ['link']) and not json_output(args)
            and '--help' not in args and '-h' not in args):
        config = config_dir()
        if not os.path.lexists(config/SETUP_MARKER) and not os.path.lexists(registry_path()):
            print('First time? Run `agent-kit setup`.', file=sys.stderr)
    if args[:1] == ['usage']:
        from tools.usage import main as usage_main
        return usage_main(args[1:])
    if args[:1] == ['merge-train']:
        from tools.merge_train_cli import main as merge_train_main
        return merge_train_main(args[1:])
    if args[:1] == ['gate']:
        from tools.gate import main as gate_main
        return gate_main(args[1:])
    if args[:1] == ['integrate']:
        from tools.integration import main as integration_main
        return integration_main(args[1:])
    if args[:1] == ['deploy']:
        from tools.deploy import main as deploy_main
        return deploy_main(args[1:])
    if args[:1] == ['release']:
        from tools.release import main as release_main
        return release_main(args[1:])
    if len(args) == 3 and args[0] == '_refresh-published-board-reminders':
        return refresh_published_reminder_worker(Path.cwd(), *args[1:])
    if args[:1] == ['instructions']:
        from tools.instructions import main as instructions_main
        return instructions_main(args[1:])
    if args[:1] == ['preview']:
        from tools.preview import main as preview_main
        return preview_main(args[1:])
    if args[:1] == ['board']:
        from tools.board import main as board_main
        return board_main(args[1:])
    if args[:1] == ['agents']:
        from tools.agents import main as agents_main
        return agents_main(args[1:])
    if args[:1] == ['design']:
        from tools.design_project import main as design_main
        return design_main(args[1:], sys.modules[__name__])
    if args[:1] == ['evidence']:
        from tools.evidence import main as evidence_main
        return evidence_main(args[1:])
    if args[:1] == ['worktrees']:
        from tools.worktrees import main as worktrees_main
        return worktrees_main(args[1:])
    if args[:1] == ['orchestrator']:
        from tools.orchestrator import main as orchestrator_main
        return orchestrator_main(args[1:])
    if args[:1] == ['machine-setup']:
        from tools.machine_setup import main as machine_setup_main
        return machine_setup_main(args[1:])
    if args[:1] == ['pr-size']:
        from tools.pr_size import main as pr_size_main
        return pr_size_main(args[1:])
    if args[:1] == ['spec-hygiene']:
        from tools.spec_hygiene import main as spec_hygiene_main
        return spec_hygiene_main(args[1:])
    if args and args[0] in TOOL_COMMANDS:
        run_tool(ROOT, args[0], args[1:])
    if args[:1] == ['_hook']: return hook_run(args[1],args[2],args[3:])
    p, _ = command_parser()
    a=p.parse_args(args)
    if a.action=='sync':
        from tools.model_schedule import reconcile_note
        if a.release_guard:
            from tools.release_rollout import guarded_sync
            if a.mode or a.overlay or not a.version:
                raise ValueError('release guard requires an explicit version and registered configuration')
            status = guarded_sync(a.repo, a.source, a.version, *a.release_guard)
            if status:
                return status
        else:
            sync(a.repo,a.mode,a.version,a.source,a.overlay)
        refresh_board_reminder_worker(a.repo)
        if note := reconcile_note():
            print(f'Model freshness: {note}', file=sys.stderr)
    elif a.action=='doctor': return doctor(a.repo)
    elif a.action == 'versions':
        from tools.versions import paseo_compatibility, print_project_versions, project_versions
        report = project_versions(ROOT, load_registry())
        report['paseo'] = paseo_compatibility(ROOT)
        if a.json:
            print(json.dumps(report, indent=2))
        else:
            print_project_versions(report)
    elif a.action=='registry': prune_registry(a.apply)
    elif a.action=='link':
        from tools.command_link import apply_link, check_link, plan_link
        plan = plan_link(ROOT / 'agent-kit', a.bin_dir)
        if a.check:
            check_link(plan)
            print(f'PATH finds {plan.destination}')
        else:
            if a.apply:
                plan = apply_link(plan)
            status = 'Installed' if plan.installed else 'Proposed'
            print(f'{status} link: {plan.destination} -> {plan.source}')
            if not plan.installed:
                print('Pass --apply to install the link.')
    else: print(json.dumps(load_registry(),indent=2))
    return 0

if __name__=='__main__':
    try: raise SystemExit(main())
    except (ValueError,OSError,subprocess.CalledProcessError) as e:
        print('agent-kit: '+str(e),file=sys.stderr); raise SystemExit(2)
