"""Abandon an unpublished attempt using checked filesystem and Git updates."""
import contextlib
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import tempfile
import unicodedata

from tools.evidence import stamp
from tools.release import (MAIN, TAG, ReleaseError, acquire_live_main, ancestor,
                           atomic, check_checkout, digest, git, git_context, live_origin, recovery_bytes,
                           ref, regular_blob, release_files, tag_state, version_tuple, write_bytes)
from tools.release_gate import CANCELLATION_SIGNALS

DIRECTORY = ['directory']
DIRECTORY_FD = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextlib.contextmanager
def finish_index_transaction():
    interrupted = False

    def defer(signum, frame):
        nonlocal interrupted
        interrupted = True

    previous = {sig: signal.signal(sig, defer) for sig in CANCELLATION_SIGNALS}
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, CANCELLATION_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if interrupted:
        raise ReleaseError('abort interrupted after the index transaction; rerun abort to finish')


def materialize(common, directory, stage, commit, lease):
    metadata = stage/'git'
    tree = stage/'tree'
    metadata.mkdir(parents=True, mode=0o700)
    tree.mkdir(mode=0o700)
    (metadata/'commondir').write_text(str(common) + '\n')
    (metadata/'HEAD').write_text(commit + '\n')
    if (directory/'config.worktree').is_file():
        shutil.copyfile(directory/'config.worktree', metadata/'config.worktree')
    git(tree, '-c', 'core.hooksPath=/dev/null', '-c', 'core.splitIndex=false',
        '-c', 'core.sparseCheckout=false', f'--git-dir={metadata}', f'--work-tree={tree}',
        'checkout', '--force', '--detach', commit, pass_fds=(lease,))
    return tree, metadata/'index'


def image(path, *, dir_fd=None):
    try:
        info = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISDIR(info.st_mode):
        return DIRECTORY
    if stat.S_ISLNK(info.st_mode):
        return ['symlink', os.readlink(path, dir_fd=dir_fd)]
    if not stat.S_ISREG(info.st_mode):
        raise ReleaseError(f'not a regular file or symlink: {path!s}')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd), 'rb') as file:
        mode = os.fstat(file.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise ReleaseError(f'not a regular file: {path!s}')
        return ['file', stat.S_IMODE(mode), hashlib.file_digest(file, 'sha256').hexdigest()]


def git_image(value):
    if value and value[0] == 'file':
        return [value[0], bool(value[1] & 0o111), value[2]]
    return value


def write_state(pending, state):
    atomic(pending, json.dumps(state, indent=2) + '\n')


def saved_path(root, name, prefix):
    if not isinstance(name, str) or not name.startswith(prefix) or Path(name).name != name:
        raise ReleaseError('abort recovery contains an invalid staging location')
    path = root/name
    if path.is_symlink():
        raise ReleaseError('abort staging location is a symlink')
    return path


def owned_lock(lock, staged):
    return (not lock.is_symlink() and not staged.is_symlink() and staged.is_file()
            and lock.is_file() and os.path.samestat(lock.stat(), staged.stat()))


def lock_index(lock, staged):
    try:
        os.link(staged, lock)
    except FileExistsError:
        if not owned_lock(lock, staged):
            raise ReleaseError('Git is updating the index; abort will not replace an unrelated index lock') from None


def filesystem_name(parent, name):
    names = os.listdir(parent)
    if name in names:
        return name
    equivalent = [entry for entry in names
                  if unicodedata.normalize('NFC', entry) == unicodedata.normalize('NFC', name)]
    if not equivalent:
        return None
    try:
        requested = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return next((entry for entry in equivalent if os.path.samestat(
        requested, os.stat(entry, dir_fd=parent, follow_symlinks=False))), None)


def tree_image(tree, name):
    with path_parent(tree, name, False) as (parent, leaf):
        actual = filesystem_name(parent, leaf) if parent is not None else None
        return image(actual, dir_fd=parent) if actual is not None else None


def tree_paths(repo, commit):
    paths = {}
    for entry in git(repo, 'ls-tree', '-r', '-t', '-z', commit).stdout.split(b'\0'):
        if entry:
            fields, name = entry.split(b'\t', 1)
            paths[os.fsdecode(name)] = fields.startswith(b'040000 ')
    return paths


def check_directory_contents(repo, source_paths, directories, name):
    def check(parent, path, leaf):
        directory = os.open(leaf, DIRECTORY_FD, dir_fd=parent)
        try:
            expected = {filesystem_name(directory, entry): f'{path}/{entry}'
                        for entry in directories.get(path, ())}
            for entry in os.listdir(directory):
                if entry not in expected:
                    raise ReleaseError(f'{path}/{entry!s} blocks safe restoration of {name!r}')
                tracked = expected[entry]
                if source_paths[tracked]:
                    check(directory, tracked, entry)
        finally:
            os.close(directory)

    with path_parent(repo, name, False) as (parent, leaf):
        actual = filesystem_name(parent, leaf) if parent is not None else None
        if actual is None:
            raise ReleaseError(f'tracked directory {name!r} is missing from the checkout')
        check(parent, name, actual)


def check_directory_replacements(repo, source_paths, target_paths):
    directories = {}
    for path in source_paths:
        local = Path(path)
        directories.setdefault(local.parent.as_posix(), []).append(local.name)
    target_spellings = {}
    for name in target_paths:
        target_spellings.setdefault(unicodedata.normalize('NFC', name).casefold(), []).append(name)
    for name, directory in source_paths.items():
        if not directory or target_paths.get(name) is True:
            continue
        if name in target_paths:
            check_directory_contents(repo, source_paths, directories, name)
            continue
        aliases = target_spellings.get(unicodedata.normalize('NFC', name).casefold(), ())
        if any(os.path.lexists(repo/alias) and os.path.samefile(repo/name, repo/alias) for alias in aliases):
            check_directory_contents(repo, source_paths, directories, name)


def materialized_image(tree, paths, name):
    if name in paths:
        if (value := tree_image(tree, name)) is None:
            raise ReleaseError(f'tracked path {name!r} is missing from the staged checkout')
        return value
    return None


def plan_paths(repo, source_tree, target_tree, spool, plan, source, target, editing):
    paths = {os.fsdecode(raw) for raw in git(repo, 'diff', '--name-only', '--no-renames', '-z',
                                            source, target).stdout.split(b'\0') if raw}
    edits = release_files(repo, plan['tag'], source) if editing and source == plan['candidate'] else {}
    source_paths, target_paths = tree_paths(repo, source), tree_paths(repo, target)
    check_directory_replacements(repo, source_paths, target_paths)
    paths.update(name for name, directory in source_paths.items() if directory and name not in target_paths)
    changes = []
    for number, name in enumerate(sorted(paths | edits.keys())):
        rel = Path(name)
        if rel.is_absolute() or any(part in ('..', '.git') for part in rel.parts):
            raise ReleaseError(f'unsafe tracked path in abort: {name!r}')
        before = materialized_image(source_tree, source_paths, name)
        after = materialized_image(target_tree, target_paths, name)
        actual = tree_image(repo, name)
        authorized = git_image(actual) == git_image(before)
        if name in edits and actual and actual[0] == 'file' and not actual[1] & 0o111:
            authorized |= actual[2] == digest(edits[name])
        if not authorized:
            raise ReleaseError(f'{name!r} changed since the approved release or blocks safe restoration')
        if actual == after:
            continue
        slot = str(number)
        if after not in (None, DIRECTORY):
            shutil.copy2(target_tree/rel, spool/f'new-{slot}', follow_symlinks=False)
        changes.append({'name': name, 'slot': slot, 'before': actual, 'after': after})
    # Remove tracked files before creating paths underneath them.
    return sorted(changes, key=lambda change: (
        change['after'] not in (None, DIRECTORY), -change['name'].count('/')))


@contextlib.contextmanager
def path_parent(repo, name, create):
    parts = Path(name).parts
    current = os.open(repo, DIRECTORY_FD)
    try:
        for part in parts[:-1]:
            try:
                if filesystem_name(current, part) is None:
                    raise FileNotFoundError(part)
                child = os.open(part, DIRECTORY_FD, dir_fd=current)
            except (FileNotFoundError, NotADirectoryError):
                if not create:
                    yield None, parts[-1]
                    return
                try:
                    os.mkdir(part, dir_fd=current)
                except FileExistsError:
                    if filesystem_name(current, part) is None:
                        raise ReleaseError(f'an unexpected spelling blocks {name!r}') from None
                child = os.open(part, DIRECTORY_FD, dir_fd=current)
            os.close(current)
            current = child
        yield current, parts[-1]
    finally:
        os.close(current)


def apply_path(repo, spool, change):
    path, slot = change['name'], change['slot']
    before, after = change['before'], change['after']
    displaced = spool/f'old-{slot}'
    replacement = spool/f'new-{slot}'
    installs = after not in (None, DIRECTORY)
    with path_parent(repo, path, installs) as (parent, name):
        if parent is None:
            if before == DIRECTORY or image(displaced) == before:
                return
            raise ReleaseError(f'{path!r} disappeared during abort')
        actual_name = filesystem_name(parent, name)
        actual = image(actual_name, dir_fd=parent) if actual_name is not None else None
        if before == DIRECTORY and not installs:
            if actual == DIRECTORY:
                try:
                    os.rmdir(actual_name, dir_fd=parent)
                except OSError as error:
                    if error.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                        raise
            elif actual is not None:
                raise ReleaseError(f'{path!r} changed during abort')
            return
        if actual == DIRECTORY and before == DIRECTORY and installs:
            os.rmdir(actual_name, dir_fd=parent)  # Git cannot replace a nonempty directory safely.
            actual = None
        saved = image(displaced)
        if saved is not None and saved != before:
            raise ReleaseError(f'an unexpected version of {path!r} is preserved at {displaced}')
        if not installs and saved == before and actual == after:
            return
        if installs and actual == after and (saved is not None or before in (None, DIRECTORY)):
            if os.path.samestat(os.stat(name, dir_fd=parent, follow_symlinks=False), replacement.lstat()):
                return
        if before not in (None, DIRECTORY) and saved is None:
            if actual != before:
                raise ReleaseError(f'{path!r} changed during abort')
            os.rename(actual_name, displaced, src_dir_fd=parent)
            if image(displaced) != before:
                with contextlib.suppress(FileExistsError):
                    os.link(displaced, name, dst_dir_fd=parent, follow_symlinks=False)
                raise ReleaseError(f'an unexpected version of {path!r} is preserved at {displaced}')
            actual = None
        if actual is not None:
            raise ReleaseError(f'{path!r} changed during abort')
        if installs:
            try:
                os.link(replacement, name, dst_dir_fd=parent, follow_symlinks=False)
            except FileExistsError:
                raise ReleaseError(f'{path!r} was recreated during abort') from None


def recovery_directory(repo, directory):
    device = repo.stat().st_dev
    for root in (directory, *repo.parents):
        # Git cannot stage its administrative .git directories. A different
        # location must also be outside every enclosing checkout.
        enclosing = (root, *root.parents)
        if '.git' not in root.parts and any(os.path.lexists(path/'.git') for path in enclosing):
            continue
        if root.stat().st_dev != device:
            continue
        try:
            return Path(tempfile.mkdtemp(prefix='.agent-kit-abort-', dir=root))
        except PermissionError:
            continue
    raise ReleaseError('abort needs a writable recovery directory on the checkout filesystem outside its tracked tree')


def prepare_index(repo, common, directory, index, pending, state, head, live, stage, spool, lease):
    phase = state['abort']
    staged_index = stage/'pending-index'
    staged_index.chmod(stat.S_IMODE(index.stat().st_mode))
    check_checkout(repo, state['plan'], state, index_locked=True)
    if ref(repo, 'HEAD') != head:
        raise ReleaseError('local main changed during abort')
    source_tree, _ = materialize(common, directory, stage/'source', head, lease)
    target_tree, target_index = materialize(common, directory, stage/'target', live, lease)
    paths = plan_paths(repo, source_tree, target_tree, spool, state['plan'], head, live, state.get('editing'))
    staged_index.write_bytes(target_index.read_bytes())
    manifest = json.dumps(paths, indent=2).encode()
    write_bytes(spool/'paths.json', manifest)
    phase['paths_hash'] = digest(manifest)
    phase['index_hash'] = digest(staged_index.read_bytes())
    write_state(pending, state)


def create_transaction(repo, common, directory, index, pending, state, head, live):
    phase = state['abort']
    lock = index.with_name(index.name + '.lock')
    stage = Path(tempfile.mkdtemp(prefix='agent-kit-abort-', dir=directory))
    try:
        spool = recovery_directory(repo, directory)
    except (OSError, ReleaseError):
        stage.rmdir()
        raise
    staged_index = stage/'pending-index'
    staged_index.touch(mode=0o600)
    phase['stage'] = stage.name
    phase['spool'] = spool.name
    phase['spool_root'] = str(spool.parent)
    write_state(pending, state)
    try:
        with (stage/'lease').open('x') as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            lock_index(lock, staged_index)
            prepare_index(repo, common, directory, index, pending, state, head, live, stage, spool, lease.fileno())
    except (ReleaseError, OSError):
        # No operator files have moved during planning.
        if owned_lock(lock, staged_index):
            lock.unlink()
        if spool.is_dir():
            shutil.rmtree(spool)
        if stage.is_dir():
            shutil.rmtree(stage)
        raise
    return stage, spool


def transaction_paths(spool, phase):
    manifest = (spool/'paths.json').read_bytes()
    if digest(manifest) != phase['paths_hash']:
        raise ReleaseError('the abort transaction path manifest no longer matches its saved hash')
    return json.loads(manifest)


def stop_transaction(pending, state, lock, stage, spool, reason):
    phase = state['abort']
    if 'stopped' not in phase:
        phase['stopped'] = reason
        write_state(pending, state)
    if owned_lock(lock, stage/'pending-index'):
        lock.unlink()
    raise ReleaseError(f'{phase["stopped"]}. Recovery files remain at {spool}. '
                       f'Reconcile local main and its index at {phase["target"]}, then rerun abort')


def resume_transaction(repo, index, pending, state, stage, spool):
    phase = state['abort']
    head, live = phase['source'], phase['target']
    lock = index.with_name(index.name + '.lock')
    staged_index = stage/'pending-index'
    if not owned_lock(lock, staged_index):
        raise ReleaseError(f'abort no longer owns the index lock; the current index was preserved. Recovery files {spool}')
    current = ref(repo, 'HEAD')
    if current not in (head, live):
        stop_transaction(pending, state, lock, stage, spool, 'local main changed during abort')
    if staged_index.is_symlink() or digest(staged_index.read_bytes()) != phase['index_hash']:
        raise ReleaseError('the abort transaction index no longer matches its saved hash')
    try:
        git_context(repo, index_locked=True)
        for change in transaction_paths(spool, phase):
            try:
                apply_path(repo, spool, change)
            except ReleaseError as error:
                stop_transaction(pending, state, lock, stage, spool, str(error))
            except OSError as error:
                stop_transaction(pending, state, lock, stage, spool,
                                 f'{change["name"]!r} blocks safe restoration ({error.strerror})')
        if current == head:
            origin, refs = live_origin(repo)
            plan = state['plan']
            if origin != plan['origin'] or any(tag_state(repo, plan['tag'], refs)):
                stop_transaction(pending, state, lock, stage, spool, 'the tag or origin changed during abort')
        if head != live and current != live:
            moved = git(repo, 'update-ref', '-m', f'Abort release {state["plan"]["tag"]}', MAIN, live, head,
                        allowed=(0, 1, 128))
            if moved.returncode:
                stop_transaction(pending, state, lock, stage, spool,
                                 'local main changed during abort; the new commit was preserved')
        if not owned_lock(lock, staged_index):
            raise ReleaseError('abort lost ownership of the index lock; the current index was preserved')
        os.replace(lock, index)
    except (ReleaseError, OSError) as error:
        if not phase.get('stopped'):
            print(f'Abort recovery files {spool}')
        if isinstance(error, ReleaseError):
            raise
        raise ReleaseError(f'could not finish the abort transaction; retry from this worktree ({error.strerror})') from None


def finish_abort(repo, pending, state, stage, spool, head):
    check_checkout(repo, state['plan'], None, expected_head=head)
    state['abort']['completed'] = True
    write_state(pending, state)
    if spool and spool.is_dir():
        # A writer can still hold an open descriptor to an original. Retain
        # those inodes and the manifest until the operator explicitly removes them.
        for change in transaction_paths(spool, state['abort']):
            replacement = spool/f'new-{change["slot"]}'
            with path_parent(repo, change['name'], False) as (parent, name):
                actual = filesystem_name(parent, name) if parent is not None else None
                if actual is not None and os.path.lexists(replacement):
                    if os.path.samestat(replacement.lstat(), os.stat(actual, dir_fd=parent, follow_symlinks=False)):
                        replacement.unlink()
        print(f'Displaced originals and path manifest {spool}')
    if stage and stage.is_dir():
        shutil.rmtree(stage)
    pending.unlink()
    print(f'Finished the local abort of {state["plan"]["tag"]} at {head}.')


def installed_index(repo, plan, index, lock, phase):
    if 'index_hash' not in phase or not index.is_file() or os.path.lexists(lock):
        return False
    if phase['index_hash'] == digest(index.read_bytes()):
        return True
    # A Git status after the index installation can refresh its stat data.
    # A clean target tree and index are equivalent evidence of installation.
    try:
        check_checkout(repo, plan, None, expected_head=phase['target'])
    except ReleaseError:
        return False
    return True


def discard_private_stage(lock, stage, spool):
    # Git inherits the lease while using its private index. A hard exit of the
    # release process cannot turn a still-running Git checkout into a stale lock.
    if not stage.is_dir():
        return
    with (stage/'lease').open('a') as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReleaseError('the private abort checkout is still running; retry after it exits') from None
        if owned_lock(lock, stage/'pending-index'):
            lock.unlink()
        if spool and spool.is_dir():
            shutil.rmtree(spool)
        shutil.rmtree(stage)


def abort_release(repo, common, tag):
    pending = common/f'agent-kit-release-{tag}.json'
    raw = recovery_bytes(pending)
    if raw is None:
        raise ReleaseError(f'no release recovery record for {tag}')
    state = json.loads(raw)
    plan = state['plan']
    if plan['tag'] != tag:
        raise ReleaseError('release tag changed since approval')
    if state.get('commit') or state.get('published'):
        raise ReleaseError('a release commit or publication is already recorded; resume the approved release')
    directory, index = (Path(os.fsdecode(path)) for path in git(
        repo, 'rev-parse', '--absolute-git-dir', '--path-format=absolute', '--git-path', 'index').stdout.splitlines())
    phase = state.get('abort', {})
    if phase and phase.get('git_dir') != str(directory):
        raise ReleaseError('abort must resume in the worktree that started the transition')
    stage = saved_path(directory, phase['stage'], 'agent-kit-abort-') if 'stage' in phase else None
    spool_root = Path(phase.get('spool_root', directory))
    if spool_root not in (directory, *repo.parents):
        raise ReleaseError('abort recovery directory no longer matches the initiating checkout')
    spool = saved_path(spool_root, phase['spool'], '.agent-kit-abort-') if 'spool' in phase else None
    lock = index.with_name(index.name + '.lock')
    if phase.get('stopped'):
        # A stopped transaction may already have released its lock. Finalize
        # only a clean target that the operator has reconciled themselves.
        if owned_lock(lock, stage/'pending-index'):
            lock.unlink()
        if ref(repo, 'HEAD') == phase['target']:
            finish_abort(repo, pending, state, stage, spool, phase['target'])
            return
        stop_transaction(pending, state, lock, stage, spool, phase['stopped'])
    if stage and not phase.get('index_hash'):
        # Recover an owned private checkout before relying on the network.
        discard_private_stage(lock, stage, spool)
        phase.pop('spool', None)
        phase.pop('spool_root', None)
        phase.pop('stage')
        write_state(pending, state)
        stage = spool = None
    origin, refs = live_origin(repo)
    if plan['origin'] != origin:
        if phase.get('index_hash'):
            stop_transaction(pending, state, lock, stage, spool, 'release tag or origin changed since approval')
        raise ReleaseError('release tag or origin changed since approval')
    head = ref(repo, 'HEAD')
    existing_tag = any(tag_state(repo, tag, refs))
    if phase.get('target') == head and (phase.get('completed') or
            installed_index(repo, plan, index, lock, phase) or existing_tag and stage is None):
        finish_abort(repo, pending, state, stage, spool, head)
        return
    if phase.get('index_hash'):
        if head == phase.get('source') and existing_tag:
            stop_transaction(pending, state, lock, stage, spool, 'the tag was published during abort')
        with finish_index_transaction():
            resume_transaction(repo, index, pending, state, stage, spool)
            finish_abort(repo, pending, state, stage, spool, phase['target'])
        return
    if existing_tag:
        raise ReleaseError('a local or published release tag already exists')
    live = refs[MAIN]
    acquire_live_main(repo, live)
    version = 'v' + regular_blob(repo, live, 'VERSION').strip().decode('ascii')
    if (not ancestor(repo, plan['base'], live) or not TAG.fullmatch(version)
            or version_tuple(version) >= version_tuple(tag)):
        raise ReleaseError('live origin/main no longer matches an unpublished release base')
    if head not in {live, phase.get('target'), phase.get('source'),
                    plan['base'], *(tip for _, tip in plan['branches'])}:
        raise ReleaseError('local main is not an approved release tip or live origin/main')
    check_checkout(repo, plan, state)
    if live_origin(repo) != (origin, refs) or ref(repo, 'HEAD') != head:
        raise ReleaseError('local or live refs changed during abort; try again')
    check_checkout(repo, plan, state)
    run = stamp()
    if not phase:
        backup = pending.with_name(f'{pending.stem}.aborted-{run}.json')
        write_bytes(backup, raw)
        print(f'Release recovery backup {backup}')
    if not ancestor(repo, head, live):
        recovery_ref = f'refs/agent-kit/aborted/{tag}/{run}'
        git(repo, 'update-ref', recovery_ref, head, '0' * len(head))
        print(f'Recovery ref {recovery_ref}')
    state['abort'] = {'source': head, 'target': live, 'git_dir': str(directory)}
    write_state(pending, state)
    with finish_index_transaction():
        stage, spool = create_transaction(repo, common, directory, index, pending, state, head, live)
        resume_transaction(repo, index, pending, state, stage, spool)
    finish_abort(repo, pending, state, stage, spool, live)
