"""Private subscription state and durable event delivery for detached PR watches."""
import contextlib
import fcntl
import hashlib
import json
import os
import uuid

import notifications


def record(identifier):
    return notifications.record(identifier, notifications.root() / 'pr-watch')


def subscription_id(host, repo, pr, head, target, idle_workflows=()):
    settings = [host.lower(), repo.lower(), pr, head, target]
    if idle_workflows:
        settings.append(sorted(set(idle_workflows)))
    key = json.dumps(settings)
    return hashlib.sha256(key.encode()).hexdigest()[:32]


@contextlib.contextmanager
def lease(identifier):
    directory = notifications.root() / 'pr-watch'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if len(identifier) != 32 or any(ch not in '0123456789abcdef' for ch in identifier):
        raise ValueError('invalid PR watch registration ID')
    fd = os.open(directory / (identifier + '.lease'), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        os.close(fd)


def recover(identifier):
    with record(identifier) as (_, row):
        if row is None:
            raise ValueError('PR watch registration not found')
        if row['state'] == 'watching':
            with lease(identifier) as fd:
                if fd is not None:
                    row['state'] = 'interrupted'
    for event in row['events']:
        with notifications.record(event['id']) as (_, delivery):
            event['delivery'] = delivery['state'] if delivery else 'queued'
    return row


def changes(previous, snapshot):
    ci = snapshot.get('ci')
    if ci and ci != 'pending' and ci != previous.get('ci'):
        yield 'ci', 'CI: ' + ci.upper()
    reviews = snapshot.get('reviews', {})
    arrivals = sorted(reviews.keys() - previous.get('reviews', {}).keys())
    codex = snapshot.get('codex')
    codex_changed = codex and (codex != previous.get('codex')
                              or snapshot.get('codex_findings') != previous.get('codex_findings'))
    if arrivals or codex_changed:
        lines = [f"New exact-head reviews: {len(arrivals)}"] if arrivals else []
        if codex_changed:
            lines.append('Codex review: ' + codex)
            findings = snapshot.get('codex_findings', [])
            lines.extend(f'- {title[:180]} [{priority}]' for title, priority in findings[:12])
            if len(findings) > 12:
                lines.append(f'{len(findings) - 12} more findings in the saved observation.')
        yield 'reviews', '\n'.join(lines)
    old = previous.get('threads', {})
    threads = snapshot.get('threads', {})
    resolved = sum(value and old.get(key) is not True for key, value in threads.items())
    reopened = sum(not value and old.get(key) is True for key, value in threads.items())
    if resolved or reopened:
        yield 'threads', (f'Exact-head review threads: {resolved} resolved, {reopened} reopened, '
                          f'{sum(not value for value in threads.values())} unresolved')
    errors = snapshot.get('observation_errors', {})
    degraded = errors.keys() - previous.get('observation_errors', {}).keys()
    if ci == 'polling failed':
        degraded.discard('CI')
    if degraded:
        yield 'observation_errors', ('Observation incomplete: ' +
                                     '\n'.join(f'{name}: {errors[name]}' for name in sorted(degraded)))
    for key in ('watch', 'review_policy'):
        if (value := snapshot.get(key)) and value != previous.get(key):
            yield key, value


def publish(identifier, update, ci_report=None):
    """Commit observations and event IDs before sending through the shared outbox."""
    with record(identifier) as (path, row):
        if row['pid'] != os.getpid():
            return
        previous = row['snapshot']
        header = f"PR watch: {row['repo']}#{row['pr']}\nHead: {row['head']}"
        for category, report in changes(previous, update):
            body = ci_report if category == 'ci' and ci_report else f'{header}\n{report}'
            row['events'].append({'id': uuid.uuid4().hex, 'kind': category, 'report': body[:3900]})
        row['snapshot'] = {**previous, **update}
        # A dismissed or hidden review may reappear without a new submission.
        if 'reviews' in update:
            row['snapshot']['reviews'] = {**previous.get('reviews', {}), **update['reviews']}
        notifications.save(path, row)
    drain(row)


def drain(row):
    for event in row['events']:
        identifier, report = event['id'], event['report']
        with notifications.record(identifier) as (_, delivery):
            if delivery and delivery['state'] != 'pending':
                continue
        notifications.enqueue(identifier, 'pr-watch-event', row['route'], row['log'], report,
                              caller=row.get('caller'))
        notifications.deliver(identifier, report, probe_window=15)


def finish(identifier):
    with record(identifier) as (path, row):
        if row['pid'] == os.getpid():
            row['state'] = 'finished'
            notifications.save(path, row)
