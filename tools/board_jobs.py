"""Keep heavy job execution evidence on its repository-scoped item."""
from pathlib import Path

from . import board_store as store


TERMINAL = frozenset(('passed', 'failed', 'launch_failed'))


def target(deliverable, repository_key=None):
    if not store.SLUG.fullmatch(deliverable):
        raise ValueError('heavy --deliverable requires a board item slug')
    root, common, repository = store.context(Path.cwd())
    if repository_key and repository['repository_key'] != repository_key:
        raise ValueError('heavy job repository changed')
    return store.board_directory(), repository, root, common


def attach(context, deliverable, identifier, label, job_class):
    if not 1 <= len(label) <= 120 or not label.strip() or any(ord(char) < 32 for char in label):
        raise ValueError('heavy --label requires a single line of up to 120 characters')
    with store.transaction(*context, preserve_repository=True) as data:
        item = data['items'].get(deliverable)
        if not item or item['status'] == 'done':
            raise ValueError('heavy job requires an open deliverable in this repository')
        item['jobs'].append({'notification_id': identifier, 'label': label, 'kind': job_class,
                             'status': 'queued', 'submitted_at': store.iso(store.now())})


def update(context, deliverable, identifier, status, *, started=False, exit_code=None):
    with store.transaction(*context, preserve_repository=True) as data:
        item = data['items'].get(deliverable)
        job = next((row for row in item['jobs'] if row.get('notification_id') == identifier), None) if item else None
        if job is None:
            raise ValueError('attached heavy job is unavailable')
        if job['status'] in TERMINAL:
            return
        at = store.iso(store.now())
        job['status'] = status
        if started:
            job.setdefault('started_at', at)
        if status in TERMINAL:
            job['finished_at'] = at
            if exit_code is not None:
                job['exit_code'] = exit_code
