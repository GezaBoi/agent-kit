"""Determine review eligibility and record a guarded owner action on a goal."""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import subprocess

from . import board_store as store


DEFAULT_DAYS = 3


def delay(repository, root=None, common=None):
    if root is None:
        try:
            root, common = store.identity(Path(repository['cwd']))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return timedelta(days=DEFAULT_DAYS)
        if store.repository_key(common) != repository['repository_key']:
            return timedelta(days=DEFAULT_DAYS)
    options = store.project_overlay(identity=(root, common)).get('work_board', {})
    if not isinstance(options, dict):
        raise ValueError('agent-kit.toml work_board must be a table')
    days = options.get('goal_close_days', DEFAULT_DAYS)
    if type(days) is not int or not 1 <= days <= 3650:
        raise ValueError('work_board.goal_close_days must be an integer from 1 to 3650')
    return timedelta(days=days)


def ready_at(goal, items, steps, timestamp, interval):
    if goal['implicit'] or goal['parked'] or goal['closure']:
        return None
    done_at = store.goal_done_at(goal, items, steps)
    if not done_at and (items or steps):
        return None
    reopened = [datetime.fromisoformat(record['reopened']['at']) for record in goal['prior_closures']
                if record.get('reopened')]
    since = max([datetime.fromisoformat(done_at or goal['created_at']), *reopened])
    at = since if done_at else since + interval
    return store.iso(at) if at <= timestamp else None


def reminders(data, timestamp, interval, *, include_future=False, include_notified=False):
    if data['version'] == 1:
        data = store.migrate(deepcopy(data))
    horizon = timestamp + interval if include_future else timestamp
    for members, items in store.goal_groups(data):
        goal = store.combined_goal(members, items)
        steps = store.project_steps(goal['steps'], items)
        at = ready_at(goal, items, steps, horizon, interval)
        if not at or (not include_notified and goal.get('_ready_notice') == at):
            continue
        due = datetime.fromisoformat(at) + (interval if items or steps else timedelta())
        if include_future or due <= timestamp:
            yield goal['id'], at


def record(members, items, repository, timestamp, interval, args):
    if args.reason and len(args.reason) > 500:
        raise ValueError('goal reopening reason must be at most 500 characters')
    goal = store.combined_goal(members, items)
    saved = members[0]
    request = {'kind': args.review_action, 'revision': args.if_revision, 'state_at': args.if_state_at,
               'reason': args.reason}
    previous = saved.get('_owner_review') or {}
    if previous.get('request') == request and previous.get('at') == goal['updated_at']:
        return saved['id']
    if goal['implicit'] or goal['updated_at'] != args.if_revision:
        raise ValueError('goal changed; refresh Work Board before acting')
    at = store.iso(timestamp)
    owner = repository['project_owner']
    identity = store.local_person(owner, repository)
    if args.review_action == 'close':
        if args.reason:
            raise ValueError('only reopening a goal accepts a reason')
        ready = ready_at(goal, items, store.project_steps(goal['steps'], items), timestamp, interval)
        if ready is None or ready != args.if_state_at:
            raise ValueError('goal is no longer ready to close; refresh Work Board before acting')
        saved['closure'] = {'at': at, 'role': 'owner', 'by': owner, 'by_identity': identity,
                            'approved_by': owner, 'approved_by_identity': identity, 'approval': None}
    else:
        closure = saved['closure']
        if not closure or closure['at'] != args.if_state_at:
            raise ValueError('goal closure changed; refresh Work Board before acting')
        if not args.reason:
            raise ValueError('reopening a goal requires a reason')
        saved['prior_closures'].append({**closure, 'reopened': {'at': at, 'by': identity, 'reason': args.reason}})
        saved['closure'] = None
    saved['_owner_review'] = {'at': at, 'request': request}
    saved['updated_at'] = at
    return saved['id']
