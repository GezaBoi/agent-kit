"""Send due Board check-ins and owner-question digests to local agents."""
from collections import defaultdict
from contextlib import contextmanager
from datetime import time as clock, timedelta
import fcntl
from functools import cache
from itertools import islice
import os
from pathlib import Path
import stat
import subprocess
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import board_lint, board_outside, board_question_check, board_waits, board_store as store, notifications
from . import board_goal_review, board_stale, board_workers
from .agent_liveness import agent_directory, paseo_json, raw_record, read_agent_activity

ORCHESTRATORS = {'orchestrator', 'project orchestrator', 'main orchestrator'}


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
    if (wait := board_waits.owner_check_in(item)) and wait.get('question_id') == question['id']:
        return None
    return unanswered_since(item, question, timestamp) if days and not question.get('_digest_for') else None


def ready(item, question, timestamp, days):
    since = candidate(item, question, timestamp, days)
    if not since or since + timedelta(days=days) > timestamp:
        return None
    check = board_question_check.project(item, question, timestamp)
    return since if not check or check['state'] != 'checking' else None


def needs_worker(data, timestamp, days):
    items = data['items'].values()
    if any(any(board_waits.pending(item)) or (days and any(candidate(item, q, timestamp, days)
           for q in item['questions'])) for item in items):
        return True
    try:
        interval = board_goal_review.delay(data['repository'])
        if next(board_goal_review.reminders(data, timestamp, interval, include_future=True), None):
            return True
    except (OSError, ValueError, TypeError):
        pass
    if next(step_remote_blockers(data), None) is not None:
        return True
    repository_matches = cache(store.same_repository)
    if any(next_notice_pending(store.effective_next(item, data['repository'], repository_matches))
           for item in items):
        return True
    activities = read_agent_activity((item.get('owner') for item in items))
    return any(orphan_notice(item, activities) for item in items)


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
            yield stream


def local_environment():
    # Paseo send uses PASEO_AGENT_ID as the source agent. Reminder delivery is
    # a system action, including when a worker was started by another project.
    return {key: value for key, value in os.environ.items() if key not in ('PASEO_HOST', 'PASEO_AGENT_ID')}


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


def orchestrator(owner, inspect, agent_labels, local_server, *, exclude=None, eligible=None):
    visited = set()
    while owner and owner not in visited and len(visited) < 12:
        visited.add(owner)
        record = inspect(owner)
        if not record:
            break
        labels = agent_labels(owner)
        if labels is None:
            break
        if (owner != exclude and not notifications.archived(record)
                and store.text(labels.get('role')).casefold() in ORCHESTRATORS
                and (eligible is None or eligible(record))):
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


def in_repository(cwd, repo):
    return isinstance(cwd, str) and Path(cwd).is_absolute() and store.same_repository(Path(cwd), repo['repository_key'])


def project_orchestrator(repo, inspect, *, exclude=None):
    """Fall back only to a unique, verified orchestrator in the same checkout."""
    candidates = []
    records = list(islice(agent_directory().glob('*/*.json'), 257))
    if len(records) > 256:
        return None
    for path in records:
        if path.stem == exclude:
            continue
        record = raw_record(path, path.stem) or {}
        labels = record.get('labels')
        if not isinstance(labels, dict) or store.text(labels.get('role')).casefold() not in ORCHESTRATORS:
            continue
        if candidate := inspect(path.stem):
            cwd = candidate.get('cwd') or record.get('cwd')
            if not notifications.archived(candidate) and in_repository(cwd, repo):
                candidates.append(path.stem)
    return candidates[0] if len(candidates) == 1 else None


def orphan_notice(item, activities):
    issue = board_waits.ownership_issue(item, activities)
    if issue not in ('archived', 'unassigned'):
        return None
    owner = item.get('owner') or ''
    key = f'{owner}/{issue}/'
    # Previously saved keys ended with an activity timestamp.
    return None if (item.get('_orphan_notice') or '').startswith(key) else key


def notify_orphan(directory, repo, path, item, key, recipient, activities):
    if not recipient or recipient == notifications.agent_id(item.get('owner')):
        return False
    root, common = path
    slug = item['deliverable']
    saved = store.read_board(directory, repo['repository_key'])
    current = saved['items'].get(slug) if saved else None
    if not current or orphan_notice(current, activities) != key:
        return False
    if send(recipient, f'Work Board {slug} needs an owner. Assign an active agent to resume it.', root) != 'queued':
        return False
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        current = data['items'].get(slug)
        if current and current.get('owner') == item.get('owner'):
            current['_orphan_notice'] = key
    return True


def location(repo):
    root, common = store.identity(Path(repo['cwd']))
    return (root, common) if store.repository_key(common) == repo['repository_key'] else (None, None)


def next_notice_pending(item):
    if item['status'] != 'done' and (at := store.next_updated_at(item)):
        previous = item.get('_next_notice') or {}
        return (previous.get('revision') != store.iso(at)
                or ('action' in previous and previous['action'] != store.text(item['next'])))
    return False


def deliver_goal_reviews(directory, repo, path, recipient, timestamp, interval):
    if not recipient:
        return 0
    root, common = path
    data = store.read_board(directory, repo['repository_key'])
    if not data:
        return 0
    due = list(board_goal_review.reminders(data, timestamp, interval))[:20]
    if not due:
        return 0
    identifiers = ', '.join(goal for goal, _ in due)
    if send(recipient, 'Work Board goals ready for owner review: '+identifiers+'. '
            'Check outcome evidence and surface Review completed work. Ask the worker for any missing evidence.', root) != 'queued':
        return 0
    with store.transaction(directory, repo, root, common, preserve_repository=True) as saved:
        current = set(board_goal_review.reminders(saved, store.now(), interval))
        for goal_id, at in due:
            if (goal_id, at) in current:
                saved['goals'][goal_id]['_ready_notice'] = at
    return 1


def deliver_next_notice(directory, repo, path, item, recipient, finding):
    if not recipient:
        return 0
    root, common = path
    slug = item['deliverable']
    revision = finding['next_updated_at']
    expected_action = finding['next']

    def matches(saved):
        current = saved and saved['items'].get(slug)
        if not current:
            return False
        effective = store.effective_next(current, repo)
        at = store.next_updated_at(effective)
        return (at and store.iso(at) == revision and store.text(effective['next']) == expected_action
                and next_notice_pending(effective))

    if not matches(store.read_board(directory, repo['repository_key'])):
        return 0
    action = finding.get('suggested_action', 'Confirm the current action using the recorded release evidence.')
    if send(recipient, f'Work Board {slug} needs a Next update. {action}', root) != 'queued':
        return 0
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        if matches(data):
            data['items'][slug]['_next_notice'] = {'revision': revision, 'action': expected_action,
                                                  'finding': finding['code']}
    return 1


def reminder_row(item, kind, seen):
    if not item:
        return None
    return next((row for row_kind, row in board_waits.pending(item)
                 if row_kind == kind and row == seen), None)


def find_target(data, deliverable, identifier):
    item = data['items'].get(deliverable)
    if not item or item['status'] == 'done':
        return item, None
    return item, next((row for row in item['questions'] if row['id'] == identifier), None)


def still_blocked(item):
    return item['status'] == 'blocked' or any(not row.get('resolved_at') for row in item['blockers'])


def waiting_on_owner(item, timestamp):
    return board_waits.owner_check_in(item) is not None or any(
        store.question_state(question) == 'with_owner'
        and (board_outside.date(question.get('not_before')) or timestamp) <= timestamp
        and (question.get('agent_check') or {}).get('state') != 'checking'
        for question in item['questions'])


def update_for_check_in(directory, repo, path, deliverable, kind, seen, remote_satisfied):
    root, common = path
    timestamp = store.now()
    stamp = store.iso(timestamp)
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        item = data['items'].get(deliverable)
        row = reminder_row(item, kind, seen)
        if row is None:
            return None
        completed = kind == 'blocker' and (remote_satisfied or
                                           board_waits.blocker_satisfied(row, data['items'], timestamp))
        due = board_waits.check_in_at(row, item)
        if completed and not row.get('resolved_at'):
            row['resolved_at'] = stamp
            if item['status'] == 'blocked' and all(entry.get('resolved_at') for entry in item['blockers']):
                item.update(status='planned', updated_at=stamp, _status_at=stamp)
            if goal := data['goals'].get(store.goal_id(item)):
                goal['updated_at'] = stamp
            actor = store.local_agent('agent-kit', store.origin_host(directory))
            store.record_activity(item, 'Dependency completed · ' + board_waits.blocker_subject(row), stamp, None, actor)
        elif due is None or timestamp < due:
            return None
        if row.get('resolved_at') and still_blocked(item):
            row['notified_at'] = stamp
            return None
        row['next_check_in_at'] = store.iso(timestamp + timedelta(minutes=15))
        if row.get('resolved_at') and waiting_on_owner(item, timestamp):
            return None
        return item.get('owner'), dict(row)


def deliver_check_in(directory, repo, path, deliverable, kind, seen, merged, route):
    reserved = update_for_check_in(directory, repo, path, deliverable, kind, seen, merged)
    if reserved is None:
        return False
    owner, reservation = reserved
    recipient = route(owner, reservation.get('watcher'))
    if not recipient:
        return False
    row = reservation
    if kind == 'owner':
        subject = repo['project_owner'] if store.owner_recipient(row['for'], repo) else row['for']
    else:
        subject = board_waits.blocker_subject(row)
    if row.get('resolved_at'):
        message = f'Work Board {deliverable} is ready after {subject} completed.'
    else:
        message = f'Work Board {deliverable} is due for a check-in on {subject}. Review the wait and update the Board.'
    root, common = path
    saved = store.read_board(directory, repo['repository_key'])
    item = saved['items'].get(deliverable) if saved else None
    if not reminder_row(item, kind, row) or item.get('owner') != owner:
        return False
    if row.get('resolved_at') and (still_blocked(item) or waiting_on_owner(item, store.now())):
        return False
    if send(recipient, message, root) != 'queued':
        return False
    now = store.now()
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        current = reminder_row(data['items'].get(deliverable), kind, row)
        if current:
            if current.get('resolved_at'):
                current['notified_at'] = store.iso(now)
            else:
                interval = current.get('interval_seconds', board_waits.DEFAULT_CHECK_IN)
                current['next_check_in_at'] = store.iso(now + timedelta(seconds=interval))
    return True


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


def is_remote_blocker(row):
    return row.get('id') and not row.get('resolved_at') and (row.get('pr_number') or row.get('ci_run_id'))


def step_remote_blockers(data):
    for goal in data.get('goals', {}).values():
        if goal.get('closure') or goal.get('parked'):
            continue
        for step in goal['steps']:
            if step.get('completed_at') or step.get('deliverable'):
                continue
            for row in step.get('blockers', ()):
                if is_remote_blocker(row):
                    yield ('step', goal['id'], step['id'], row['id']), row


def poll_remote_blocker(directory, repo, path, data):
    pending = list(step_remote_blockers(data))
    pending.extend((('item', item['deliverable'], '', row['id']), row)
                   for item in data['items'].values() for kind, row in board_waits.pending(item)
                   if kind == 'blocker' and is_remote_blocker(row))
    if not pending:
        return None
    pending.sort(key=lambda entry: entry[0])
    position = data.get('_pr_dependency_cursor') or {}
    subject, identifier = position.get('deliverable', ''), position.get('id', '')
    step, separator, blocker_id = identifier.partition(':')
    cursor = ('step', subject, step, blocker_id) if separator else ('item', subject, '', identifier)
    key, blocker = next((entry for entry in pending if entry[0] > cursor), pending[0])
    _, subject, step, blocker_id = key
    root, common = path
    with store.transaction(directory, repo, root, common, preserve_repository=True) as saved:
        # Keep the existing on-disk cursor shape. Step IDs qualify the blocker ID.
        saved['_pr_dependency_cursor'] = {'deliverable': subject,
                                          'id': f'{step}:{blocker_id}' if step else blocker_id}
    prs = board_lint.PullRequests(root, repo['repository_key'])
    if (pr := blocker.get('pr_number')) and prs.get(None, pr)[1] == 'MERGED':
        return key, blocker
    if ((run_id := blocker.get('ci_run_id')) and (run := prs.workflow_run(run_id))
            and run.get('conclusion') == 'success'):
        return key, blocker
    return None


def resolve_step_blocker(directory, repo, path, key, seen):
    root, common = path
    with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
        for target, row in step_remote_blockers(data):
            if target == key and row == seen:
                row['resolved_at'] = stamp = store.iso(store.now())
                data['goals'][key[1]]['updated_at'] = stamp
                break


def eligible_in_repo(identifier, repo, inspect, activity):
    saved = activity.get(identifier) or {}
    if saved.get('archived') or store.text(saved.get('status')).casefold() not in ('idle', 'initializing', 'running'):
        return False
    record = inspect(identifier)
    if not record or notifications.archived(record):
        return False
    status = store.text(record.get('status') or record.get('laststatus')).casefold()
    if status in ('closed', 'archived', 'stopped', 'unknown'):
        return False
    cwd = record.get('cwd')
    return in_repository(cwd, repo)


def deliver_due(directory):
    days, hours, timezone = settings()
    timestamp = store.now()
    pending = False
    digests = defaultdict(dict)
    check_ins = 0
    outside_due = 0
    locate = cache(lambda key, cwd: location({'repository_key': key, 'cwd': cwd}))
    inspect = cache(inspect_local)
    labels = cache(local_agent_labels)
    local_server = cache(lambda: paseo_json(['status', '--json'], env=local_environment()).get('serverId'))
    for data in store.discovery(directory, on_error=lambda _key: None):
        outside_due += sum(timestamp >= board_outside.date(wait['next_check_in_at'])
                           for item in data['items'].values() for _, wait in board_outside.pending(item))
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
        remote_blocker = poll_remote_blocker(directory, repo, (root, common), data)
        if remote_blocker and remote_blocker[0][0] == 'step':
            resolve_step_blocker(directory, repo, (root, common), *remote_blocker)
        fallback = cache(lambda exclude=None: project_orchestrator(repo, inspect, exclude=exclude))
        try:
            review_interval = board_goal_review.delay(repo, root, common)
            work_board = store.project_overlay(identity=(root, common)).get('work_board', {})
            stale_hours = board_stale.next_deadline(work_board)
        except (OSError, ValueError, TypeError):
            review_interval = None
            stale_hours = None
        if review_interval and next(board_goal_review.reminders(data, timestamp, review_interval), None):
            check_ins += deliver_goal_reviews(directory, repo, (root, common), fallback(), timestamp, review_interval)
        worker_records = board_workers.read(data['items'].values()) if stale_hours else {}
        local_git = board_stale.LocalGit(root, repo['repository_key'], monotonic() + board_stale.GIT_REPORT_SECONDS)
        repository_matches = cache(store.same_repository)
        owners = [item.get('owner') for item in data['items'].values()]
        watchers = [row.get('watcher') for item in data['items'].values() for row in item['blockers']]
        activities = read_agent_activity([*owners, *(notifications.agent_id(watcher) for watcher in watchers)])

        def route(owner, watcher):
            assigned = notifications.agent_id(owner)
            recipient = orchestrator(assigned, inspect, labels, local_server) or fallback()
            if recipient:
                return recipient
            return next((identifier for identifier in (assigned, notifications.agent_id(watcher))
                         if eligible_in_repo(identifier, repo, inspect, activities)), None)

        for item in data['items'].values():
            deliverable = item['deliverable']
            effective = store.effective_next(item, repo, repository_matches) if stale_hours else item
            if stale_hours and next_notice_pending(effective):
                finding = board_stale.next_finding(effective, local_git, timestamp, stale_hours)
                if finding:
                    worker = board_workers.candidate(item)[0]
                    recipient = worker if worker and eligible_in_repo(worker, repo, inspect, worker_records) else fallback()
                    check_ins += deliver_next_notice(directory, repo, (root, common), item, recipient, finding)
            if notice := orphan_notice(item, activities):
                owner = notifications.agent_id(item.get('owner'))
                recipient = orchestrator(owner, inspect, labels, local_server, exclude=owner,
                                         eligible=lambda record: in_repository(record.get('cwd'), repo))
                check_ins += notify_orphan(directory, repo, (root, common), item, notice,
                                           recipient or fallback(owner), activities)
            for kind, row in board_waits.pending(item):
                due = board_waits.check_in_at(row, item)
                completed = kind == 'blocker' and board_waits.blocker_satisfied(row, data['items'], timestamp)
                merged = remote_blocker == (('item', deliverable, '', row.get('id')), row)
                if completed or merged or (due and timestamp >= due):
                    check_ins += deliver_check_in(directory, repo, (root, common), deliverable, kind, row, merged, route)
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
    return {'check_ins_queued': check_ins, 'digests_queued': sent, 'pending': pending,
            **({'outside_check_ins_due': outside_due} if outside_due else {})}


def run(directory):
    if not directory.exists():
        return {'check_ins_queued': 0, 'digests_queued': 0, 'pending': False}
    with lock(directory, 'reminder-delivery.lock') as acquired:
        if not acquired:
            return {'check_ins_queued': 0, 'digests_queued': 0, 'pending': True}
        return deliver_due(directory)
