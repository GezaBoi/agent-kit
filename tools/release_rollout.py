"""Release-only sync checks, held under the same lock as ordinary sync and hooks."""
import json
from pathlib import Path

from sync import (atomic, check_hooks, digest, existing_worktrees, hashes, identity,
                  load_registry, prepare_sync, registry_lock, snapshot, state_path,
                  write_sync)
from tools.release import git, ref


class DirtyManagedFiles(ValueError):
    pass


def read_state(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError('unsafe sync metadata')
    return json.loads(path.read_text()) if path.exists() else {}


def safe_path(repo, name, directory=False):
    relative = Path(name)
    if relative.is_absolute() or '..' in relative.parts or not relative.parts:
        raise ValueError('unsafe managed path')
    path = repo/relative
    for parent in path.parents[:len(relative.parts) - 1]:
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise DirtyManagedFiles(name)
    if path.is_symlink():
        raise DirtyManagedFiles(name)
    if path.exists() and not (path.is_dir() if directory else path.is_file()):
        raise DirtyManagedFiles(name)
    return path


def file_hash(path):
    return digest(path.read_bytes()) if path.exists() else None


def rollout_check(repo, mode, out, old_state, pending, manifest):
    prior = old_state.get('outputs', {})
    paths = sorted(set(out) | set(prior))
    guard = pending.get('hash') == manifest['hash']
    if mode == 'shared':
        paths.extend(('agent-kit.toml', '.agent-kit'))
        vendor = safe_path(repo, '.agent-kit', directory=True)
        if vendor.exists():
            if any(path.is_symlink() for path in vendor.rglob('*')):
                raise DirtyManagedFiles('.agent-kit')
            installed = read_state(vendor/'MANIFEST.json')
            if not installed or hashes(vendor) != installed['files']:
                raise DirtyManagedFiles('.agent-kit')
    else:
        tracked = (git(repo, '--literal-pathspecs', 'ls-files', '-z', '--', *paths).stdout or
                   git(repo, '--literal-pathspecs', 'ls-tree', '-r', '-z', 'HEAD', '--', *paths).stdout)
        if tracked:
            raise DirtyManagedFiles('tracked private output')
    if git(repo, '--literal-pathspecs', 'status', '--porcelain=v1', '-z',
           '--untracked-files=all', '--ignored=matching', '--no-renames',
           '--ignore-submodules=none', '--', *paths).stdout and mode == 'shared':
        raise DirtyManagedFiles('shared managed paths have Git changes')
    if mode == 'shared':
        flags = git(repo, '--literal-pathspecs', 'ls-files', '-v', '-z', '--', *paths).stdout
        if any(entry and entry[:1] != b'H' for entry in flags.split(b'\0')):
            raise DirtyManagedFiles('hidden or unresolved shared index entries')

    before = {}
    desired = {}
    for name in set(paths) - {'.agent-kit'}:
        path = safe_path(repo, name)
        if mode == 'private':
            actual = file_hash(path)
            wanted = digest(out[name].encode()) if name in out else None
            before[name], desired[name] = prior.get(name), wanted
            if (actual != before[name] and
                    not (guard and name in out and actual == wanted
                         and pending.get('before', {}).get(name) == before[name]
                         and pending.get('desired', {}).get(name) == wanted)):
                raise DirtyManagedFiles(name)
    return {'hash': manifest['hash'], 'before': before, 'desired': desired}


def guarded_sync(path, source, tag, expected_common, mode, old_pin, commit):
    if mode not in ('private', 'shared'):
        raise ValueError('invalid registered rollout mode')
    repo = path.absolute()
    common = Path(expected_common)
    with registry_lock():
        # Resolve under the registry lock, before even looking at output paths.
        if identity(path) != (repo, common):
            raise ValueError('registered Git identity changed')
        registry = load_registry()
        entry = registry.get(expected_common, {})
        if (entry.get('repo') != str(repo) or entry.get('mode') != mode
                or entry.get('version') not in (old_pin, tag)):
            raise ValueError('registered rollout target changed')
        if ref(source, f'refs/tags/{tag}') != commit:
            raise ValueError('pinned source tag changed')
        kit, manifest = snapshot(source, tag)
        if manifest['commit'] != commit:
            raise ValueError('pinned source commit changed')
        if read_state(kit/'MANIFEST.json') != manifest:
            raise ValueError('installed release manifest differs from the tagged source')
        trees = [repo]
        if mode == 'private':
            trees.extend(tree for tree in existing_worktrees(repo) if tree != repo)
        entries = {}
        for tree in trees:
            if identity(tree) != (tree, common):
                raise ValueError('registered worktree identity changed')
            state = state_path(common, tree)
            entries[tree] = read_state(state)

        same_pin = entry['version'] == tag and entry['kit'] == str(kit)
        complete = all(data.get('version') == tag and data.get('hash') == manifest['hash']
                       for data in entries.values())
        interrupted = any(state_path(common, tree).with_suffix('.release.json').exists()
                          for tree in trees)
        if same_pin and complete and not interrupted:
            # Release calls doctor even on this fast path, so drift stays visible.
            return 0
        plans = {}
        try:
            for tree, old_state in entries.items():
                # Generation reads these instructions and the shared overlay.
                for name in ('AGENTS.md', 'CLAUDE.md', 'CLAUDE.local.md') if mode == 'private' else (
                        'AGENTS.md', 'CLAUDE.md', 'agent-kit.toml'):
                    safe_path(tree, name)
                prepared = prepare_sync(tree, common, mode, kit, None)
                pending = state_path(common, tree).with_suffix('.release.json')
                checkpoint = rollout_check(tree, mode, prepared[2], old_state,
                                           read_state(pending), manifest)
                if mode == 'private':
                    check_hooks(tree, common)
                plans[tree] = prepared, pending, checkpoint
        except DirtyManagedFiles:
            return 3

        for tree, (prepared, pending, checkpoint) in plans.items():
            if identity(tree) != (tree, common):
                raise ValueError('registered worktree identity changed')
            # Repeat the content check immediately before writing. The lock
            # excludes sync/hook writers, while users can still edit files.
            rollout_check(tree, mode, prepared[2], prepared[4], read_state(pending), manifest)
            if mode == 'private':
                atomic(pending, json.dumps(checkpoint) + '\n')
            write_sync(tree, common, mode, kit, manifest, registry, prepared, register=tree == repo)
            if mode == 'private':
                pending.unlink()
    return 0
