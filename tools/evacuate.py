"""Conservative ignored-data evacuation; links are evidence, never traversal roots."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
from .evidence import private_dirs, stamp
from .machine import evidence_directory, janitor_paths

SECRET = ('.env', '.env.*', '*.pem', '*.key', '*.p12', 'id_rsa*', 'id_dsa*', 'id_ecdsa*', 'id_ed25519*', '*credentials*', '*secret*')


def inventory(path, names, forbidden, rejected=None):
    from .worktrees import matches
    rows = {}
    def visit(relative):
        target = path/relative
        if any(parent.is_symlink() for parent in target.parents if parent != path and parent.is_relative_to(path)):
            raise ValueError('symlink ancestor in evidence source: '+str(relative))
        mode = target.lstat().st_mode
        basename = relative.name.lower()
        secret_file = (stat.S_ISREG(mode) and
                       basename not in {'.env.example', '.env.sample', '.env.template'} and
                       matches(basename, SECRET))
        if secret_file or any(matches('/'.join(relative.parts[:i]), forbidden)
               for i in range(1, len(relative.parts)+1)):
            if rejected is None:
                raise ValueError('secret-like path refuses evacuation: '+relative.as_posix())
            rejected.append(relative.as_posix())
        if stat.S_ISDIR(mode):
            for child in sorted(target.iterdir()):
                visit(child.relative_to(path))
        elif stat.S_ISREG(mode) or stat.S_ISLNK(mode):
            if stat.S_ISLNK(mode):
                content = os.fsencode(os.readlink(target))
                digest, size = hashlib.sha256(content).hexdigest(), len(content)
            else:
                with target.open('rb') as stream:
                    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                size = target.stat().st_size
            rows[relative.as_posix()] = (digest, size)
        else:
            raise ValueError('unsupported evidence file: '+str(relative))
    for name in names:
        visit(Path(name.rstrip('/')))
    return rows


def private_tree(path):
    """Tighten evacuated data without following or changing symlinks."""
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        path.chmod(0o700)
        for child in path.iterdir():
            private_tree(child)
    elif stat.S_ISREG(mode):
        path.chmod(0o600)


def same_device(source, destination):
    return source.stat().st_dev == destination.stat().st_dev


def _evacuate(repo, row, args, overlay, *, base, kit, prs, extra, cwds, discard=(), expected=None, **policy):
    from . import worktrees as w
    path = Path(row['worktree']).resolve()
    root = evidence_directory(overlay, repo)
    forbidden = janitor_paths(overlay, 'never_evacuate')
    def check():
        agents, owners, errors = w.discover(auto_hours=getattr(args, 'auto_hours', 24))
        info = w.classify(w.linked_row(repo, path, missing_link=policy.get('metadata') is not None),
                          base, kit, agents, owners,
                          prs=prs, extra=extra, errors=errors, cwds=w.process_cwds(),
                          abandoned=True, **policy)
        actual = (info['head'], info['branch'], info['workspace'])
        if expected is not None and actual != expected:
            raise ValueError('worktree identity changed before evacuation')
        if info['blockers'] and not args.dry_run:
            raise ValueError('evacuation blocked: '+'; '.join(info['blockers']))
        info['ignored_data'] = [name for name in info['ignored_data'] if not w.matches(name, discard)]
        return info
    info = check()
    names = info['ignored_data']
    if any(name.rstrip('/') == 'MANIFEST.sha256' for name in names):
        raise ValueError('evidence path collides with manifest')
    rejected = [] if args.dry_run else None
    files = inventory(path, names, forbidden, rejected)
    if rejected:
        info['blockers'].append('secret-like paths refuse evacuation: '+', '.join(rejected[:5]))
    total = sum(size for _, size in files.values())
    discarded = disposable_inventory(path, info['disposable_ignored'], info['head'])
    discarded_bytes = sum(item['size'] for item in discarded)
    info.update(evacuated_bytes=total, evacuated_files=len(files), discarded_bytes=discarded_bytes)

    info['action'] = f'would evacuate {len(files)} files / {total/10**9:.3f} GB'
    info['action'] += f'; discarded: reproducible environment {discarded_bytes/10**9:.3f} GB'
    if info['blockers']:
        info['action'] = 'blocked: '+'; '.join(info['blockers'])+'; '+info['action']
    if total > getattr(args, 'evacuate_remaining', float('inf')):
        raise ValueError('evacuation byte cap exceeded')
    if args.dry_run:
        return info
    common = Path(w.git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip())
    repo_name = common.parent.name if common.name == '.git' else common.name
    safe = lambda name: re.sub(r'[^A-Za-z0-9_-]+', '-', name).strip('-') or 'detached'
    destination = root/'_evacuated'/safe(repo_name)/(safe(info['branch'])+'-'+stamp())
    private_dirs(destination, root)
    info['evidence'] = str(destination)
    log = w.audit_path(args.audit_log)
    w.audit(log, info, 'evacuation-started', args.reason)
    cross = not same_device(path, destination)
    if cross and shutil.disk_usage(destination).free < math.ceil(total*1.1):
        raise ValueError('insufficient free space for evacuation (requires size + 10%)')
    verified = check()
    if (any(verified[key] != info[key] for key in ('head', 'branch', 'workspace'))
            or verified['ignored_data'] != names or inventory(path, names, forbidden) != files):
        raise ValueError('worktree changed before evacuation')
    # Recheck processes immediately before mutation too.
    if blocker := w.process_blocker(path, w.process_cwds()):
        raise ValueError('evacuation blocked: '+blocker)
    for name in names:
        source, target = path/name.rstrip('/'), destination/name.rstrip('/')
        private_dirs(target.parent, root)
        if cross:
            if source.is_symlink():
                target.symlink_to(os.readlink(source))
            elif source.is_dir():
                shutil.copytree(source, target, symlinks=True)
            else:
                shutil.copy2(source, target, follow_symlinks=False)
        else:
            source.rename(target)
    private_tree(destination)
    copied = inventory(destination, names, ())
    if copied != files:
        raise ValueError('evacuation verification failed; source retained for copied files')
    manifest = destination/'MANIFEST.sha256'
    fd = os.open(manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        os.fchmod(stream.fileno(), 0o600)
        for name, (digest, size) in sorted(files.items()):
            stream.write(f'{digest} {size} {json.dumps(name)}\n')
        stream.write('# discarded: reproducible environment (left in worktree for archive deletion)\n')
        for item in discarded:
            stream.write('# '+json.dumps(item, sort_keys=True)+'\n')
        stream.flush()
        os.fsync(stream.fileno())
    if cross:
        # Do not delete sources that changed while copying.
        if inventory(path, names, forbidden) != files:
            raise ValueError('source changed during copy; source retained')
        # Flush copied bytes and directory entries before retiring any source.
        for name in files:
            target = destination/name
            if not target.is_symlink():
                with target.open('rb') as stream:
                    os.fsync(stream.fileno())
        directories = [destination]+[p for p in destination.rglob('*') if p.is_dir() and not p.is_symlink()]
        for directory in [*reversed(directories), *destination.parents]:
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        check()
        if blocker := w.process_blocker(path, w.process_cwds()):
            raise ValueError('evacuation blocked: '+blocker)
        w.discard_ignored(path, names)
    info['action'] = 'evacuated'
    w.audit(log, info, 'evacuated', args.reason)
    return info


def evacuate(repo, row, args, overlay, **options):
    from . import worktrees as w
    try:
        return _evacuate(repo, row, args, overlay, **options)
    except (OSError, ValueError) as exc:
        if not args.dry_run:
            info = w.empty_info(row)
            info.update(action='evacuation-error', reasons=[str(exc)])
            try:
                w.audit(w.audit_path(args.audit_log), info, 'evacuation-error', args.reason)
            except OSError:
                pass
        raise


def disposable_inventory(path, names, head):
    """Size links themselves and record nearest existing lockfile without reading it."""
    locknames = ('uv.lock', 'poetry.lock', 'Pipfile.lock', 'requirements.lock',
                 'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'Cargo.lock')
    def size(target):
        mode = target.lstat().st_mode
        if stat.S_ISLNK(mode):
            return len(os.fsencode(os.readlink(target)))
        if stat.S_ISDIR(mode):
            return sum(size(child) for child in target.iterdir())
        return target.lstat().st_size
    rows = []
    for name in names:
        target = path/name.rstrip('/')
        lock = None
        for directory in (target.parent, *target.parent.parents):
            if not directory.is_relative_to(path):
                break
            for candidate in locknames:
                file = directory/candidate
                if file.is_file() and not file.is_symlink():
                    lock = file.relative_to(path).as_posix()
                    break
            if lock:
                break
        rows.append({'path': name.rstrip('/'), 'size': size(target),
                     'lockfile': lock, 'head': head if lock else None})
    return rows
