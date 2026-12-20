"""Typed deliverable waits and their check-in dates."""
from datetime import timedelta
from uuid import uuid4

from . import board_outside

DEFAULT_CHECK_IN = 24 * 60 * 60
LABELS = {'ci': 'CI', 'time': 'time', 'dependency': 'dependency', 'legacy': 'a blocker review'}


def deadline(since, seconds):
    return (board_outside.date(since) + timedelta(seconds=seconds)).isoformat()


def new_blocker(args, stamp):
    kind = args.wait_kind or 'legacy'
    interval = args.check_in or DEFAULT_CHECK_IN
    blocker = {'id': uuid4().hex, 'text': args.text, 'severity': args.severity, 'since': stamp,
               'kind': kind, 'interval_seconds': interval, 'next_check_in_at': deadline(stamp, interval)}
    for field in ('watcher', 'depends_on', 'pr_number'):
        if value := getattr(args, field):
            blocker[field] = value
    if args.check_in is None:
        blocker['default_check_in'] = True
    return blocker


def blocker_key(blocker):
    kind = blocker.get('kind', 'legacy')
    dependency = blocker.get('depends_on')
    pr = blocker.get('pr_number')
    return kind, dependency, pr, None if dependency or pr else blocker['text']


def record_blocker(blockers, args, stamp):
    renewed = new_blocker(args, stamp)
    key = blocker_key(renewed)
    for index, previous in enumerate(blockers):
        if not previous.get('resolved_at') and blocker_key(previous) == key:
            renewed['since'] = previous['since']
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
    return LABELS.get(blocker.get('kind'), LABELS['legacy'])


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


def check_dependency(items, deliverable, target):
    if target not in items:
        raise ValueError('dependency must name a deliverable on this board')
    pending = [target]
    visited = set()
    while pending:
        dependency = pending.pop()
        if dependency == deliverable:
            raise ValueError('same-board dependencies cannot form a cycle')
        if dependency not in items or dependency in visited:
            continue
        visited.add(dependency)
        row = items[dependency]
        if row['status'] != 'done':
            pending.extend(blocker['depends_on'] for blocker in row['blockers']
                           if blocker.get('depends_on') and not blocker.get('resolved_at'))


def ownership_issue(item, activities):
    if item['status'] == 'done':
        return None
    owner = item.get('owner')
    if not owner:
        return 'unassigned'
    claim = (item.get('claim') or {}).get('by_identity') or {}
    if claim.get('kind') == 'agent' and claim.get('id') == owner:
        return None
    # Runtime status and absence from the local record store are inconclusive.
    if (activity := activities.get(owner)) and activity['archived']:
        return 'archived'
    return None
