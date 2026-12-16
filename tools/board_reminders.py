"""Send due Board check-ins and owner-question digests to local agents."""
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import time as clock, timedelta
import fcntl
from functools import cache
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import board_outside, board_question_check, board_store as store, notifications
from .agent_liveness import agent_directory, paseo_json, raw_record

ORCHESTRATORS = {'orchestrator', 'project orchestrator', 'main orchestrator'}
WORKER_INTERVAL = 60


def settings():
    config = store.work_board_settings()
    days = config.get('question_reminder_days', 3)
    if type(days) is not int or not 0 <= days <= 36500:
        raise ValueError('work_board.question_reminder_days must be a nonnegative day count')
    hours = config.get('question_reminder_quiet_hours', ['20:00', '08:00'])
    if not isinstance(hours, list) or len(hours) not in (0, 2):
        raise ValueError('work_board.question_reminder_quiet_hours must be [] or two local times')
    try:
        hours = tuple(clock.fromisoformat(value) for value in hours)
        if hours and (any(value.tzinfo or value.second or value.microsecond for value in hours) or hours[0] == hours[1]):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError('work_board.question_reminder_quiet_hours requires distinct local HH:MM times') from exc
    return days, hours, config.get('owner_timezone', 'Europe/Berlin')


def quiet(timestamp, hours, zone):
    if not hours:
        return False
    current = timestamp.astimezone(zone).time()
    start, end = hours
    return start <= current < end if start < end else current >= start or current < end


def unanswered_since(item, question, timestamp):
    if (item['status'] == 'done' or store.question_state(question) not in store.OPEN_QUESTIONS
            or board_outside.active(question)):
        return None
    wait = item['owner_wait'] or {}
    linked = wait if wait.get('question_id') == question['id'] else None
    schedule = store.scheduled_projection(timestamp, question, linked)
    since = board_outside.date(question.get('asked_at'))
    if question.get('outside_answers') and (handoff := board_outside.date(question.get('with_owner_at'))):
        since = max(since, handoff) if since else handoff
    activation = board_outside.date(schedule.get('activation_at'))
    return max(since, activation) if since and activation else since


def candidate(item, question, timestamp, days):
    return unanswered_since(item, question, timestamp) if days and not question.get('_digest_for') else None


def ready(item, question, timestamp, days):
    since = candidate(item, question, timestamp, days)
    if not since or since + timedelta(days=days) > timestamp:
        return None
    check = board_question_check.project(item, question, timestamp)
    return since if not check or check['state'] != 'checking' else None


def needs_worker(data, timestamp, days):
    return any(board_outside.pending(item) or (days and any(candidate(item, q, timestamp, days)
               for q in item['questions'])) for item in data['items'].values())


@contextmanager
def lock(directory, name, *, blocking=False):
    store.ensure_private(directory.lstat(), 0o700, stat.S_ISDIR)
    fd = os.open(directory / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'r+') as stream:
        store.ensure_private(os.fstat(stream.fileno()), 0o600, stat.S_ISREG)
        try:
            fcntl.flock(stream, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def local_environment():
    return {key: value for key, value in os.environ.items() if key != 'PASEO_HOST'}


def inspect_local(identifier):
    if not identifier or not store.AGENT_ID.fullmatch(identifier):
        return None
    result = paseo_json(['inspect', identifier, '--json'], seconds=2, env=local_environment())
    record = {str(key).lower(): value for key, value in result.items()}
    return record if record.get('id') == identifier else None


def local_agent_labels(identifier):
    # Inspect verifies the exact local agent. Read its bounded record for the
    # role and parent-server labels, which Inspect does not expose.
    matches = agent_directory().glob(f'*/{identifier}.json')
    path = next(matches, None)
    if path is None or next(matches, None) is not None:
        return None
    raw = raw_record(path, identifier)
    if raw is None:
        return None
    labels = raw.get('labels')
    return labels if isinstance(labels, dict) else {}


def orchestrator(owner, inspect, agent_labels, local_server):
    visited = set()
    while owner and owner not in visited and len(visited) < 12:
        visited.add(owner)
        record = inspect(owner)
        if not record:
            break
        labels = agent_labels(owner)
        if labels is None:
            break
        if not notifications.archived(record) and store.text(labels.get('role')).casefold() in ORCHESTRATORS:
            return owner
        if (parent_server := labels.get('paseo.parent-server-id')) and parent_server != local_server():
            return None
        owner = store.text(record.get('parentagentid') or record.get('parent_agent_id')
                           or labels.get('paseo.parent-agent-id') or labels.get('parent'))
    return None


def send(recipient, message, cwd):
    try:
        result = subprocess.run(['paseo', 'send', recipient, message, '--behavior', 'queue', '--no-wait'],
                                cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=5, check=False, env=local_environment())
        return 'queued' if result.returncode == 0 else 'unconfirmed'
    except (OSError, subprocess.TimeoutExpired):
        return 'unconfirmed'


def location(repo):
    root, common = store.identity(Path(repo['cwd']))
    return (root, common) if store.repository_key(common) == repo['repository_key'] else (None, None)


def find_target(data, deliverable, identifier):
    item = data['items'].get(deliverable)
    if not item or item['status'] == 'done':
        return item, None
    if identifier is None:
        return item, item
    return item, next((row for row in item['questions'] if row['id'] == identifier), None)


def check_in(directory, repo, path, deliverable, identifier, owner, seen):
    root, common = path
    due = board_outside.date(seen['next_check_in_at'])
    owner = notifications.agent_id(owner)
    has_owner = bool(owner and store.AGENT_ID.fullmatch(owner))
    record = inspect_local(owner) if has_owner else None
    status = 'no_agent' if not has_owner or notifications.archived(record) else 'unconfirmed'
    token = uuid4().hex
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        item, target = find_target(data, deliverable, identifier)
        wait = board_outside.active(target) if target else None
        timestamp = store.now()
        if wait != seen or timestamp < due or notifications.agent_id(item.get('owner')) != owner:
            return None
        if has_owner and record is None:
            wait['last_check_in'] = {'at': store.iso(timestamp), 'status': 'unconfirmed'}
            return 'unconfirmed'
        interval = timedelta(seconds=wait['interval_seconds'])
        wait['next_check_in_at'] = store.iso(due + interval * ((timestamp - due) // interval + 1))
        wait['last_check_in'] = {'at': store.iso(timestamp), 'status': status}
        wait['_attempt'] = token
    if status == 'no_agent':
        return status
    saved = store.read_board(directory, repo['repository_key'])
    item, target = find_target(saved, deliverable, identifier) if saved else (None, None)
    current = board_outside.active(target) if target else None
    if not current or current.get('_attempt') != token:
        return None
    same_owner = notifications.agent_id(item.get('owner')) == owner
    if same_owner:
        question = ' '+identifier if identifier else ''
        status = send(owner, f'Work Board {deliverable}{question}: check in with {seen["person"]}. '
                      'Record their reply on the Board or report the current status.', root)
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        _, target = find_target(data, deliverable, identifier)
        wait = board_outside.active(target) if target else None
        if wait and wait.get('_attempt') == token:
            if same_owner:
                wait['last_check_in']['status'] = status
            else:
                target['outside_wait'] = seen
    return status


def reserve_digest(directory, repo, path, rows, timestamp, days):
    root, common = path
    reserved = []
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        for deliverable, identifier, owner, expected in rows:
            item, target = find_target(data, deliverable, identifier)
            if not target or owner != item['owner']:
                continue
            since = ready(item, target, timestamp, days)
            if since == expected:
                target['_digest_for'] = store.iso(since)
                reserved.append((deliverable, identifier, owner, since))
    return reserved


def current_digest_entries(directory, repo, rows):
    saved = store.read_board(directory, repo['repository_key'])
    at = store.now()
    entries = []
    skipped = []
    for row in rows:
        deliverable, identifier, owner, since = row
        item, target = find_target(saved, deliverable, identifier) if saved else (None, None)
        if (target and item['owner'] == owner
                and unanswered_since(item, target, at) == since):
            check = board_question_check.project(item, target, at)
            if not check or check['state'] != 'checking':
                entries.append(f"{repo['project']} / {deliverable} {identifier}")
                continue
        skipped.append(row)
    return entries, skipped


def release_digest(directory, repo, path, rows):
    if not rows:
        return
    root, common = path
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        for deliverable, identifier, _, since in rows:
            item = data['items'].get(deliverable)
            question = next((q for q in item['questions'] if q['id'] == identifier), None) if item else None
            if question and question.get('_digest_for') == store.iso(since):
                del question['_digest_for']


def deliver_due(directory):
    days, hours, timezone = settings()
    timestamp = store.now()
    pending = False
    digests = defaultdict(dict)
    check_ins = 0
    locate = cache(lambda key, cwd: location({'repository_key': key, 'cwd': cwd}))
    inspect = cache(inspect_local)
    labels = cache(local_agent_labels)
    local_server = cache(lambda: paseo_json(['status', '--json'], env=local_environment()).get('serverId'))
    for data in store.discovery(directory, on_error=lambda: None):
        if not needs_worker(data, timestamp, days):
            continue
        repo = data['repository']
        try:
            root, common = locate(repo['repository_key'], repo['cwd'])
            if not root:
                continue
        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
            continue
        pending = True
        zone = None
        if days and hours:
            try:
                project = store.project_overlay(identity=(root, common)).get('work_board', {})
                zone = ZoneInfo(project.get('owner_timezone', timezone))
            except (OSError, ValueError, AttributeError, ZoneInfoNotFoundError, TypeError):
                pass
        for item in data['items'].values():
            deliverable = item['deliverable']
            for identifier, wait in board_outside.pending(item):
                if timestamp >= board_outside.date(wait['next_check_in_at']):
                    status = check_in(directory, repo, (root, common), deliverable, identifier, item['owner'], wait)
                    check_ins += status == 'queued'
            if not days or (hours and not zone) or quiet(timestamp, hours, zone):
                continue
            due = [(deliverable, q['id'], item['owner'], since) for q in item['questions']
                   if (since := ready(item, q, timestamp, days))]
            if due and (recipient := orchestrator(notifications.agent_id(item['owner']), inspect, labels, local_server)):
                group = digests[recipient].setdefault(repo['repository_key'], (repo, (root, common), zone, []))
                group[3].extend(due)
    sent = 0
    for recipient, groups in digests.items():
        record = inspect_local(recipient)
        if not record or notifications.archived(record):
            continue
        reservations = []
        for repo, path, zone, rows in groups.values():
            at = store.now()
            if not quiet(at, hours, zone):
                reservations.append((repo, path, zone, reserve_digest(directory, repo, path, rows, at, days)))
        verified = [(repo, path, zone, rows, *current_digest_entries(directory, repo, rows))
                    for repo, path, zone, rows in reservations if rows]
        at = store.now()
        entries = []
        releases = []
        for repo, path, zone, rows, current, skipped in verified:
            if quiet(at, hours, zone):
                releases.append((repo, path, rows))
            else:
                entries.extend(current)
                releases.append((repo, path, skipped))
        if entries:
            summary = ', '.join(entries[:50])
            if len(entries) > 50:
                summary += f', and {len(entries) - 50} more'
            status = send(recipient, 'Work Board questions still unanswered: '+summary+'. '
                          'Review and triage or follow up on the recorded questions on the Board.',
                          next(iter(groups.values()))[1][0])
            sent += status == 'queued'
        for repo, path, skipped in releases:
            release_digest(directory, repo, path, skipped)
    return {'check_ins_queued': check_ins, 'digests_queued': sent, 'pending': pending}


def run(directory):
    if not directory.exists():
        return {'check_ins_queued': 0, 'digests_queued': 0, 'pending': False}
    with lock(directory, 'reminder-delivery.lock') as acquired:
        if not acquired:
            return {'check_ins_queued': 0, 'digests_queued': 0, 'pending': True}
        return deliver_due(directory)


def launch():
    if os.environ.get('AGENT_KIT_BOARD_REMINDER_AUTOSTART') == '0':
        return
    subprocess.Popen([sys.executable, '-m', 'tools.board_reminders'], cwd=Path(__file__).resolve().parents[1],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def main():
    directory = store.board_directory()
    if not directory.exists():
        return
    with ExitStack() as worker:
        with lock(directory, 'reminder-handoff.lock', blocking=True):
            if not worker.enter_context(lock(directory, 'reminder-worker.lock')):
                return
        while True:
            if not run(directory)['pending']:
                # Serialize a last read with the next process's admission. A writer
                # either reaches this read or its process starts once we release the lock.
                with lock(directory, 'reminder-handoff.lock', blocking=True):
                    days, _, _ = settings()
                    timestamp = store.now()
                    if not any(needs_worker(data, timestamp, days)
                               for data in store.discovery(directory, on_error=lambda: None)):
                        worker.close()
                        return
            time.sleep(WORKER_INTERVAL)


if __name__ == '__main__':
    main()
