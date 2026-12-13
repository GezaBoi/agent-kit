"""Release-only sync checks, held under the same lock as ordinary sync and hooks."""
import contextlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile

from generate import GUIDE, is_generated_guide
from sync import (atomic, check_hooks, digest, existing_worktrees, hashes, identity,
                  load_registry, prepare_sync, registry_lock, save_registry, snapshot, state_path,
                  sync_overlay_path, write_sync)
from tools.release import git, ref
from tools.registry_paths import checkout_identity, registered_root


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


def file_input(path):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise DirtyManagedFiles(path.name)
        return stat.S_IMODE(info.st_mode), digest(path.read_bytes())
    except FileNotFoundError:
        return None


def vendor_input(path):
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise DirtyManagedFiles(path.name)
    if not path.exists():
        return None
    entries = {}
    for member in [path, *path.rglob('*')]:
        info = member.lstat()
        key = str(member.relative_to(path))
        entries[key] = stat.S_IMODE(info.st_mode) if stat.S_ISDIR(info.st_mode) else file_input(member)
    return entries


def exclusive_link(source, destination):
    try:
        os.link(source, destination, follow_symlinks=False)
    except FileExistsError:
        raise DirtyManagedFiles(destination.name) from None


def replace_checked_file(staged, path, expected):
    if expected is None:
        exclusive_link(staged, path)
        return
    replacement = file_input(staged) if staged is not None else None
    folder = Path(tempfile.mkdtemp(prefix='.agent-kit-displaced-', dir=path.parent))
    displaced = folder/path.name
    complete = False
    try:
        try:
            os.rename(path, displaced)
        except FileNotFoundError:
            raise DirtyManagedFiles(path.name) from None
        if file_input(displaced) != expected:
            raise DirtyManagedFiles(path.name)
        if staged is not None:
            exclusive_link(staged, path)
        if (file_input(path) != replacement or file_input(displaced) != expected
                or (staged is not None and not os.path.samestat(staged.stat(), path.lstat()))):
            raise DirtyManagedFiles(path.name)
        complete = True
    finally:
        if complete:
            displaced.unlink()
        elif os.path.lexists(displaced):
            # Restore only to a vacant name. Keep the displaced copy on every
            # anomalous outcome, including a failed restoration or interruption.
            with contextlib.suppress(OSError):
                os.link(displaced, path, follow_symlinks=False)
        if not os.path.lexists(displaced):
            folder.rmdir()


def replace_checked_vendor(kit, vendor, expected):
    stage = Path(tempfile.mkdtemp(prefix='.agent-kit-rollout-', dir=vendor.parent))
    new, backup = stage/'release', stage/'previous'
    try:
        shutil.copytree(kit, new, ignore=shutil.ignore_patterns('__pycache__'))
        if vendor_input(vendor) != expected:
            raise DirtyManagedFiles(vendor.name)
        if expected is not None:
            os.rename(vendor, backup)
            if vendor_input(backup) != expected:
                raise DirtyManagedFiles(vendor.name)
        if os.path.lexists(vendor):
            raise DirtyManagedFiles(vendor.name)
        os.rename(new, vendor)
        if backup.exists():
            if vendor_input(backup) != expected:
                raise DirtyManagedFiles(vendor.name)
            shutil.rmtree(backup)
    finally:
        if backup.exists() and not os.path.lexists(vendor):
            os.rename(backup, vendor)
        if not backup.exists():
            shutil.rmtree(stage)


def write_checked(tree, common, mode, kit, manifest, registry, prepared, inputs, vendor,
                  *, register):
    overlay = prepared[0]
    dependencies = (overlay, tree/'AGENTS.md', tree/'CLAUDE.md') if mode == 'private' else (overlay,)
    outputs = {tree/name for name in prepared[2]} | {tree/GUIDE}

    def replace_file(staged, path):
        if path not in inputs:
            raise DirtyManagedFiles(path.name)
        dependencies_to_check = dependencies if path in outputs else ()
        for other in (*dependencies_to_check, path):
            if other.is_relative_to(tree):
                safe_path(tree, other.relative_to(tree))
            if file_input(other) != inputs[other]:
                raise DirtyManagedFiles(other.name)
        replace_checked_file(staged, path, inputs[path])

    write_sync(tree, common, mode, kit, manifest, registry, prepared, register=register,
               keep_overlay=True, replace_file=replace_file,
               replace_vendor=lambda kit, path: replace_checked_vendor(kit, path, vendor),
               remove_file=lambda path: replace_file(None, path))

def manages_guide(repo, out, prior):
    return GUIDE in out or GUIDE in prior or is_generated_guide(repo/GUIDE)


def rollout_check(repo, mode, out, old_state, pending, manifest):
    prior = old_state.get('outputs', {})
    names = set(out) | set(prior)
    if manages_guide(repo, out, prior):
        names.add(GUIDE)
    paths = sorted(names)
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
                    not (guard and (name in out or name == GUIDE) and actual == wanted
                         and pending.get('before', {}).get(name) == before[name]
                         and pending.get('desired', {}).get(name) == wanted)):
                raise DirtyManagedFiles(name)
    return {'hash': manifest['hash'], 'before': before, 'desired': desired}


def guarded_sync(path, source, tag, expected_common, mode, old_pin, commit):
    if mode == 'shared':
        raise ValueError('shared repositories must adopt releases via their own flow')
    if mode != 'private':
        raise ValueError('invalid registered rollout mode')
    repo = path.absolute()
    common = Path(expected_common).resolve()
    with registry_lock():
        # Resolve under the registry lock, before even looking at output paths.
        if checkout_identity(path) != (repo, common):
            raise ValueError('registered Git identity changed')
        registry = load_registry()
        entry = registry.get(expected_common, {})
        # Legacy entries may name a worktree that has since been pruned.
        # The canonical target's identity and the registry key are authoritative.
        if (repo != registered_root(common, entry.get('repo', repo))
                or entry.get('mode') != mode
                or entry.get('version') not in (old_pin, tag)):
            raise ValueError('registered rollout target changed')
        if ref(source, f'refs/tags/{tag}') != commit:
            raise ValueError('pinned source tag changed')
        kit, manifest = snapshot(source, tag)
        if manifest['commit'] != commit:
            raise ValueError('pinned source commit changed')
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
            if entry.get('repo') != str(repo):
                entry['repo'] = str(repo)
                save_registry(registry)
            # Release calls doctor even on this fast path, so drift stays visible.
            return 0
        plans = {}
        try:
            for tree, old_state in entries.items():
                overlay = sync_overlay_path(tree, common, mode)
                managed_readers = ['AGENTS.md', 'CLAUDE.md']
                if mode == 'private':
                    managed_readers.append('CLAUDE.local.md')
                inputs = {safe_path(tree, name): file_input(tree/name) for name in managed_readers}
                if overlay.is_relative_to(tree):
                    safe_path(tree, overlay.relative_to(tree))
                inputs[overlay] = file_input(overlay)
                if inputs[overlay] is None:
                    raise DirtyManagedFiles('registered overlay is missing')
                if mode == 'private':
                    inputs[common/'info/exclude'] = file_input(common/'info/exclude')
                vendor = vendor_input(tree/'.agent-kit') if mode == 'shared' else None
                prepared = prepare_sync(tree, common, mode, kit, None)
                outputs = set(prepared[2])
                if manages_guide(tree, prepared[2], old_state.get('outputs', {})):
                    outputs.add(GUIDE)
                for name in outputs:
                    path = safe_path(tree, name)
                    if path not in inputs:
                        inputs[path] = file_input(path)
                pending = state_path(common, tree).with_suffix('.release.json')
                checkpoint = rollout_check(tree, mode, prepared[2], old_state,
                                           read_state(pending), manifest)
                if mode == 'private':
                    check_hooks(tree, common)
                plans[tree] = prepared, pending, checkpoint, inputs, vendor

            for tree, (prepared, pending, checkpoint, inputs, vendor) in plans.items():
                if identity(tree) != (tree, common):
                    raise ValueError('registered worktree identity changed')
                # The registry lock coordinates kit writers. A final byte/mode
                # comparison after staging each write catches intervening user edits.
                rollout_check(tree, mode, prepared[2], prepared[4], read_state(pending), manifest)
                if mode == 'private':
                    atomic(pending, json.dumps(checkpoint) + '\n')
                write_checked(tree, common, mode, kit, manifest, registry, prepared,
                              inputs, vendor, register=tree == repo)
                if mode == 'private':
                    pending.unlink()
        except DirtyManagedFiles:
            return 3
    return 0
