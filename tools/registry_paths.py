"""Resolve a machine registry entry to its repository's primary worktree."""
from pathlib import Path
import os
import subprocess
import tempfile


def git_checkout_env():
    """Keep process-local Git selectors from overriding a checkout path."""
    env = os.environ.copy()
    for name in ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_PREFIX'):
        env.pop(name, None)
    env['GIT_OPTIONAL_LOCKS'] = '0'
    return env


def transient_checkout(path):
    path = Path(path).resolve()
    roots = [Path('/tmp'), Path('/private/tmp'), Path(tempfile.gettempdir()),
             Path(os.environ.get('PASEO_HOME') or Path.home()/'.paseo')/'worktrees']
    if tmpdir := os.environ.get('TMPDIR'):
        roots.append(Path(tmpdir))
    return (any(path.is_relative_to(root.resolve()) for root in roots)
            or any(pair == ('.paseo', 'worktrees') for pair in zip(path.parts, path.parts[1:])))


def registered_root(common, registered, fallback=None):
    """Return Git's primary worktree, preserving stable roots for bare repos."""
    common = Path(common).resolve()
    registered = Path(registered).resolve()
    fallback = Path(fallback).resolve() if fallback is not None else None
    configured = configured_worktree(common)
    result = subprocess.run(
        ['git', '--git-dir', str(common), 'worktree', 'list', '--porcelain', '-z'],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=git_checkout_env())
    if result.returncode:
        return verified_root(common, (configured, registered, fallback), registered)

    records = []
    for raw in result.stdout.split(b'\0'):
        if not raw:
            continue
        field = raw.decode(errors='surrogateescape')
        if field.startswith('worktree '):
            records.append({'path': Path(field[9:]).resolve(), 'bare': False})
        elif field == 'bare' and records:
            records[-1]['bare'] = True

    # The first porcelain record is Git's primary worktree. A bare repository
    # has no checkout to update, so retain the registered checkout root.
    primary = records[0]['path'] if records and not records[0]['bare'] else None
    candidates = (primary, configured, registered, fallback)
    return verified_root(common, candidates, registered)


def configured_worktree(common):
    result = subprocess.run(
        ['git', '--git-dir', str(common), 'config', '--get', 'core.worktree'],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=git_checkout_env())
    if result.returncode:
        return None
    configured = Path(result.stdout.decode().strip())
    return (configured if configured.is_absolute() else common/configured).resolve()


def checkout_identity(path):
    path = Path(path).resolve()
    env = git_checkout_env()
    try:
        inside = subprocess.run(
            ['git', '-C', str(path), 'rev-parse', '--is-inside-work-tree'], check=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        if inside.stdout.strip() != b'true':
            return None
        top = Path(subprocess.run(
            ['git', '-C', str(path), 'rev-parse', '--show-toplevel'], check=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env
        ).stdout.decode().strip()).resolve()
        common = Path(subprocess.run(
            ['git', '-C', str(top), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
            check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env
        ).stdout.decode().strip()).resolve()
    except (OSError, subprocess.CalledProcessError):
        return None
    # A separate Git admin directory without core.worktree can be mistaken
    # for its own working tree; it cannot be a safe project write target.
    if top == common or not path.is_relative_to(top):
        return None
    return top, common


def verified_root(common, candidates, unresolved):
    seen = set()
    for candidate in candidates:
        if candidate is None:
            continue
        candidate = Path(candidate).resolve()
        if candidate in seen:
            continue
        seen.add(candidate)
        identity = checkout_identity(candidate)
        if identity and identity[1] == common:
            top = identity[0]
            return top
    # Keep the registered value visible for reporting. Any write path still
    # validates the selected checkout against the registry common directory.
    return Path(unresolved).resolve()
