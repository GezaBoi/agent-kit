"""Read the locally recorded release and reminder worker state."""
import fcntl
import json
import os
from pathlib import Path
import re
import stat

from tools import board_reminder_worker as worker, board_store
from tools.registry_paths import checkout_identity
from tools.versions import relation, version_key


JOURNAL = re.compile(r'agent-kit-release-(v\d+\.\d+\.\d+)\.json', re.ASCII)


def read_local(path, maximum, *, private=False):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if private:
            board_store.ensure_private(info, 0o600, stat.S_ISREG)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('expected a regular local file')
        data = stream.read(maximum + 1)
        if len(data) > maximum:
            raise ValueError('local record is larger than expected')
        return data


def release_record(kit):
    identity = checkout_identity(kit)
    if not identity or identity[0] != kit.resolve():
        return None, {}
    _, common = identity
    try:
        candidates = sorted(
            ((version_key(match[1]), match[1], path) for path in common.glob('agent-kit-release-v*.json')
             if (match := JOURNAL.fullmatch(path.name)) and version_key(match[1]) is not None),
            reverse=True,
        )
        for _, tag, path in candidates:
            record = json.loads(read_local(path, 1024 * 1024, private=True))
            if not isinstance(record, dict) or record.get('abort'):
                continue
            plan = record.get('plan')
            if not isinstance(plan, dict) or plan.get('tag') != tag:
                continue
            published = record.get('published') is True
            progress = record.get('rollout')
            progress = progress if isinstance(progress, dict) else {}
            complete = progress.get('complete')
            projects = progress.get('projects')
            return ({
                'tag': tag, 'approved': True, 'published': published,
                'complete': complete if type(complete) is bool else None,
                'resume_command': f'agent-kit release {tag} --apply' if published and complete is False else None,
            }, projects if isinstance(projects, dict) else {})
    except (OSError, ValueError, RecursionError):
        pass
    return None, {}


def project_rollout(common, entry, version, release, progress):
    if not release['published']:
        return None
    row = progress.get(str(Path(common).resolve()))
    if entry['mode'] == 'shared':
        status = {'older': 'adoption_due', 'unknown': 'unknown'}.get(relation(version, release['tag']), 'adopted')
        return {'status': status, 'responsible_role': 'Project owner'}
    if not isinstance(row, dict) or row.get('status') not in ('checking', 'repair', 'verified'):
        return None
    if row['status'] == 'verified' and relation(version, release['tag']) != 'equal':
        return None
    report = {'status': row['status'], 'responsible_role': 'Release orchestrator'}
    if row.get('check') in ('doctor', 'sync'):
        report['check'] = row['check']
    if isinstance(row.get('worktree'), str):
        worktree = Path(row['worktree'])
        if worktree.is_absolute() and checkout_identity(worktree) == (worktree, Path(common).resolve()):
            report['worktree'] = worktree.name
    return report


def lock_in_use(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, 'rb') as stream:
        board_store.ensure_private(os.fstat(stream.fileno()), 0o600, stat.S_ISREG)
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def reminder_version():
    try:
        directory = board_store.board_directory()
        home = worker.paseo_home(os.environ)
        target = worker.target(directory, home)
        if target is None:
            return None
        if target['install'] is None:
            return {'status': 'off', 'version': None}
        version = read_local(Path(target['install'])/'VERSION', 128).decode().strip()
        if version_key(version) is None:
            return None
        running = lock_in_use(directory/worker.WORKER) and not lock_in_use(directory/worker.ADMISSION)
        if worker.target(directory, home) != target:
            return None
        return {'status': 'running' if running else 'selected', 'version': version}
    except (OSError, ValueError, RecursionError):
        return None
