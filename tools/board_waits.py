"""Typed deliverable waits and their check-in dates."""
from datetime import timedelta
from uuid import uuid4

from . import board_outside

DEFAULT_CHECK_IN = 24 * 60 * 60
LABELS = {'ci': 'CI', 'time': 'time', 'dependency': 'dependency', 'job': 'background job',
          'legacy': 'a blocker review'}


def deadline(since, seconds):
    return (board_outside.date(since) + timedelta(seconds=seconds)).isoformat()


def new_blocker(args, stamp):
    kind = args.wait_kind or 'legacy'
    interval = args.check_in or DEFAULT_CHECK_IN
    blocker = {'id': uuid4().hex, 'text': args.text, 'severity': args.severity, 'since': stamp,
               'kind': kind, 'interval_seconds': interval, 'next_check_in_at': deadline(stamp, interval)}
    for field in ('watcher', 'depends_on', 'pr_number', 'ci_run_id', 'job_id', 'until_at'):
        if value := getattr(args, field, None):
            blocker[field] = value
    if args.check_in is None:
        blocker['default_check_in'] = True
    return blocker


def blocker_key(blocker):
    kind = blocker.get('kind', 'legacy')
    targets = tuple((name, blocker[name]) for name in ('depends_on', 'pr_number', 'ci_run_id', 'job_id')
                    if blocker.get(name))
    return kind, targets or blocker['text']


def record_blocker(blockers, args, stamp):
    renewed = new_blocker(args, stamp)
    key = blocker_key(renewed)
    for index, previous in enumerate(blockers):
        if not previous.get('resolved_at') and blocker_key(previous) == key:
            renewed['since'] = previous['since']
            if previous.get('until_at'):
                renewed.setdefault('until_at', previous['until_at'])
            if 'id' in previous:
                renewed['id'] = previous['id']
            blockers[index] = renewed
            break
    else:
        blockers.append(renewed)
    return renewed


def blocker_check_in(blocker):
    return blocker.get('next_check_in_at') or deadline(blocker['since'], DEFAULT_CHECK_IN)


def blocker_subject(blocker):
    if deliverable := blocker.get('depends_on'):
        return deliverable
    if number := blocker.get('pr_number'):
        return f'PR #{number}'
    if run := blocker.get('ci_run_id'):
        return f'CI run #{run}'
    if blocker.get('until_at'):
        return blocker['until_at']
    return LABELS.get(blocker.get('kind'), LABELS['legacy'])


def blocker_satisfied(blocker, items, timestamp):
    if blocker.get('resolved_at'):
        return False
    if dependency := blocker.get('depends_on'):
        return items.get(dependency, {}).get('status') == 'done'
    if ready_at := board_outside.date(blocker.get('until_at')):
        return timestamp >= ready_at
    if job_id := blocker.get('job_id'):
        return any(job.get('notification_id') == job_id and job['status'] == 'passed'
                   for item in items.values() for job in item['jobs'])
    return False


def owner_check_in(item):
    wait = item.get('owner_wait')
    if not wait or item['status'] != 'waiting_on_owner':
        return None
    if (wait.get('for_identity') or {}).get('kind') == 'person':
        return None
    if reference := wait.get('question_id'):
        question = next((row for row in item['questions'] if row['id'] == reference), None)
        if not question or question['answer'] is not None or question.get('resolution') or board_outside.active(question):
            return None
    return wait


def pending(item):
    if item['status'] == 'done':
        return
    if wait := owner_check_in(item):
        yield 'owner', wait
    for blocker in item['blockers']:
        if not blocker.get('notified_at') and board_outside.date(blocker.get('since')):
            yield 'blocker', blocker


def check_in_at(row, item=None):
    if configured := board_outside.date(row.get('next_check_in_at')):
        due = configured
    elif since := board_outside.date(row.get('not_before') or row.get('since')):
        due = since + timedelta(seconds=DEFAULT_CHECK_IN)
    else:
        return None
    if item is not None and (reference := row.get('question_id')):
        linked = next((question for question in item['questions'] if question['id'] == reference), None)
        if linked and (activation := board_outside.date(linked.get('not_before'))):
            due = max(due, activation + timedelta(seconds=row.get('interval_seconds', DEFAULT_CHECK_IN)))
    return due


def block_reasons(blockers):
    return [{'kind': row.get('kind', 'legacy'), 'subject': blocker_subject(row),
             'since': row['since'], 'next_check_in_at': blocker_check_in(row)}
            for row in blockers if not row.get('resolved_at') and board_outside.date(row.get('since'))]


def ownership_issue(item, activities):
    if item['status'] == 'done':
        return None
    owner = item.get('owner')
    if not owner:
        return 'unassigned'
    claim = (item.get('claim') or {}).get('by_identity') or {}
    if claim.get('kind') == 'agent' and claim.get('id') == owner:
        return None
    if activity := activities.get(owner):
        if activity['archived']:
            return 'archived'
        if activity.get('missing'):
            return 'unknown'
    return None
