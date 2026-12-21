"""Manage the machine-local work board."""
import argparse
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from functools import cache
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

from . import board_lint, board_outside, board_question_check, board_reminder_worker, board_reminders, board_stale, board_waits, preview
from . import board_dependencies, board_export, board_goal_review, board_question_context, board_server, board_server_answer, board_workers
from . import board_store as store
from .agent_liveness import paseo_json
from . import design_enrollment, reserved_actions
from .cli import ArgumentParser

KINDS = ('acceptance', 'slice', 'finding')
STDIN_LIMIT = 64 * 1024
STDIN_TIMEOUT = 2


def nonempty(value):
    clean = value.strip()
    if not clean:
        raise argparse.ArgumentTypeError('expected nonempty text')
    return clean


def one_line(value):
    clean = nonempty(value)
    if len(clean.splitlines()) != 1:
        raise argparse.ArgumentTypeError('expected one line of text')
    return clean


def about_point(value):
    point = one_line(re.sub(r'^[\s\ufeff]+|[\s\ufeff]+$', '', value))
    if len(point) > 240:
        raise argparse.ArgumentTypeError('About points must be at most 240 characters')
    return point


def set_about(row, points):
    if len(points) > 4:
        raise ValueError('About accepts up to four points')
    if points:
        row['about'] = points
    else:
        row.pop('about', None)


def about_options(command, *, edit=False):
    target = command.add_mutually_exclusive_group(required=True) if edit else command
    target.add_argument('--about', type=about_point, action='append', default=[],
                        metavar='POINT', help='short context point, repeat up to four times')
    if edit:
        target.add_argument('--clear', action='store_true', help='remove About')


def describe(item, args, stamp, by):
    before = item.get('about')
    set_about(item, args.about)
    return ('Updated About' if before != item.get('about') else None), {}


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('expected a positive integer')
    return number


def choice_consequence(value):
    number, separator, text = value.partition('=')
    if not separator or not re.fullmatch(r'[1-9][0-9]*', number):
        raise argparse.ArgumentTypeError('expected N=TEXT for a 1-based choice number')
    return int(number), one_line(text)


def design_review_url(value):
    if any(ord(char) < 0x20 or ord(char) == 0x7f or char == '\\' or char.isspace() for char in value):
        raise argparse.ArgumentTypeError('unsafe design URL: whitespace, controls and backslashes are not allowed')
    if not value.startswith(('http://', 'https://')):
        raise argparse.ArgumentTypeError('unsafe design URL: scheme must be lowercase http or https')
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise argparse.ArgumentTypeError('unsafe design URL: expected an absolute loopback HTTP URL') from None
    if parsed.scheme == 'https':
        if not parsed.hostname or not preview.DNS_NAME.fullmatch(parsed.hostname):
            raise argparse.ArgumentTypeError('unsafe design URL: HTTPS requires a kit tailnet preview')
        return value  # Verify the exact authority and Board link inside the mutation.
    authority = re.fullmatch(r'127\.0\.0\.1:([0-9]+)', parsed.netloc)
    if parsed.scheme != 'http' or not authority:
        raise argparse.ArgumentTypeError('unsafe design URL: use HTTP on 127.0.0.1 with an explicit port')
    port_text = authority.group(1)
    if len(port_text) > 5 or str(int(port_text)) != port_text:
        raise argparse.ArgumentTypeError('unsafe design URL: use a canonical explicit port')
    port = int(port_text)
    if not 8400 <= port <= 65535:
        raise argparse.ArgumentTypeError('unsafe design URL: port must be between 8400 and 65535')
    return value


def workspace_id(value):
    clean = nonempty(value)
    if len(clean) > 256:
        raise argparse.ArgumentTypeError('workspace ID must be at most 256 characters')
    return clean


def slug(value):
    if not store.SLUG.fullmatch(value):
        raise argparse.ArgumentTypeError('expected a lowercase slug with letters, numbers, hyphens or underscores')
    return value


def question_reference(value, *, optional=False):
    reference = value.strip()
    if optional:
        # A mistyped uppercase ID can still be mistaken for a standalone reply.
        return reference if store.SLUG.fullmatch(reference.lower()) else None
    return slug(reference)


def agent_id(value):
    value = value.removeprefix('paseo:')
    return value if store.AGENT_ID.fullmatch(value) else None


def inspect(identifier):
    """Use only the attribution fields from a size- and time-bounded Paseo probe."""
    row = paseo_json(['inspect', identifier, '--json']) if identifier else {}
    return {key.lower(): value for key, value in row.items()}


def attribution(identifier):
    row = inspect(identifier)
    labels = row.get('labels')
    labels = labels if isinstance(labels, dict) else {}
    deliverable = store.text(labels.get('deliverable'))
    return (agent_id(store.text(row.get('id'))) or identifier,
            store.text(labels.get('role')) or None,
            deliverable if store.SLUG.fullmatch(deliverable) else None)


def actor_context(args):
    specified_by = getattr(args, 'payload_by', None) or getattr(args, 'by', None)
    if specified_by and args.deliverable and args.verb in ('answer', 'claim', 'resume'):
        args.actor_agent = explicit_agent(specified_by, args.project_repository)
        return specified_by, None, None, None
    caller_env = os.environ.get('PASEO_AGENT_ID', '')
    caller = agent_id(caller_env)
    if args.verb == 'ask' and caller_env and not caller:
        raise ValueError('invalid PASEO_AGENT_ID')
    explicit = getattr(args, 'owner', None)
    if explicit and not agent_id(explicit):
        raise ValueError('invalid owner agent ID')
    owner = agent_id(explicit) if explicit else caller
    caller_id, role, deliverable = attribution(caller)
    if args.verb == 'ask' and caller and specified_by and agent_id(specified_by) not in (caller, caller_id):
        raise ValueError('--by must match PASEO_AGENT_ID when asking from a Paseo agent')
    if explicit and owner != caller:
        owner_id, role, owner_deliverable = attribution(owner)
        deliverable = deliverable or owner_deliverable
    else:
        owner_id = caller_id
    by = caller_id if args.verb == 'ask' and caller else specified_by or caller_id
    args.actor_agent = (agent_id(by) if by and (by == caller_id or args.verb == 'ask')
                        else explicit_agent(by, args.project_repository) if by else None)
    if not by and args.verb in ('answer', 'claim', 'resume', 'outside-check-in'):
        by = args.project_owner
    return by, owner_id, role, deliverable


def explicit_agent(value, repository):
    role = value.casefold().replace(' ', '-')
    caller = agent_id(os.environ.get('PASEO_AGENT_ID', ''))
    identifier = agent_id(value)
    if identifier and value.casefold() != 'owner' and not store.owner_recipient(value, repository):
        if value.startswith('paseo:') or identifier == caller or store.owner_identity(identifier)['kind'] == 'agent':
            return identifier
        resolved = inspect(identifier).get('id')
        if isinstance(resolved, str) and agent_id(resolved):
            return agent_id(resolved)
    if role in board_workers.ORCHESTRATOR_ROLES:
        concrete, caller_role, _ = attribution(caller)
        if concrete and caller_role and caller_role.casefold().replace(' ', '-') == role:
            return concrete
        raise ValueError('--by requires a concrete person or agent ID for an orchestrator role')
    return None


def add(args, owner, role, root, stamp, deliverable):
    branch = store.git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD') or 'HEAD'
    if '\n' in args.title or '\r' in args.title:
        raise ValueError('title must be one line')
    item = {
        'deliverable': deliverable, 'title': args.title, 'goal': args.goal or args.title,
        'owner': owner, 'role': role, 'worktree': str(root), 'branch': branch,
        'status': 'planned', 'next': args.next or store.DEFAULT_NEXT, 'done_at': None,
        'owner_wait': None, 'blockers': [], 'checklist': [], 'pr': None, 'jobs': [],
        'questions': [], 'claim': None, 'design': None, 'created_at': stamp, 'activity': [],
        '_explicit_goal': args.goal is not None, '_next_at': stamp if args.next else None,
    }
    if owner:
        identity = store.owner_identity(owner)
        item['owner_identity'] = identity if identity['kind'] == 'role' else store.local_agent(owner, args.origin['host'])
    set_about(item, args.about)
    return item


def transition(item, status, stamp):
    item.update(status=status, owner_wait=None, done_at=stamp if status == 'done' else None,
                _status_at=stamp)
    if status != 'done':
        item.pop('superseded', None)


def require_active(item):
    if item['status'] == 'done':
        raise ValueError('deliverable is done; use board start to reopen it')


def start(item, args, stamp, by):
    transition(item, 'in_progress', stamp)
    update_next(item, args, stamp)
    item['blockers'] = []
    return 'Started work', {}


def mark_next(item, args, stamp, by):
    require_active(item)
    update_next(item, args, stamp)
    return 'Updated next action', {}


def update_next(item, args, stamp):
    reference = None
    if args.next_question:
        find(item['questions'], args.next_question, 'question')
        reference = {'kind': 'question', 'question_id': args.next_question}
    elif args.next_release:
        reference = {'kind': 'release', 'tag': args.next_release}
    implicit_default = args.next == store.DEFAULT_NEXT and not item.get('_next_at')
    if not implicit_default and args.next == item['next'] and (reference is None or reference == item.get('next_ref')):
        return
    item.update(next=args.next, _next_at=stamp)
    if reference is None:
        item.pop('next_ref', None)
    else:
        item['next_ref'] = reference


def next_release(value):
    if not re.fullmatch(r'v?' + board_stale.VERSION, value):
        raise argparse.ArgumentTypeError('expected a release version such as v1.2.3')
    return 'v' + value.removeprefix('v')


def prerequisite_step(value):
    goal, separator, step = value.partition('/')
    if not separator:
        raise argparse.ArgumentTypeError('expected GOAL_ID/STEP_ID')
    return {'kind': 'step', 'goal_id': slug(goal), 'step_id': slug(step)}


def prerequisite_options(command):
    command.add_argument('--item', dest='prerequisite_items', type=slug, action='append', default=[])
    command.add_argument('--step', dest='prerequisite_steps', type=prerequisite_step, action='append', default=[])
    command.add_argument('--date', dest='prerequisite_dates', action='append', default=[],
                         metavar='DATE', help='owner-local YYYY-MM-DD or YYYY-MM-DDTHH:MM')
    command.add_argument('--clear', action='store_true', help='remove recorded starts-after references')


def prerequisites(args, root, common):
    if args.clear:
        if args.prerequisite_items or args.prerequisite_steps or args.prerequisite_dates:
            raise ValueError('--clear cannot be combined with a starts-after reference')
        return []
    references = [{'kind': 'item', 'deliverable': item} for item in args.prerequisite_items]
    references.extend(args.prerequisite_steps)
    references.extend({'kind': 'date', 'at': store.not_before_fields(value, root, common)['not_before']}
                      for value in args.prerequisite_dates)
    if not references:
        raise ValueError('supply --item, --step, --date or --clear')
    return references


def blocker_options(command):
    main_text(command, '--reason', '--text', dest='text')
    command.add_argument('--severity', type=nonempty, default='normal')
    command.add_argument('--wait-kind', choices=('ci', 'time', 'dependency', 'job'))
    command.add_argument('--check-in', type=board_outside.interval, metavar='INTERVAL')
    command.add_argument('--watcher', type=nonempty, metavar='AGENT_ID')
    reference = command.add_mutually_exclusive_group()
    reference.add_argument('--depends-on', type=slug, metavar='DELIVERABLE')
    reference.add_argument('--pr', dest='pr_number', type=positive_int, metavar='N')
    reference.add_argument('--run-id', dest='ci_run_id', type=positive_int, metavar='N')
    reference.add_argument('--job', dest='job_id', metavar='NOTIFICATION_ID')
    reference.add_argument('--until', help='owner-local YYYY-MM-DD or YYYY-MM-DDTHH:MM')
    command.set_defaults(_blocker_parser=command)


def prepare_blocker(args, root, common, repository):
    args.until_at = store.not_before_fields(args.until, root, common)['not_before'] if args.until else None
    if args.ci_run_id and not board_lint.PullRequests(root, repository['repository_key']).workflow_run(args.ci_run_id):
        raise ValueError('could not verify the CI run on this repository’s origin')


def require_blocker_target(data, args, source, dependencies=None):
    if args.depends_on:
        if args.depends_on not in data['items']:
            raise ValueError('dependency must name a deliverable on this board')
        dependencies = dependencies or board_dependencies.Dependencies(data)
        dependencies.reject_cycles(source, [{'kind': 'item', 'deliverable': args.depends_on}])
    if args.job_id and not any(job.get('notification_id') == args.job_id
                               for item in data['items'].values() for job in item['jobs']):
        raise ValueError('job wait requires an attached heavy job on this board')


def set_starts_after(item, args, stamp, by):
    require_active(item)
    args.dependencies.set_starts_after(('item', item['deliverable']), args.prerequisites)
    return ('Updated start prerequisites' if args.prerequisites else 'Cleared start prerequisites'), {}


def require_prerequisites(dependencies, row, timestamp):
    if outstanding := list(dependencies.unmet(row, timestamp)):
        raise ValueError('starts after '+', '.join(outstanding))


def block(item, args, stamp, by):
    require_active(item)
    if args.superseded_by or args.superseded_by_question:
        done(item, args, stamp, by)
        item['superseded'] = {'target_kind': 'deliverable' if args.superseded_by else 'question',
                              'target': args.superseded_by or args.superseded_by_question,
                              'reason': args.text, 'at': stamp,
                              'by': args.actor_identity}
        return 'Superseded: ' + args.text, {}
    transition(item, 'blocked', stamp)
    blocker = board_waits.record_blocker(item['blockers'], args, stamp)
    return f"Waiting on {board_waits.blocker_subject(blocker)} · {args.text}", {}


def waiting(item, args, stamp, by):
    if args.waiting_on:
        require_active(item)
        target = unanswered_question(item, args.question) if args.question else item
        owner_wait = item['owner_wait']
        replaces_owner_wait = owner_wait is not None and owner_wait.get('question_id') == args.question
        previous = owner_wait if replaces_owner_wait else board_outside.active(target)
        reason = args.reason or (previous or {}).get('reason') or target.get('text')
        if not reason:
            raise ValueError('waiting requires --reason for a new standalone outside wait')
        if replaces_owner_wait:
            transition(item, 'in_progress', stamp)
        board_outside.start(target, args.waiting_on, args.check_in, reason, stamp, args.preview_repository)
        return 'Waiting on '+args.waiting_on+': '+reason, {'question': target} if args.question else {}
    has_design_url = args.design_url is not None
    has_design_workspace = args.design_workspace is not None
    preview_check = None
    if has_design_url != has_design_workspace:
        raise ValueError('--design-url and --design-workspace must be provided together')
    if has_design_url and args.pr:
        raise ValueError('design review cannot be combined with --pr')
    if has_design_url and not args.question:
        raise ValueError('design review requires --question for an unanswered linked question')
    require_active(item)
    if args.question:
        question = find(item['questions'], args.question, 'question')
        if question['answer'] is not None or question.get('resolution') is not None:
            raise ValueError('waiting requires an unanswered question')
        require_owner_question(question)
        if has_design_url and store.question_state(question) != 'with_owner':
            raise ValueError('design review requires an unanswered owner-routed question')
    if has_design_url and args.design_url.startswith('https://'):
        preview_check = preview.require_review_url(args.design_url, {'repository': args.preview_repository,
                                                                     'deliverable': item['deliverable'],
                                                                     'question': args.question})
        question['preview'] = {'port': urlsplit(args.design_url).port or 443, 'origin': args.origin}
    previous = item['owner_wait']
    same_target = (previous and item['status'] == 'waiting_on_owner'
                   and previous.get('question_id') == args.question
                   and previous.get('pr_number') == args.pr
                   and store.owner_wait_matches(previous, args.repository, args.wait_identity['name']))
    transition(item, 'waiting_on_owner', stamp)
    interval = args.check_in or board_waits.DEFAULT_CHECK_IN
    schedule = args.schedule
    if same_target and not schedule:
        schedule = {key: previous[key] for key in ('not_before', 'not_before_input') if key in previous}
    active_from = max(stamp, schedule.get('not_before', stamp))
    recipient = previous.get('for_identity', args.wait_identity) if same_target else args.wait_identity
    item['owner_wait'] = {'for': args.recipient or args.project_owner, 'for_identity': recipient,
                          'reason': args.reason,
                          'since': previous['since'] if same_target else stamp, 'interval_seconds': interval,
                          'next_check_in_at': board_waits.deadline(active_from, interval), **schedule}
    if same_target and 'recipient_identity' in previous:
        item['owner_wait']['recipient_identity'] = previous['recipient_identity']
    if args.check_in is None:
        item['owner_wait']['default_check_in'] = True
    if args.question:
        item['owner_wait']['question_id'] = args.question
    if args.pr:
        item['owner_wait']['pr_number'] = args.pr
    if has_design_url:
        item['owner_wait']['design_url'] = args.design_url
        item['owner_wait']['design_workspace'] = args.design_workspace
        if preview_check:
            item['owner_wait']['design_preview_check'] = preview_check
    return 'Waiting on '+args.wait_identity['name']+': '+args.reason, {}


def done(item, args, stamp, by):
    require_active(item)
    transition(item, 'done', stamp)
    item.update(next=None, blockers=[])
    return 'Marked done', {}


def defer(item, args, stamp, by):
    require_active(item)
    if datetime.fromisoformat(args.schedule['not_before']) <= datetime.fromisoformat(stamp):
        raise ValueError('--not-before must be in the future')
    if args.question:
        question = find(item['questions'], args.question, 'question')
        if store.question_state(question) not in store.OPEN_QUESTIONS:
            raise ValueError('only unanswered questions can be deferred')
        require_owner_question(question)
        require_question_available(item, question, stamp)
        if check := board_question_check.retained(item, question):
            check['_generation'] = uuid4().hex
        question.update(args.schedule)
        return 'Deferred '+question['id'], {'question': question}
    if item['owner_wait'] is None:
        transition(item, 'waiting_on_owner', stamp)
    interval = args.current_wait.get('interval_seconds', board_waits.DEFAULT_CHECK_IN)
    item['owner_wait'] = {**args.current_wait, **args.schedule,
                          'next_check_in_at': board_waits.deadline(args.schedule['not_before'], interval)}
    return 'Deferred owner wait', {}


def log(item, args, stamp, by):
    note = args.text or args.note
    if not note:
        raise ValueError('provide an activity note')
    return note, {}


def find(rows, identifier, kind):
    for row in rows:
        if row['id'] == identifier:
            return row
    raise ValueError(f'unknown {kind} ID: {identifier}')


def next_id(rows, prefix):
    used = {row['id'] for row in rows}
    number = 1
    while f'{prefix}{number}' in used:
        number += 1
    return f'{prefix}{number}'


def unique_id(rows, identifier, kind):
    if any(row['id'] == identifier for row in rows):
        raise ValueError(f'{kind} already exists: {identifier}')
    return identifier


def check_add(item, args, stamp, by):
    require_active(item)
    named = re.match(r'^([a-z]+\d+)\b', args.text, flags=re.IGNORECASE)
    identifier = args.id or (named[1].lower() if named else next_id(item['checklist'], 'c-'))
    unique_id(item['checklist'], identifier, 'check')
    check = {'id': identifier, 'kind': args.kind, 'text': args.text, 'status': 'open', 'assignee': args.assignee}
    if args.assignee:
        role = args.assignee.casefold().replace(' ', '-')
        if role in board_workers.ORCHESTRATOR_ROLES:
            identity = {'kind': 'role', 'role': role}
        else:
            agent = explicit_agent(args.assignee, args.project_repository)
            identity = (store.local_agent(agent, args.origin['host']) if agent
                        else store.local_person(args.assignee, args.project_repository))
        check['assignee_identity'] = identity
    item['checklist'].append(check)
    return 'Added check '+identifier, {}


def check_done(item, args, stamp, by):
    check = find(item['checklist'], args.check_id, 'check')
    check['status'] = 'done'
    if by:
        check['completed_by'] = by
    check['completed_by_identity'] = args.actor_identity
    return 'Completed check '+check['id'], {}


def check_flag(item, args, stamp, by):
    require_active(item)
    check = next((row for row in item['checklist'] if row['id'] == args.check_id), None)
    if check is None:
        check = {'id': args.check_id, 'kind': 'finding', 'text': args.note, 'assignee': None}
        item['checklist'].append(check)
    check.update(status='flagged', note=args.note, since=stamp, flagged_by=by)
    check['flagged_by_identity'] = args.actor_identity
    transition(item, 'in_review', stamp)
    return 'Flagged '+check['id']+': '+args.note, {}


def answered_question(item, identifier):
    question = find(item['questions'], identifier, 'question')
    if question['answer'] is None:
        raise ValueError(f'question is still open: {identifier}')
    if question.get('resolution') is not None:
        raise ValueError(f'question is already closed: {identifier}')
    return question


def warn_duplicate_question(item, question):
    words = re.findall(r'\w+', question['text'].casefold())
    headline = question.get('headline', '').casefold()
    for existing in item['questions']:
        if store.question_state(existing) not in store.OPEN_QUESTIONS:
            continue
        if (words and words == re.findall(r'\w+', existing['text'].casefold())
                or headline and headline == existing.get('headline', '').casefold()):
            print(f"agent-kit board: possible duplicate of {existing['id']} on {item['deliverable']}",
                  file=sys.stderr)
            break


def new_question(identifier, text, by, stamp, owner, **fields):
    question = {'id': identifier, 'text': text, 'asked_by': by, 'asked_at': stamp, 'answer': None, **fields}
    host = store.origin_host(store.board_directory())
    question['asker_identity'] = store.local_agent(by, host)
    store.question_identity(question, owner, str(uuid4()), host)
    question['asked_by_identity'] = question['asker_identity'].copy()
    return question


def ask(item, args, stamp, by, *, with_owner=False):
    if not by or not agent_id(by):
        raise ValueError('asking requires PASEO_AGENT_ID or --by with an agent ID')
    identifier = unique_id(item['questions'], args.id or next_id(item['questions'], 'q-'), 'question')
    question = new_question(identifier, args.text, agent_id(by), stamp, args.project_owner,
                            choices=list(dict.fromkeys(args.choice)),
                            free_text_allowed=args.free_text or not args.choice, **args.schedule)
    parent = answered_question(item, args.follow_up) if args.follow_up else None
    if routing := getattr(args, 'question_routing', None):
        question.update(routing)
    elif parent:
        question.update({key: parent[key] for key in ('intent', 'requester_identity', 'decision_recipient_identity',
                                                     'decision_authority') if key in parent})
    waiting_on = getattr(args, 'waiting_on', None)
    if question.get('intent') == 'input' and (with_owner or waiting_on):
        raise ValueError('Input uses the server card and cannot have a Decision recipient or outside wait')
    if question.get('decision_recipient_identity') and waiting_on:
        raise ValueError('a routed Decision cannot have an outside wait')
    if with_owner:
        require_active(item)
        question.update(seen_at=stamp, with_owner_at=stamp)
    if headline := getattr(args, 'headline', None):
        question['headline'] = headline
    if blocks := getattr(args, 'blocks', None):
        question['blocks'] = blocks
    details = {}
    if recommendation := getattr(args, 'recommend_choice', None):
        details[recommendation] = {'recommended': True}
    for number, consequence in getattr(args, 'choice_consequence', ()):
        entry = details.setdefault(number, {})
        if 'consequence' in entry:
            raise ValueError(f'choice {number} already has a consequence')
        entry['consequence'] = consequence
    for number in getattr(args, 'choice_requires_note', ()):
        details.setdefault(number, {})['requires_note'] = True
    if details:
        if len(question['choices']) != len(args.choice):
            raise ValueError('choice labels must be unique when adding choice details')
        if max(details) > len(question['choices']):
            valid = ', '.join(str(number) for number in range(1, len(question['choices']) + 1))
            raise ValueError(f'choice detail refers to a nonexistent choice; valid numbers: {valid or "none"}')
        question['choice_details'] = [details.get(index, {}) for index in range(1, len(args.choice)+1)]
    if getattr(args, 'context_stdin', False):
        board_question_context.publish(question, args.context_input, stamp, question['asker_identity'])
    extras = {'question': question}
    preview_port = getattr(args, 'preview_port', None)
    helper_port = getattr(args, 'preview_helper_port', None)
    if helper_port is not None and preview_port is None:
        raise ValueError('--preview-helper-port requires --preview-port')
    if parent:
        question['follow_up_to'] = parent['id']
        parent['resolution'] = {'note': 'follow-up '+identifier, 'at': stamp}
    if supersedes := getattr(args, 'supersedes', None):
        require_active(item)
        previous = find(item['questions'], supersedes, 'question')
        if previous.get('resolution') is not None:
            raise ValueError(f'question is already closed: {previous["id"]}')
        if item.get('owner') and board_question_check.current(item, previous):
            require_question_check_agent(item, by)
        question['supersedes'] = previous['id']
        previous['resolution'] = {'note': 'Superseded by '+identifier, 'at': stamp, 'superseded_by': identifier}
        if (item['owner_wait'] or {}).get('question_id') == previous['id']:
            transition(item, 'in_progress', stamp)
    if waiting_on:
        require_active(item)
        board_outside.start(question, waiting_on, args.check_in, question['text'], stamp, args.preview_repository)
    if preview_port is not None:
        require_active(item)
        share = preview.share_locked(args.preview_path, args.preview_entries, preview_port,
                                     {'repository': args.preview_repository,
                                      'deliverable': item['deliverable'], 'question': identifier},
                                     helper_hint=helper_port, pending_question=True)
        question['preview'] = {'port': preview_port, 'reason': share['reason'], 'origin': args.origin}
        for warning in share['warnings']:
            print(f'agent-kit preview: {warning}', file=sys.stderr)
        extras['preview'] = share
    warn_duplicate_question(item, question)
    item['questions'].append(question)
    verb = 'Routed to owner ' if with_owner else 'Asked '
    return verb+identifier+': '+args.text, extras


def ask_from_cli(item, args, stamp, by):
    return ask(item, args, stamp, by, with_owner=args.with_owner)


def question_context(item, args, stamp, by):
    question = find(item['questions'], args.question_id, 'question')
    if not by or agent_id(store.text(question.get('asked_by'))) != by:
        raise ValueError('only the asking agent can publish this question context')
    board_question_context.publish(question, args.context_input, stamp, args.actor_identity)
    return 'Published context on '+question['id'], {'question': question}


def triage_question(item, args, stamp, by):
    question = find(item['questions'], args.question_id, 'question')
    state = store.question_state(question)
    if state in ('answered', 'resolved'):
        raise ValueError(f'question is already {state}: {question["id"]}')
    route = args.verb == 'with-owner'
    if route:
        require_owner_question(question)
    if state == 'with_owner' or (state == 'seen' and not route):
        return None, {'question': question}
    if not question.get('seen_at'):
        question['seen_at'] = stamp
    if route:
        question['with_owner_at'] = stamp
    note = 'Routed to owner ' if route else 'Acknowledged '
    return note+question['id'], {'question': question}


def choice_requires_note(item, question, index):
    details = question.get('choice_details') or []
    wait = item['owner_wait'] or {}
    design_review = question.get('preview') or (
        wait.get('question_id') == question['id'] and wait.get('design_url') and wait.get('design_workspace'))
    return ((index < len(details) and details[index].get('requires_note'))
            or (question['choices'][index].casefold() == 'revise' and design_review))


def question_answer(item, question, args, stamp, by):
    if question['answer'] is not None:
        raise ValueError('question is already answered')
    if question.get('resolution') is not None:
        raise ValueError('question is already closed')
    require_owner_question(question)
    if question.get('decision_recipient_identity') and 'source_person' not in (getattr(args, 'remote_answer', None) or {}):
        raise ValueError('submit the routed Decision on the linked Work Board server card')
    require_question_available(item, question, stamp)
    choices = question['choices']
    # Older plugin clients omitted the Other marker for a permitted custom answer.
    other = args.other or (getattr(args, 'payload_stdin', False) and question['free_text_allowed']
                           and bool(choices) and args.text not in choices)
    if 'approval_subject' in question:
        reserved_actions.guard_answer(item, question, args, by, other)
    if item['deliverable'] == design_enrollment.ITEM_ID and question['id'] == design_enrollment.QUESTION_ID:
        if other:
            raise ValueError('design enrollment requires an exact Yes or No choice')
        if (not getattr(args, 'payload_stdin', False) or not design_enrollment.routed_question(question)
                or by != args.project_owner
                or not design_enrollment.has_primary_recipient(args.delivery_plan, question.get('asked_by'))):
            raise ValueError('Confirm design enrollment through Work Board as the project owner')
    if not other and (choices or not question['free_text_allowed']) and args.text not in choices:
        raise ValueError('answer must be one of the recorded choices: '+', '.join(map(repr, choices)))
    if other and any(args.text.casefold() == label.casefold() and choice_requires_note(item, question, index)
                     for index, label in enumerate(choices)):
        raise ValueError('use the recorded choice when the answer matches an offered option that requires an explanation')
    chosen = not other and args.text in choices
    requires_note = chosen and choice_requires_note(item, question, choices.index(args.text))
    note = re.sub(r'^[\s\ufeff]+|[\s\ufeff]+$', '', getattr(args, 'note', None) or '')
    if requires_note and not note:
        raise ValueError('this choice requires an explanation; provide --note')
    if note and not chosen:
        raise ValueError('an answer note requires a recorded choice')
    if note and (len(note) > 4000 or '\0' in note):
        raise ValueError('answer note must contain at most 4000 characters')
    recorded = {'text': args.text, 'by': by, 'at': stamp, 'by_identity': args.actor_identity}
    if other:
        recorded['other'] = True
    if note:
        recorded['note'] = note
    if remote := getattr(args, 'remote_answer', None):
        recorded.update(board_server_answer.provenance(remote, question, args.origin['host']))
        recorded['by_identity'] = recorded['answered_by']
        if 'source_person' in remote:
            recorded['intent'] = 'decision'
    return recorded


def answer(item, args, stamp, by):
    identifiers = [args.question_id, *args.also]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError('each question can appear only once in a bundled answer')
    questions = [find(item['questions'], identifier, 'question') for identifier in identifiers]
    if feedback := getattr(args, 'remote_feedback', None):
        question = questions[0]
        if question.get('resolution') is not None:
            raise ValueError('question is already closed')
        metadata = board_server_answer.provenance(args.remote_answer, question, args.origin['host'])
        if args.text and question.get('answer') is None:
            question['answer'] = question_answer(item, question, args, stamp, by)
        question.setdefault('feedback_notes', []).append({
            'text': feedback['comment'], 'recorded_at': stamp, **metadata, 'pins': feedback['pins'],
        })
        return 'Recorded mock-up feedback', {'question': question}
    answers = [question_answer(item, question, args, stamp, by) for question in questions]
    for question, recorded in zip(questions, answers):
        question['answer'] = recorded
    extras = {'question': questions[0]}
    if args.also:
        extras['questions'] = questions
    return 'Answered '+', '.join(identifiers), extras


def unanswered_question(item, identifier):
    question = find(item['questions'], identifier, 'question')
    state = store.question_state(question)
    if state not in store.OPEN_QUESTIONS:
        raise ValueError('question is already '+('closed' if state == 'resolved' else 'answered'))
    return question


def discuss(item, args, stamp, by):
    require_active(item)
    wait_since = args.if_owner_wait_since
    if wait_since is not None:
        if args.current_wait.get('pr_number'):
            raise ValueError('PR approvals cannot be started as a discussion')
        note, extras = 'Started discussion on owner wait', {}
    else:
        question = unanswered_question(item, args.question_id)
        require_owner_question(question)
        require_question_available(item, question, stamp)
        wait = item['owner_wait']
        if (store.question_state(question) != 'with_owner'
                and (item['claim'] or not wait or wait.get('question_id') != question['id']
                     or not (store.owner_wait_matches(wait, args.project_repository, args.project_owner)
                             or store.owner_wait_matches(wait, args.project_repository, args.viewer)))):
            raise ValueError('this question is not waiting for the owner')
        linked = wait if wait and wait.get('question_id') == question['id'] else None
        if store.scheduled_projection(datetime.fromisoformat(stamp), question, linked)['scheduled']:
            raise ValueError('this question is scheduled for later')
        note, extras = 'Requested discussion on '+question['id'], {'question': question}
    if len(getattr(args, 'delivery_plan', ())) != 1:
        raise ValueError('discussion requires one verified delivery recipient')
    if any(receipt['kind'] == 'discuss' and receipt['question_id'] == args.question_id
           and receipt.get('wait_since') == wait_since
           and any(recipient['status'] != 'not_sent' for recipient in receipt['recipients'])
           for receipt in item.get('delivery_receipts', ())):
        raise ValueError('discussion context has already been submitted for this request')
    return note, extras


def require_owner_question(question):
    if question.get('intent') == 'input':
        raise ValueError('submit Input on the linked Work Board server card')
    if board_outside.active(question):
        raise ValueError('question is waiting on an outside person; record the outside answer first')


def person_request(item, args, stamp, by):
    require_active(item)
    if not by or not agent_id(by):
        raise ValueError('requesting an outside person requires an agent ID')
    if not board_outside.valid_person_name(args.person):
        raise ValueError('outside person requires a display name without contact details')
    if store.owner_recipient(args.person, args.repository) or args.person.casefold() in args.known_people:
        raise ValueError('person already has a name on this board')
    existing = next((row for row in item['questions']
                     if (row.get('outside_person_request') or '').casefold() == args.person.casefold()
                     and store.question_state(row) in store.OPEN_QUESTIONS), None)
    if existing is not None:
        return None, {'question': existing}
    headline = 'Create outside person?'
    question = new_question(next_id(item['questions'], 'q-'), f'Add {args.person} as an outside person on this board?',
                            by, stamp, args.project_owner, headline=headline, choices=['Create', 'Decline'],
                            free_text_allowed=False, outside_person_request=args.person)
    item['questions'].append(question)
    return 'Requested owner confirmation for an outside person', {'question': question}


def person_confirm(item, args, stamp, by):
    question = find(item['questions'], args.question_id, 'question')
    person = question.get('outside_person_request')
    answer = question.get('answer')
    if (not person or not board_outside.valid_person_name(person) or store.owner_recipient(person, args.repository)
            or not question.get('with_owner_at')
            or not answer or answer.get('text') != 'Create' or answer.get('other')
            or not store.owner_recipient(answer['by'], args.repository)
            or (answer.get('by_identity') or {}).get('kind') in {'agent', 'role'}):
        raise ValueError('this request requires a recorded Create answer from the project owner')
    people = args.repository.setdefault('outside_people', [])
    if any(row['name'].casefold() == person.casefold() for row in people):
        return None, {'question': question}
    if question.get('resolution'):
        raise ValueError('the outside-person request was already closed')
    people.append({'name': person, 'id': store.outside_person_id(person, args.preview_repository)})
    question['resolution'] = {'note': 'Outside person registered with the owner’s approval', 'at': stamp}
    return 'Created outside person', {'question': question}


def outside_check_in(item, args, stamp, by):
    require_active(item)
    target = unanswered_question(item, args.question) if args.question else item
    wait = board_outside.active(target)
    if not wait or wait['next_check_in_at'] != args.if_check_in_at:
        raise ValueError('outside check-in changed; refresh the board before acting')
    if board_outside.date(wait['next_check_in_at']) > board_outside.date(stamp):
        raise ValueError('outside check-in is not due')
    interval = board_waits.DEFAULT_CHECK_IN if args.later else wait['interval_seconds']
    wait['next_check_in_at'] = board_waits.deadline(stamp, interval)
    if args.later:
        return 'Postponed outside check-in by one day', {}
    wait['last_check_in'] = {'at': stamp, 'status': 'followed_up', 'by': args.actor_identity}
    return 'Recorded outside check-in', {}


def outside_answer(item, args, stamp, by):
    require_active(item)
    target = unanswered_question(item, args.question_id) if args.question_id else item
    wait = board_outside.active(target)
    if not wait:
        raise ValueError('no active outside wait')
    person = board_outside.person_label(wait)
    additional_question = args.handoff and not args.question_id and item['owner_wait']
    if additional_question:
        asker = agent_id(by or item['owner'] or '')
        if not asker or not store.AGENT_ID.fullmatch(asker):
            raise ValueError('handing off an additional owner question requires an agent ID')
    actor = by or args.project_owner
    identity = args.actor_identity
    board_outside.answer(target, wait, args.text, actor, stamp, identity, args.preview_repository)
    if args.question_id:
        if args.handoff:
            target.setdefault('seen_at', stamp)
            target['with_owner_at'] = stamp
            target['recipient_identity'] = {'kind': 'owner', 'name': args.project_owner}
        else:
            target['resolution'] = {'note': 'Outside answer received from '+person, 'at': stamp}
    elif additional_question:
        target = new_question(next_id(item['questions'], 'q-'), wait['reason'], asker, stamp, args.project_owner,
                              choices=[], free_text_allowed=True, seen_at=stamp, with_owner_at=stamp,
                              outside_answers=[item['outside_answers'][-1]])
        item['questions'].append(target)
    elif args.handoff:
        transition(item, 'waiting_on_owner', stamp)
        item['owner_wait'] = {'for': args.project_owner, 'reason': wait['reason'], 'since': stamp,
                              'for_identity': {'kind': 'owner', 'name': args.project_owner}}
    return 'Recorded outside answer from '+person, {'question': target} if args.question_id or additional_question else {}


def question_note(item, args, stamp, by):
    question = unanswered_question(item, args.question_id)
    actor = by or args.project_owner
    identity = args.actor_identity
    question.setdefault('notes', []).append({'text': args.note, 'by': actor, 'at': stamp,
                                             'by_identity': identity})
    return 'Added note to '+question['id'], {'question': question}


def withdraw_question(item, args, stamp, by):
    question = unanswered_question(item, args.question_id)
    actor = by or args.project_owner
    if actor not in (question.get('asked_by'), agent_id(store.text(item.get('owner'))), args.project_owner):
        raise ValueError('only the asker, deliverable owner agent, or project owner can withdraw a question')
    identity = args.actor_identity
    question['withdrawal'] = {'reason': args.reason, 'by': actor, 'at': stamp, 'by_identity': identity}
    question['resolution'] = {'note': 'Withdrawn: '+args.reason, 'at': stamp}
    if (item['owner_wait'] or {}).get('question_id') == question['id']:
        transition(item, 'in_progress', stamp)
    return 'Withdrew '+question['id'], {'question': question}


def resolve(item, args, stamp, by):
    question = find(item['questions'], args.question_id, 'question')
    check = guarded_question_check(item, question, args)
    if not check:
        question = answered_question(item, args.question_id)
    else:
        require_question_check_agent(item, by)
    question['resolution'] = {'note': args.note, 'at': stamp}
    return 'Resolved '+question['id']+': '+args.note, {'question': question}


def require_question_check_agent(item, by):
    owner = agent_id(store.text(item.get('owner')))
    if not by or not owner or (by != owner and by != attribution(owner)[0]):
        raise ValueError('only the deliverable owner agent can finish a question check')


def require_question_available(item, question, stamp):
    check = board_question_check.project(item, question, datetime.fromisoformat(stamp))
    if check and check['state'] == 'checking':
        raise ValueError('this question is being checked with the deliverable owner agent')


def guarded_question_check(item, question, args):
    check = board_question_check.current(item, question)
    generation = getattr(args, 'if_check', None)
    if generation is not None and (not check or check['_generation'] != generation):
        raise ValueError('question check changed; refresh the board before acting')
    return check


def confirm_question(item, args, stamp, by):
    question = find(item['questions'], args.question_id, 'question')
    check = guarded_question_check(item, question, args)
    if check is None:
        raise ValueError('question has no active agent check')
    require_question_check_agent(item, by)
    if check['state'] == 'confirmed':
        return None, {'question': question}
    check.update(state='confirmed', note='Still needed')
    return 'Confirmed '+question['id']+': Still needed', {'question': question}


def claim(item, args, stamp, by):
    require_active(item)
    if item['claim'] is not None:
        raise ValueError('deliverable is already claimed')
    item['claim'] = {'by': by, 'note': args.note or '', 'since': stamp, 'by_identity': args.actor_identity}
    return 'Claimed by '+item['claim']['by'], {}


def resume(item, args, stamp, by):
    previous = item['claim']
    if previous is None:
        raise ValueError('deliverable has no claim to resume')
    item['claim'] = None
    activity = 'Resumed work' if not args.note else 'Resumed work: '+args.note
    extras = {'previous_claim': previous}
    if args.note:
        extras['resume_note'] = args.note
    return activity, extras


def payload_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def read_payload():
    deadline = time.monotonic() + STDIN_TIMEOUT
    data = bytearray()
    with selectors.SelectSelector() as selector:
        selector.register(sys.stdin, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise ValueError
            chunk = os.read(sys.stdin.fileno(), min(8192, STDIN_LIMIT + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > STDIN_LIMIT:
                raise ValueError
    return json.loads(data.decode('utf-8'), object_pairs_hook=payload_object)


def payload_text(value):
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        raise ValueError
    value.encode('utf-8')  # Reject unpaired surrogates before persisting text.
    return value


def delivery_plan(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2:
        raise ValueError
    seen = set()
    for row, kind in zip(rows, ('primary', 'notice')):
        if not isinstance(row, dict) or set(row) != {'kind', 'agentId', 'workspaceId', 'title', 'message'}:
            raise ValueError
        for value in row.values():
            payload_text(value)
        if row['kind'] != kind or not store.AGENT_ID.fullmatch(row['agentId']) or row['agentId'] in seen:
            raise ValueError
        seen.add(row['agentId'])
    return [{**row, 'status': 'pending'} for row in rows]


def load_plugin_payload(args):
    try:
        payload = read_payload()
        if not isinstance(payload, dict):
            raise ValueError
        if args.verb == 'goal' and args.goal == 'review-action':
            if set(payload) != {'reason'}:
                raise ValueError
            args.reason = one_line(payload_text(payload['reason']))
            return
        if args.verb == 'delivery':
            if (args.agent_id is not None or args.outcome is not None or set(payload) != {'agent_id', 'outcome'}
                    or not store.AGENT_ID.fullmatch(payload_text(payload['agent_id']))
                    or payload['outcome'] not in ('accepted', 'unconfirmed', 'not_sent')):
                raise ValueError
            args.agent_id, args.outcome = payload['agent_id'], payload['outcome']
            return
        field = 'text' if args.verb == 'answer' else 'note'
        fields = {'delivery_plan', 'by'}
        if args.verb != 'discuss':
            fields.add(field)
        if args.verb == 'answer':
            fields.update(('other', 'note', 'remote', 'feedback'))
            if 'remote' in payload:
                args.remote_answer = board_server_answer.validate(payload['remote'])
            if 'feedback' in payload:
                if not getattr(args, 'remote_answer', None) or 'source_person' in args.remote_answer:
                    raise ValueError
                args.remote_feedback = board_server_answer.feedback(payload['feedback'])
            if (args.other_text is not None or args.note is not None
                    or ('other' in payload and payload['other'] is not True)):
                raise ValueError
            args.other = payload.get('other', False)
            if 'note' in payload:
                args.note = payload_text(payload['note']).strip()
        if (getattr(args, field, None) is not None or not payload.keys() <= fields or 'by' not in payload
                or 'delivery_plan' not in payload
                or (field == 'text' and field not in payload and not getattr(args, 'remote_feedback', None))):
            raise ValueError
        actor = payload_text(payload['by'])
        if len(actor) > 256:
            raise ValueError
        args.payload_by = actor
        args.delivery_plan = delivery_plan(payload['delivery_plan'])
        if field in payload:
            value = payload_text(payload[field]).strip()
            if len(value) > 4000:
                raise ValueError
            setattr(args, field, value)
    except (argparse.ArgumentTypeError, OSError, ValueError, RecursionError) as exc:
        raise ValueError('invalid, oversized or incomplete stdin payload') from exc


def record_delivery(item, args):
    receipts = item.get('delivery_receipts', [])
    receipt = find(receipts, args.receipt_id, 'delivery receipt')
    original = board_server_answer.original_receipt_id(receipt, receipts)
    remote_answer = receipt['kind'] == 'answer' and any(
        question['id'] == receipt.get('question_id') and (
            (question.get('answer') or {}).get('source', {}).get('channel') == 'work-board-server'
            or any(note.get('source', {}).get('message_ref') == original
                   for note in question.get('feedback_notes', ())))
        for question in item['questions']
    )
    if args.outcome == 'not_sent' and receipt['kind'] != 'discuss' and not remote_answer:
        raise ValueError('not_sent is only supported for discussion delivery')
    recipient = next((row for row in receipt['recipients'] if row['agentId'] == args.agent_id), None)
    if recipient is None:
        raise ValueError('unknown delivery recipient')
    if recipient['status'] not in ('pending', args.outcome):
        raise ValueError('delivery already has a different outcome')
    recipient['status'] = args.outcome
    if receipt['kind'] == 'discuss' and receipt['question_id'] and args.outcome == 'accepted':
        question = find(item['questions'], receipt['question_id'], 'question')
        question.setdefault('discussion_started_at', store.iso(store.now()))


def snapshot(value, keys, label):
    try:
        data = json.loads(value)
    except ValueError:
        raise ValueError(f'invalid {label} JSON snapshot') from None
    if not isinstance(data, dict) or set(data) != set(keys):
        raise ValueError(f'{label} snapshot needs these fields: '+', '.join(keys))
    for key in keys:
        if key == 'number':
            if type(data[key]) is not int or data[key] < 1:
                raise ValueError('PR number must be a positive integer')
        elif data[key] is not None or key not in ('ci', 'review'):
            if not store.text(data[key]):
                raise ValueError(f'{label} {key} must be nonempty text')
    return data


def link(item, args, stamp, by):
    if not (args.design or args.pr or args.job):
        raise ValueError('provide --design, --pr or --job to link')
    if args.design:
        if item['design'] and item['design']['slug'] == args.design:
            item['design']['source'] = 'linked'
        else:
            item['design'] = {'slug': args.design, 'artboards': [], 'source': 'linked'}
    if args.pr:
        item['pr'] = snapshot(args.pr, ('number', 'url', 'ci', 'review'), 'PR')
    for value in args.job:
        job = snapshot(value, ('label', 'kind', 'status'), 'job')
        item['jobs'] = [existing for existing in item['jobs']
                        if existing.get('notification_id')
                        or (existing['label'], existing['kind']) != (job['label'], job['kind'])]
        item['jobs'].append(job)
    return 'Updated links', {}


class BoardArgumentParser(ArgumentParser):
    intermix = False

    def parse_known_args(self, args=None, namespace=None):
        if not self.intermix:
            return super().parse_known_args(args, namespace)
        # argparse supports intermixing on leaf parsers only. Its intermixed
        # parser calls parse_known_args internally on older Python versions.
        self.intermix = False
        try:
            return self.parse_known_intermixed_args(args, namespace)
        finally:
            self.intermix = True

    def _check_value(self, action, value):
        try:
            super()._check_value(action, value)
        except argparse.ArgumentError as exc:
            if not isinstance(action, argparse._SubParsersAction):
                raise
            raise argparse.ArgumentError(action, f"{exc.message} Valid commands: {', '.join(action.choices)}") from None


def main_text(cmd, option, *aliases, dest=None, convert=nonempty, required=True, fallback=None,
              help_text=None):
    field = dest or option[2:]
    metavar = option[2:].upper()
    cmd.intermix = True
    cmd.add_argument('_positional_text', nargs='?', metavar=metavar, type=convert)
    cmd.add_argument(option, *aliases, dest=field, type=convert, metavar=metavar,
                     help=help_text or f'alternative to positional {metavar}')
    cmd.set_defaults(_main_text=(cmd, field, option, required, fallback, convert))


def parser():
    cli = BoardArgumentParser(prog='agent-kit board', description=__doc__, allow_abbrev=False)
    verbs = cli.add_subparsers(dest='verb', required=True)

    def command(name, parent=verbs, *, viewer=False, brief=False):
        cmd = parent.add_parser(name, allow_abbrev=False)
        cmd.add_argument('--json', action='store_true', help='emit the result as JSON')
        if viewer:
            cmd.add_argument('--viewer', type=nonempty, help='override the owner name used for waiting_on_you')
        if brief:
            cmd.add_argument('--brief', action='store_true', help='show a compact human-readable summary')
        return cmd

    listing = command('list', viewer=True, brief=True)
    listing.add_argument('--all', action='store_true', help='discover all known repositories, from any directory')
    listing.add_argument('--allow-partial', action='store_true', help='with --all, report boards that could not be read')
    listing.add_argument('--deliverable', type=slug, help='return only this deliverable')
    projection = listing.add_mutually_exclusive_group()
    projection.add_argument('--attention-counts', action='store_true', help='with --all, return owner-attention counts only')
    projection.add_argument('--queue', action='store_true', help='with --all, return Queue items and recent answer receipts')
    listing.add_argument('--include-outside-check-ins', action='store_true',
                         help='with --attention-counts, include due and upcoming outside check-ins')
    show = command('show', viewer=True)
    show.add_argument('deliverable', type=slug, nargs='?')
    show.add_argument('--next-finding', action='store_true', help='include verified stale Next evidence in JSON')
    command('identity')
    verbs.add_parser('export', help='emit the complete persisted Work Board as JSON', allow_abbrev=False)
    board_server.add_parser(verbs)
    lint = command('lint')
    lint.add_argument('--all', action='store_true', help='lint all known repositories, from any directory')

    create = command('add')
    create.add_argument('title', type=nonempty, help='deliverable title')
    create.add_argument('legacy_title', type=nonempty, nargs='?', metavar='TITLE',
                        help='legacy PROJECT TITLE syntax; project is detected from Git')
    create.add_argument('--deliverable', type=slug)
    create.add_argument('--owner', type=nonempty)
    create.add_argument('--goal', type=nonempty)
    create.add_argument('--goal-id', type=slug, help='attach to an existing goal')
    create.add_argument('--next', type=nonempty)
    about_options(create)

    def mutation(name, handler, parent=verbs, *, implicit_text=False, brief=False):
        cmd = command(name, parent, brief=brief)
        cmd.set_defaults(handler=handler)
        cmd.add_argument('deliverable', type=None if implicit_text else slug, nargs='?')
        cmd.add_argument('--repository-key', help='fail if the current repository key differs')
        return cmd

    about_options(mutation('about', describe), edit=True)
    reminder_mode = command('reminders').add_mutually_exclusive_group()
    reminder_mode.add_argument('--wake', action='store_true', help='start background delivery for pending waits')
    reminder_mode.add_argument('--stop-for', metavar='PASEO_HOME', type=Path,
                               help='stop background delivery for an isolated Paseo home')
    for action, handler in (('start', start), ('next', mark_next)):
        next_action = mutation(action, handler)
        main_text(next_action, '--next')
        reference = next_action.add_mutually_exclusive_group()
        reference.add_argument('--next-question', type=question_reference, metavar='QUESTION_ID')
        reference.add_argument('--next-release', type=next_release, metavar='VERSION')
    prerequisite_options(mutation('start-after', set_starts_after))
    blocker = mutation('block', block)
    blocker_options(blocker)
    supersession = blocker.add_mutually_exclusive_group()
    supersession.add_argument('--superseded-by', type=slug, metavar='DELIVERABLE')
    supersession.add_argument('--superseded-by-question', type=question_reference, metavar='QUESTION_ID')
    wait = mutation('waiting', waiting)
    wait.add_argument('--for', dest='recipient', type=nonempty)
    main_text(wait, '--reason', required=False)
    wait.add_argument('--waiting-on', type=one_line, metavar='PERSON')
    wait.add_argument('--check-in', type=board_outside.interval, metavar='INTERVAL')
    wait.set_defaults(_outside_parser=wait)
    schedule_help = 'activate on YYYY-MM-DD or YYYY-MM-DDTHH:MM in the board owner time zone'
    wait.add_argument('--not-before', help=schedule_help)
    reference = wait.add_mutually_exclusive_group()
    reference.add_argument('--question', type=question_reference, metavar='QUESTION_ID',
                           help='link an unanswered question on this item')
    reference.add_argument('--pr', type=positive_int, metavar='N', help='link a PR in this repository')
    wait.add_argument('--design-url', type=design_review_url, help='loopback or kit-registered tailnet URL for an owner design review')
    wait.add_argument('--design-workspace', type=workspace_id, help='Paseo workspace ID containing the mockup')
    person = mutation('person-request', person_request)
    person.add_argument('--name', dest='person', type=one_line, required=True)
    registration = mutation('person-confirm', person_confirm)
    registration.add_argument('question_id', type=question_reference)
    finish = mutation('done', done)
    later = mutation('defer', defer)
    defer_target = later.add_mutually_exclusive_group(required=True)
    defer_target.add_argument('--question', type=question_reference, metavar='QUESTION_ID')
    defer_target.add_argument('--if-owner-wait-since', help='defer this standalone owner wait')
    later.add_argument('--not-before', required=True, help=schedule_help)
    finish.add_argument('--if-owner-wait-since', help='fail if this standalone owner wait changed')
    activity = mutation('log', log)
    activity.intermix = True
    activity.add_argument('note', type=nonempty, nargs='?')
    activity.add_argument('--note', '--text', dest='text', type=nonempty)

    check = verbs.add_parser('check', allow_abbrev=False,
                             epilog='Use check --stale as an alias for check stale.')
    checks = check.add_subparsers(dest='check', required=True)
    new_check = mutation('add', check_add, checks, implicit_text=True)
    main_text(new_check, '--text', fallback='deliverable')
    new_check.add_argument('--id', type=slug)
    new_check.add_argument('--kind', choices=KINDS, required=True)
    new_check.add_argument('--assignee', type=nonempty)
    complete_check = mutation('done', check_done, checks)
    complete_check.add_argument('check_id', type=slug)
    complete_check.add_argument('--by', type=nonempty)
    flag = mutation('flag', check_flag, checks)
    flag.add_argument('check_id', type=slug)
    flag.add_argument('--by', type=nonempty)
    main_text(flag, '--note')
    stale = command('stale', checks, brief=True)
    stale.add_argument('--days', type=positive_int, default=2)
    stale.add_argument('--idle-hours', type=positive_int, default=24,
                       help='flag owners with known activity older than this many hours (default: 24)')
    stale.add_argument('--all', action='store_true', help='check all known repositories')
    stale.add_argument('--polling', action='store_true', help='include bounded live-agent polling findings')

    goals = verbs.add_parser('goal', allow_abbrev=False).add_subparsers(dest='goal', required=True)
    goal_list = command('list', goals, viewer=True)
    goal_list.add_argument('--all', action='store_true', help='discover all known repositories')
    goal_list.add_argument('--allow-partial', action='store_true', help='with --all, report boards that could not be read')
    goal_create = command('create', goals)
    goal_create.add_argument('title', type=one_line)
    goal_create.add_argument('--id', type=slug)
    goal_create.add_argument('--step', type=one_line, action='append', default=[])
    about_options(goal_create)

    def goal_command(name, parent=goals):
        cmd = command(name, parent)
        cmd.add_argument('goal_id', type=slug)
        return cmd

    steps = goals.add_parser('step', allow_abbrev=False).add_subparsers(dest='step', required=True)
    step_add = goal_command('add', steps)
    main_text(step_add, '--text', convert=one_line)
    step_add.add_argument('--phase', type=one_line, help='optional phase label')
    step_add.add_argument('--deliverable', type=slug, help='derive completion from a deliverable in this goal')
    step_link = goal_command('link', steps)
    step_link.add_argument('step_id', type=slug)
    step_link.add_argument('deliverable', type=slug)
    goal_command('unlink', steps).add_argument('step_id', type=slug)
    goal_command('complete', steps).add_argument('step_id', type=slug)
    goal_command('remove', steps).add_argument('step_id', type=slug)
    step_start_after = goal_command('start-after', steps)
    step_start_after.add_argument('step_id', type=slug)
    prerequisite_options(step_start_after)
    step_block = goal_command('block', steps)
    step_block.add_argument('step_id', type=slug)
    blocker_options(step_block)
    step_wait = goal_command('waiting', steps)
    step_wait.add_argument('step_id', type=slug)
    step_wait.add_argument('--waiting-on', type=one_line, required=True, metavar='PERSON')
    step_wait.add_argument('--check-in', type=board_outside.interval, required=True, metavar='INTERVAL')
    main_text(step_wait, '--reason')
    step_clear = goal_command('clear-wait', steps)
    step_clear.add_argument('step_id', type=slug)
    clear = step_clear.add_mutually_exclusive_group(required=True)
    clear.add_argument('--outside', action='store_true')
    clear.add_argument('--blocker', dest='blocker_id', metavar='ID')
    goal_command('attach').add_argument('deliverable', type=slug)
    main_text(goal_command('park'), '--reason', convert=one_line)
    goal_command('reopen')
    review = goal_command('review-action')
    review.add_argument('--review-action', choices=('close', 'reopen'), required=True)
    review.add_argument('--repository-key', required=True)
    review.add_argument('--if-revision', required=True)
    review.add_argument('--if-state-at', required=True)
    review_reason = review.add_mutually_exclusive_group()
    review_reason.add_argument('--reason', type=one_line)
    review_reason.add_argument('--payload-stdin', action='store_true', help=argparse.SUPPRESS)
    about_options(goal_command('about'), edit=True)
    goal_done = goal_command('done')
    authority = goal_done.add_mutually_exclusive_group(required=True)
    authority.add_argument('--as-owner', action='store_true', help='record a direct owner decision')
    authority.add_argument('--owner-approval', type=nonempty, help='cite the owner approval')
    goal_done.add_argument('--by', type=nonempty, help='orchestrator attribution for --owner-approval')

    question = mutation('ask', ask_from_cli, implicit_text=True, brief=True)
    main_text(question, '--text', fallback='deliverable')
    question.add_argument('--id', type=question_reference)
    question.add_argument('--preview-port', type=preview.port_number,
                          help='share an HTTP preview and include its links in the question')
    question.add_argument('--preview-helper-port', type=preview.port_number,
                          help='check an Impeccable live helper used only on a subpage')
    question.add_argument('--by', type=nonempty, help='agent ID of the asker (defaults to the current agent)')
    question.add_argument('--intent', choices=('decision', 'input'))
    question.add_argument('--requester', type=board_server.routing_person_id, metavar='PERSON_ID')
    question.add_argument('--context-stdin', action='store_true', help='read optional question context as JSON')
    question.add_argument('--not-before', help=schedule_help)
    question.add_argument('--choice', type=nonempty, action='append', default=[])
    question.add_argument('--headline', type=one_line, help='short question separate from the full text')
    question.add_argument('--blocks', type=one_line, help='what work is blocked until this question is answered')
    audience = question.add_mutually_exclusive_group()
    audience.add_argument('--waiting-on', type=one_line, metavar='PERSON')
    audience.add_argument('--with-owner', action='store_true',
                          help='route to the project owner without a separate triage step')
    audience.add_argument('--to', type=board_server.routing_person_id, metavar='PERSON_ID',
                          help='address a Decision to a verified server person')
    question.add_argument('--check-in', type=board_outside.interval, metavar='INTERVAL')
    question.set_defaults(_outside_parser=question)
    question.add_argument('--recommend-choice', type=positive_int, metavar='N',
                          help='mark the Nth --choice as recommended (1-based)')
    question.add_argument('--choice-consequence', type=choice_consequence, action='append', default=[],
                          metavar='N=TEXT', help='one-line consequence for the Nth --choice (repeatable)')
    question.add_argument('--choice-requires-note', type=positive_int, action='append', default=[],
                          metavar='N', help='require an explanation for the Nth --choice (repeatable)')
    question.add_argument('--free-text', action='store_true')
    replacement = question.add_mutually_exclusive_group()
    replacement.add_argument('--follow-up', type=question_reference, metavar='QUESTION_ID',
                             help='ask a new question and close this answered question')
    replacement.add_argument('--supersedes', type=question_reference, metavar='QUESTION_ID',
                             help='replace this question and keep it in history')
    context = mutation('question-context', question_context)
    context.description = 'Publish updated question context from JSON on standard input.'
    context.add_argument('question_id', type=question_reference, metavar='QUESTION_ID')
    for verb in ('seen', 'with-owner'):
        mutation(verb, triage_question).add_argument('question_id', type=question_reference, metavar='QUESTION_ID')
    discussion = mutation('discuss', discuss)
    discussion_target = discussion.add_mutually_exclusive_group(required=True)
    discussion_target.add_argument('question_id', nargs='?', type=question_reference, metavar='QUESTION_ID')
    discussion_target.add_argument('--if-owner-wait-since', help='discuss this standalone owner wait')
    reply = mutation('answer', answer)
    reply.example = 'agent-kit board answer my-deliverable q-1 --text "Approved"'
    reply.set_defaults(_answer_parser=reply)
    reply.add_argument('question_id', type=question_reference)
    reply.add_argument('--also', type=question_reference, action='append', default=[], metavar='QUESTION_ID',
                       help='record the same answer on another question in this deliverable (repeatable)')
    reply.add_argument('--by', type=nonempty)
    reply.add_argument('--note', type=nonempty, help='explanation for the chosen answer')
    answer_text = reply.add_mutually_exclusive_group()
    answer_text.add_argument('--text', type=nonempty, help='record an exact choice or answer a question without choices')
    answer_text.add_argument('--other', dest='other_text', type=nonempty, metavar='TEXT',
                             help='record an answer outside the choices')
    close = mutation('resolve', resolve)
    close.add_argument('question_id', type=question_reference)
    main_text(close, '--note', help_text='record how the answer was handled')
    reconcile = command('reconcile-action')
    reconcile.add_argument('deliverable', type=slug)
    reconcile.add_argument('question_id', type=question_reference)
    reconcile.add_argument('--attempt', type=slug, required=True, help='receipt ID from the recorded attempt')
    reconcile.add_argument('--outcome', choices=reserved_actions.RECOVERY_OUTCOMES, required=True)
    reconcile.add_argument('--note', type=nonempty, required=True, help='describe the verified external outcome')
    note = mutation('question-note', question_note)
    note.add_argument('question_id', type=question_reference)
    main_text(note, '--note')
    withdraw = mutation('withdraw', withdraw_question)
    withdraw.add_argument('question_id', type=question_reference)
    main_text(withdraw, '--reason')
    outside_reply = mutation('outside-answer', outside_answer)
    outside_reply.add_argument('question_id', nargs='?', metavar='QUESTION_ID',
                               help='omit for a standalone wait')
    main_text(outside_reply, '--text', fallback='question_id',
              help_text='reply text, required for a standalone reply that looks like a question ID')
    outside_reply.add_argument('--handoff', action='store_true', help='send the question or wait back to the owner')
    check_in = mutation('outside-check-in', outside_check_in)
    check_in.add_argument('--question', type=question_reference, metavar='QUESTION_ID')
    check_in.add_argument('--if-check-in-at', required=True, help='require the current outside check-in date')
    check_in.add_argument('--if-updated-at', required=True, help='require the current deliverable revision')
    check_in.add_argument('--later', action='store_true', help='postpone for one day without recording a follow-up')
    confirm = mutation('confirm', confirm_question)
    confirm.add_argument('question_id', type=question_reference, metavar='QUESTION_ID')
    for action in (close, confirm):
        action.add_argument('--if-check', type=slug, help='require the check generation from an agent prompt')
    take = mutation('claim', claim)
    take.add_argument('--by', type=nonempty)
    take.add_argument('--note', type=nonempty)
    release = mutation('resume', resume)
    release.add_argument('--by', type=nonempty)
    release.add_argument('--note', type=nonempty)
    for action in (reply, take, release, finish, later, discussion):
        action.add_argument('--if-updated-at', help='fail if the item changed since this revision')
    for action in (reply, take, release, discussion):
        action.add_argument('--payload-stdin', action='store_true', help=argparse.SUPPRESS)
    delivery = command('delivery')
    delivery.add_argument('deliverable', type=slug)
    delivery.add_argument('receipt_id', type=slug)
    delivery.add_argument('agent_id', type=nonempty, nargs='?')
    delivery.add_argument('outcome', choices=('accepted', 'unconfirmed', 'not_sent'), nargs='?')
    delivery.add_argument('--repository-key', required=True)
    delivery.add_argument('--payload-stdin', action='store_true', help=argparse.SUPPRESS)
    links = mutation('link', link)
    links.add_argument('--design', type=slug)
    links.add_argument('--pr', help='import a dev-insights PR JSON snapshot')
    links.add_argument('--job', action='append', default=[], help='import a job JSON snapshot; repeatable')
    return cli


def locate(items, deliverable):
    if not deliverable:
        raise ValueError('provide a deliverable slug or run from an agent with a deliverable label')
    if deliverable not in items:
        raise ValueError(f'unknown deliverable: {deliverable}. Create it with '
                         f'agent-kit board add "TITLE" --deliverable {deliverable}')
    return items[deliverable]


def listing(items, repo, args, timestamp):
    matches = (item for key, item in items.items() if not args.deliverable or key == args.deliverable)
    viewer = args.viewer or repo['project_owner']
    queue = getattr(args, 'queue', False)
    activities = {} if queue else board_workers.read(items.values())
    repository_matches = cache(store.same_repository)
    merged_wait = None if queue else board_lint.PullRequests(repo['cwd'], repo['repository_key'],
                                                            deadline=args.pr_read_deadline).merged_wait
    projected = (store.project_item(item, repo, timestamp, viewer, discover_design=args.all and not queue,
                                    merged_wait=merged_wait, agent_activity=activities,
                                    repository_matches=repository_matches)
                 for item in sorted(matches, key=lambda row: row['deliverable']))
    return {**repo, 'items': list(queue_items(projected, timestamp) if queue else projected)}


def queue_owner_wait(item):
    return item['derived']['waiting_on_you'] and not (
        item['claim'] and (item['owner_wait'] or {}).get('question_id'))


def queue_items(items, timestamp):
    cutoff = timestamp - 2*store.DAY

    def recent(value):
        return bool(value and datetime.fromisoformat(value) >= cutoff)

    for item in items:
        active = item['status'] != 'done'
        questions = item['questions']
        answers = {row['id'] for row in questions if recent((row['answer'] or {}).get('at'))}
        wait = item['owner_wait'] or {}
        linked = wait.get('question_id') if queue_owner_wait(item) else None
        item['questions'] = [row for row in questions if row['id'] in answers
                             or (active and (row['state'] == 'with_owner' or store.is_scheduled(row)
                                             or row['id'] == linked or board_outside.active(row)))]
        standalone = not wait.get('question_id') and (queue_owner_wait(item) or store.is_scheduled(wait))
        if not (item['questions'] or (active and (standalone or item['waiting_on_others']))
                or recent(item.get('done_at'))):
            continue
        visible = {question['id'] for question in item['questions']}
        item.update(activity=[], checklist=[], jobs=[], delivery_receipts=[
            receipt for receipt in item['delivery_receipts']
            if (receipt['kind'] == 'answer' and receipt.get('question_id') in answers)
            or (receipt['kind'] == 'discuss' and (receipt['question_id'] in visible
                or (standalone and receipt.get('wait_since') == wait['since'])))
        ])
        yield item

def attention_count(data, viewer, timestamp, repository_matches, *, include_outside_check_ins=False):
    repo = data['repository']
    count = 0
    next_activation = None
    for saved in data['items'].values():
        if saved['status'] == 'done':
            continue
        item = store.project_item(saved, repo, timestamp, viewer, repository_matches=repository_matches)
        count += queue_owner_wait(item)
        count += sum(1 for _ in store.active_owner_questions(item))
        if include_outside_check_ins and store.owner_recipient(viewer, repo):
            for _, wait in board_outside.pending(saved):
                check_in = board_outside.date(wait['next_check_in_at'])
                if timestamp >= check_in:
                    count += 1
                else:
                    value = wait['next_check_in_at']
                    next_activation = min(value, next_activation) if next_activation else value
        for row in [item['owner_wait'], *item['questions']]:
            if not row:
                continue
            check = row.get('agent_check') or {}
            activations = [row['derived']['activation_at']] if store.is_scheduled(row) else []
            if check.get('state') == 'checking':
                activations.append(check['deadline'])
            if activations:
                next_activation = min(activations + ([next_activation] if next_activation else []))
    result = {'repository_key': repo['repository_key'], 'count': count}
    if next_activation:
        result['next_activation'] = next_activation
    return result


def locate_goal(data, identifier):
    if identifier not in data['goals']:
        raise ValueError('unknown goal: '+identifier)
    return next((members, items) for members, items in store.goal_groups(data, synthesize=False, include_empty=True)
                if any(goal['id'] == identifier for goal in members))


def require_open_goal(goal):
    if goal['closure']:
        raise ValueError('goal is done; use board goal reopen first')


def open_goal_member(members, preferred, items=()):
    aggregate = store.combined_goal(members, items)
    if aggregate['closure']:
        require_open_goal(aggregate)
    goal = preferred if not preferred['closure'] else next((row for row in members if not row['closure']), preferred)
    require_open_goal(goal)
    return goal


def goal_step(description, stamp, phase=None):
    step = {'id': 'step-'+uuid4().hex, 'text': description, 'created_at': stamp, 'completed_at': None}
    if phase is not None:
        step['phase'] = phase
    return step


def closure(args, repo, stamp):
    owner = repo['project_owner']
    owner_ref = store.local_person(owner, repo)
    if args.as_owner:
        if args.by:
            raise ValueError('--by applies to --owner-approval')
        return {'at': stamp, 'by': owner, 'role': 'owner', 'by_identity': owner_ref,
                'approved_by': owner, 'approved_by_identity': owner_ref, 'approval': None}
    by = args.by or agent_id(os.environ.get('PASEO_AGENT_ID', ''))
    if not by:
        raise ValueError('orchestrator closure requires --by or PASEO_AGENT_ID')
    agent = explicit_agent(by, repo) if args.by else by
    identity = (store.local_agent(agent, store.origin_host(store.board_directory())) if agent
                else store.local_person(by, repo))
    return {'at': stamp, 'by': by, 'role': 'orchestrator', 'by_identity': identity,
            'approved_by': owner, 'approved_by_identity': owner_ref, 'approval': args.owner_approval}


def link_step(step, deliverable, items):
    if not any(item['deliverable'] == deliverable for item in items):
        raise ValueError('deliverable must belong to this goal: '+deliverable)
    step['deliverable'] = deliverable


def change_goal(data, args, repo, stamp):
    if args.goal == 'create':
        identifier = args.id or 'goal-'+uuid4().hex
        if identifier.startswith('implicit-'):
            raise ValueError('implicit- IDs are reserved for standalone deliverables')
        if identifier in data['goals']:
            raise ValueError('goal already exists: '+identifier)
        goal = store.new_goal(identifier, args.title, stamp, stamp)
        goal['steps'] = [goal_step(description, stamp) for description in args.step]
        set_about(goal, args.about)
        data['goals'][identifier] = goal
        return identifier

    identifier = args.goal_id
    members, items = locate_goal(data, identifier)
    goal = data['goals'][identifier]
    if args.goal == 'about':
        canonical = members[0]
        before = canonical.get('about')
        set_about(canonical, args.about)
        if canonical.get('about') != before:
            canonical['updated_at'] = stamp
        return identifier
    if args.goal == 'reopen':
        for member in members:
            if member['closure']:
                member['prior_closures'].append(member['closure'])
                member.update(closure=None, updated_at=stamp)
            if member['parked']:
                member.update(parked=None, updated_at=stamp)
        return identifier
    goal = open_goal_member(members, goal, items)

    if args.goal == 'attach':
        item = locate(data['items'], args.deliverable)
        previous = data['goals'].get(store.goal_id(item))
        if previous in members:
            return identifier
        if previous is not None:
            previous_members, previous_items = locate_goal(data, previous['id'])
            require_open_goal(previous)
            require_open_goal(store.combined_goal(previous_members, previous_items))
            if any(step.get('deliverable') == args.deliverable
                   for member in previous_members for step in member['steps']):
                raise ValueError('deliverable is linked to a goal step; unlink it first')
            if len(previous_items) == 1 and all(map(store.empty_implicit_goal, previous_members)):
                for member in previous_members:
                    del data['goals'][member['id']]
            else:
                previous['updated_at'] = stamp
        item['_goal_id'] = goal['id']
    elif args.goal == 'done':
        if any(item['status'] in store.RUNNING for item in items):
            raise ValueError('goal still has running deliverables')
        decision = closure(args, repo, stamp)
        for member in members:
            if not member['closure']:
                member.update(closure=decision, updated_at=stamp)
    elif args.goal == 'park':
        if not goal['parked'] or goal['parked']['reason'] != args.reason:
            goal['parked'] = {'reason': args.reason, 'at': stamp}
        return identifier
    elif args.step == 'add':
        step = goal_step(args.text, stamp, args.phase)
        args.changed_step = step
        if args.deliverable:
            link_step(step, args.deliverable, items)
        goal['steps'].append(step)
    else:
        step = find([step for member in members for step in member['steps']], args.step_id, 'step')
        args.changed_step = step
        goal = next(member for member in members if step in member['steps'])
        require_open_goal(goal)
        if args.step in ('start-after', 'block', 'remove', 'link', 'unlink', 'complete'):
            dependencies = board_dependencies.Dependencies(data)
        if args.step == 'remove' or (args.step in ('link', 'unlink')
                                    and step.get('deliverable') != getattr(args, 'deliverable', None)):
            if dependencies.required_by(goal['id'], step['id']):
                raise ValueError('the step is a start prerequisite; clear its incoming references first')
        if args.step == 'remove':
            goal['steps'].remove(step)
        elif args.step == 'link':
            if step.get('deliverable') == args.deliverable:
                return identifier
            if step.get('starts_after') or step.get('outside_wait') or any(
                    not blocker.get('resolved_at') for blocker in step.get('blockers', [])):
                raise ValueError('clear the step’s own waits and start prerequisites before linking')
            link_step(step, args.deliverable, items)
        elif args.step == 'unlink':
            if 'deliverable' not in step:
                return identifier
            del step['deliverable']
        elif args.step == 'start-after':
            if 'deliverable' in step:
                raise ValueError('linked steps inherit start prerequisites from the deliverable')
            dependencies.set_starts_after(('step', *dependencies.step_key(goal['id'], step['id'])),
                                          args.prerequisites)
        elif args.step in ('block', 'waiting', 'clear-wait'):
            if 'deliverable' in step:
                raise ValueError('linked steps inherit waits from the deliverable')
            if args.step == 'block':
                require_blocker_target(data, args, ('step', *dependencies.step_key(goal['id'], step['id'])), dependencies)
                board_waits.record_blocker(step.setdefault('blockers', []), args, stamp)
            elif args.step == 'waiting':
                board_outside.start(step, args.waiting_on, args.check_in, args.reason, stamp, repo['repository_key'])
            elif args.outside:
                step.pop('outside_wait', None)
            else:
                find(step.get('blockers', []), args.blocker_id, 'blocker')['resolved_at'] = stamp
        elif 'deliverable' in step:
            raise ValueError('linked step completion follows the deliverable; unlink it to complete it manually')
        elif step['completed_at'] is None:
            timestamp = datetime.fromisoformat(stamp)
            require_prerequisites(dependencies, step, timestamp)
            if board_outside.active(step) or any(
                    not blocker.get('resolved_at') and
                    not board_waits.blocker_satisfied(blocker, data['items'], timestamp)
                    for blocker in step.get('blockers', [])):
                raise ValueError('the step still has an unresolved wait')
            step['completed_at'] = stamp
        else:
            return identifier
    goal['updated_at'] = stamp
    return identifier


def mutate_goal(args, directory, root, common, repo):
    if args.goal == 'step' and args.step == 'start-after':
        args.prerequisites = prerequisites(args, root, common)
    if args.goal == 'step' and args.step == 'block':
        prepare_blocker(args, root, common, repo)
    review_interval = board_goal_review.delay(repo, root, common)
    with store.transaction(directory, repo, root, common) as data:
        timestamp = store.now()
        if args.goal == 'review-action':
            if data['repository']['repository_key'] != args.repository_key:
                raise ValueError('goal does not belong to this board repository')
            members, items = locate_goal(data, args.goal_id)
            identifier = board_goal_review.record(members, items, data['repository'], timestamp, review_interval, args)
        else:
            identifier = change_goal(data, args, data['repository'], store.iso(timestamp))
    members, items = locate_goal(data, identifier)
    activities = board_workers.read(items)
    goal = store.project_goal(store.combined_goal(members, items), items, repo, timestamp, args.viewer, activities,
                              dependencies=board_dependencies.Dependencies(data), review_interval=review_interval)
    result = {'goal': goal}
    if step := getattr(args, 'changed_step', None):
        result['step'] = store.project_steps([step], items)[0]
        args.confirmation = f"{args.step.capitalize()} step · {step['id']} · {step['text']}"
    elif args.goal == 'park':
        args.confirmation = f"Parked · {args.reason}"
    elif args.goal == 'reopen':
        args.confirmation = 'Reopened'
    elif args.goal == 'attach':
        args.confirmation = f'Attached deliverable · {args.deliverable}'
    elif args.goal == 'about':
        args.confirmation = 'Updated About' if goal.get('about') else 'Cleared About'
    elif args.goal == 'done':
        args.confirmation = 'Marked done'
    elif args.goal == 'review-action':
        args.confirmation = 'Closed goal' if args.review_action == 'close' else 'Reopened goal'
    if reminders_pending(data, timestamp):
        wake_reminders()
    return result


def goal_listing(data, repo, args, timestamp, activities, repository_matches=None):
    goals = []
    viewer = args.viewer or repo['project_owner']
    repository_matches = repository_matches or cache(store.same_repository)
    dependencies = board_dependencies.Dependencies(data)
    interval = board_goal_review.delay(repo)
    merged_wait = None if args.verb == 'check' else board_lint.PullRequests(
        repo['cwd'], repo['repository_key'], deadline=args.pr_read_deadline).merged_wait
    for members, items in store.goal_groups(data):
        projected = store.project_goal(store.combined_goal(members, items), items, repo, timestamp, viewer, activities,
                                       repository_matches=repository_matches, merged_wait=merged_wait,
                                       dependencies=dependencies, review_interval=interval)
        if args.verb == 'check':
            stale = store.stale_goal(projected, timestamp, args.days)
            if stale is None:
                continue
            projected['stale'] = stale
        goals.append(projected)
    return {**repo, 'goals': goals}


def stale_report(directory, args, timestamp, configured_owner):
    if args.all:
        boards = list(store.discovery(directory, configured_owner=configured_owner))
    else:
        root, _, repo = store.context(Path.cwd(), configured_owner=configured_owner)
        data = store.read_board(directory, repo['repository_key'])
        boards = [{**(data or {'version': 2, 'items': {}, 'goals': {}}), 'repository': repo}]

    activity = board_workers.read(item for data in boards for item in data['items'].values())
    polling = {}
    if args.polling:
        from .board_polling import findings as polling_findings
        polling = polling_findings(boards, timestamp)
    deadline = time.monotonic() + board_stale.GIT_REPORT_SECONDS
    repository_matches = cache(lambda path, key: board_stale.LocalGit(
        path, key, deadline).matches_repository())
    repositories = []
    pending_reminders = False
    for data in boards:
        data = reconcile_board_question_checks(directory, data, timestamp, activity)
        data = store.migrate(data)
        repo = data['repository']
        cwd = repo['cwd'] if args.all else root
        findings = board_stale.findings(data, repo, cwd, activity, timestamp, args.idle_hours,
                                        deadline, repository_matches)
        result = goal_listing(data, repo, args, timestamp, activity, repository_matches)
        if not result['goals']:
            del result['goals']
        if findings := findings + polling.get(repo['repository_key'], []):
            result['findings'] = findings
        repositories.append(result)
        pending_reminders |= reminders_pending(data, timestamp)

    if pending_reminders:
        wake_reminders()

    if args.all:
        return {'repositories': repositories, 'lint_command': 'agent-kit board lint --all'}
    return {**repositories[0], 'workspace_root': str(root), 'lint_command': 'agent-kit board lint'}


def launch_question_checks(root, key):
    try:
        board_question_check.launch(root, key)
    except OSError:
        print('agent-kit board: question check delivery pending until the next stale check', file=sys.stderr)


def reminders_pending(data, timestamp):
    if os.environ.get('AGENT_KIT_BOARD_REMINDER_AUTOSTART') == '0':
        return False
    try:
        return board_reminders.needs_worker(data, timestamp, board_reminders.settings()[0])
    except ValueError:
        print('agent-kit board: invalid reminder settings. Run board reminders to inspect.', file=sys.stderr)
        return False


def wake_reminders():
    try:
        board_reminder_worker.launch()
    except OSError:
        print('agent-kit board: reminder worker unavailable. Run board reminders to retry.', file=sys.stderr)


def reconcile_board_question_checks(directory, data, timestamp, activity):
    repo = data['repository']
    try:
        if not any((item.get('owner_wait') or {}).get('question_id')
                   or any('agent_check' in question for question in item['questions'])
                   for item in data['items'].values()):
            return data
        timeout = board_question_check.timeout()
        if not any(any(board_question_check.reconcile(deepcopy(item), timestamp, timeout, activity))
                   for item in data['items'].values()):
            return data
        root, common = store.identity(Path(repo['cwd']))
        if store.repository_key(common) != repo['repository_key']:
            return data
        pending = False
        with store.transaction(directory, repo, root, common, preserve_repository=True) as updated:
            reconciled_at = store.now()
            for item in updated['items'].values():
                changed, delivery = board_question_check.reconcile(item, reconciled_at, timeout, activity)
                pending |= delivery
                if changed:
                    item['updated_at'] = store.iso(reconciled_at)
        if pending:
            launch_question_checks(root, repo['repository_key'])
        return updated
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f'agent-kit board: question check sweep pending: {exc}', file=sys.stderr)
        return data


def movement_fields(item):
    fields = {key: value for key, value in item.items() if key not in ('_next_at', '_status_at')}
    if fields['owner_wait']:
        fields['owner_wait'] = {key: value for key, value in fields['owner_wait'].items() if key != 'since'}
    return fields


def deliverable_moved(before, item, note, by, verb):
    if verb == 'log':
        return not before['activity'] or any(
            before['activity'][0].get(key) != value for key, value in (('text', note), ('agent', by)))
    # Keep the legacy revision and activity behavior for repeated commands.
    # Refreshing those timestamps alone does not move the goal.
    return movement_fields(before) != movement_fields(item)


def guard_workflow_question(data, item, args):
    target = args.question_id if args.verb in ('resolve', 'withdraw') else getattr(args, 'supersedes', None)
    if args.verb == 'waiting' and args.waiting_on:
        target = args.question
    if args.verb == 'outside-answer':
        target = args.question_id
    if target:
        question = find(item['questions'], target, 'question')
        if workflow := store.unanswered_question_workflow(data, item['deliverable'], question):
            raise ValueError(f'an unanswered {workflow} question requires a decision through its workflow')


def question_routing(args, directory, repository_key):
    if args.intent is None and args.requester is None and args.to is None:
        return {}
    if args.requester is None:
        raise ValueError('explicit question routing requires --requester PERSON_ID')
    intent = args.intent or 'decision'
    routing = {'intent': intent, 'requester_identity': {'kind': 'person', 'id': args.requester}}
    if intent == 'input':
        if args.to or args.with_owner or args.waiting_on:
            raise ValueError('Input uses the server card and cannot have a Decision recipient or outside wait')
        return routing
    if args.to is None and not args.with_owner:
        raise ValueError('a server Decision requires --with-owner or --to PERSON_ID')
    recipient, authority = board_server.decision_route(directory, repository_key, args.to)
    return {**routing, 'decision_recipient_identity': {'kind': 'person', 'id': recipient},
            'decision_authority': authority}


def mutate(args, directory, root, common, repo):
    expected = getattr(args, 'repository_key', None)
    if expected is not None and expected != repo['repository_key']:
        raise ValueError('repository key does not match the current worktree')
    if args.verb == 'question-context' or getattr(args, 'context_stdin', False):
        try:
            args.context_input = read_payload()
        except (ValueError, RecursionError):
            raise ValueError('could not read question context JSON from stdin') from None
    if args.verb == 'ask':
        args.question_routing = question_routing(args, directory, repo['repository_key'])
    if args.verb == 'start-after':
        args.prerequisites = prerequisites(args, root, common)
    if args.verb == 'block':
        prepare_blocker(args, root, common, repo)
    if args.verb == 'delivery':
        with store.transaction(directory, repo, root, common, preserve_repository=True) as data:
            item = locate(data['items'], args.deliverable)
            record_delivery(item, args)
        return {'item': store.project_item(item, repo, store.now(), args.viewer)}
    plan = getattr(args, 'delivery_plan', None)
    if plan and (not expected or not args.if_updated_at):
        raise ValueError('delivery plans require repository and revision guards')
    args.project_owner = repo['project_owner']
    args.project_repository = repo
    date = getattr(args, 'not_before', None)
    args.schedule = store.not_before_fields(date, root, common) if date is not None else {}
    by, owner, role, label = actor_context(args)
    deliverable = args.deliverable or label
    if not deliverable:
        raise ValueError('provide a deliverable slug or run from an agent with a deliverable label')
    args.preview_repository = repo['repository_key']
    args.preview_path = preview.directory() if getattr(args, 'preview_port', None) is not None else None
    share_lock = preview.ledger(args.preview_path) if args.preview_path else nullcontext()
    pending_checks = False
    with share_lock as args.preview_entries, store.transaction(directory, repo, root, common) as data:
        args.origin = store.local_origin(directory, repo['repository_key'])
        args.actor_identity = (store.local_agent(args.actor_agent, args.origin['host']) if args.actor_agent
                               else store.local_person(by or args.project_owner, repo))
        items = data['items']
        stamp = store.iso(store.now())
        if args.verb == 'add':
            if deliverable in items:
                raise ValueError('deliverable already exists: '+deliverable)
            args.title = args.legacy_title or args.title
            item = items[deliverable] = add(args, owner, role, root, stamp, deliverable)
            note, extras = 'Added deliverable', {}
            item['updated_at'] = stamp
            if args.goal_id:
                members, goal_items = locate_goal(data, args.goal_id)
                goal = open_goal_member(members, data['goals'][args.goal_id], goal_items)
                item['_goal_id'] = goal['id']
                goal['updated_at'] = stamp
            else:
                store.implicit_goal(data['goals'], item)
        else:
            item = locate(items, deliverable)
            remote = getattr(args, 'remote_answer', None)
            if remote:
                binding = board_server_answer.authorize(remote, directory, repo['repository_key'])
                if by != args.project_owner or args.also:
                    raise ValueError('server answer requires the configured local project owner')
                args.actor_identity = store.local_agent(remote['source'], args.origin['host'])
                previous = next((receipt for receipt in item.get('delivery_receipts', ())
                                 if receipt['id'] == remote['event'] and receipt['kind'] == 'answer'), None)
                if previous:
                    return {'item': store.project_item(item, repo, store.now(), args.viewer),
                            'receipt_id': previous['id']}
                question = find(item['questions'], args.question_id, 'question')
                board_server_answer.verify_decision(remote, question, plan)
                if feedback := getattr(args, 'remote_feedback', None):
                    board_server_answer.authorize_feedback(binding, data, deliverable, question['id'], feedback['pins'])
                if (store.unanswered_question_workflow(data, deliverable, question)
                        or (deliverable == design_enrollment.ITEM_ID
                            and args.question_id == design_enrollment.QUESTION_ID)):
                    raise ValueError('this question requires its local approval workflow')
            revision = getattr(args, 'if_updated_at', None)
            if revision is not None and revision != item['updated_at']:
                raise ValueError('deliverable changed; refresh the board before acting')
            wait_since = getattr(args, 'if_owner_wait_since', None)
            if wait_since is not None:
                projected = store.project_item(item, repo, datetime.fromisoformat(stamp), args.viewer)
                wait = projected['owner_wait']
                if (not wait or wait['since'] != wait_since or wait.get('question_id')
                        or not projected['derived']['waiting_on_you']):
                    raise ValueError('standalone owner wait changed; refresh the board before acting')
                if args.verb == 'discuss' and wait.get('derived', {}).get('linked_question_id'):
                    raise ValueError('standalone owner wait changed; refresh the board before acting')
                if args.verb == 'done':
                    if projected['waiting_on_others']:
                        raise ValueError('deliverable has active outside waits')
                    if any(question['answer'] is None and (question['state'] == 'with_owner' or store.is_scheduled(question))
                           for question in projected['questions']):
                        raise ValueError('deliverable has unanswered owner or scheduled questions')
                args.current_wait = item['owner_wait'] or {
                    key: wait[key] for key in ('for', 'reason', 'since')
                }
            goal = data['goals'].get(store.goal_id(item))
            if goal is None:
                raise ValueError('deliverable has no saved goal; use board goal attach first')
            if args.verb == 'start-after':
                args.dependencies = board_dependencies.Dependencies(data)
            if args.verb == 'start' and item.get('starts_after'):
                require_prerequisites(board_dependencies.Dependencies(data), item, datetime.fromisoformat(stamp))
            if args.verb == 'block':
                require_blocker_target(data, args, ('item', deliverable))
                if args.superseded_by:
                    replacement = locate(items, args.superseded_by)
                    if replacement is item:
                        raise ValueError('a deliverable cannot supersede itself')
                    target = replacement
                    seen = {deliverable}
                    while ((record := target.get('superseded')) and record['target_kind'] == 'deliverable'
                           and (next_slug := record['target']) in items):
                        if next_slug in seen:
                            raise ValueError('superseding deliverable would create a cycle')
                        seen.add(next_slug)
                        target = items[next_slug]
                elif args.superseded_by_question:
                    question = find(item['questions'], args.superseded_by_question, 'question')
                    if question['answer'] is None:
                        raise ValueError('the superseding decision must have a recorded answer')
            if args.verb in ('person-request', 'person-confirm') or (args.verb == 'waiting' and not args.waiting_on):
                args.repository = data['repository']
                people = args.repository.get('outside_people', [])
                args.known_people = store.outside_recipients(items.values(), people)
            if args.verb == 'waiting' and not args.waiting_on:
                if args.recipient and args.recipient.casefold() == 'owner':
                    args.recipient = args.project_owner
                recipient = args.recipient or args.project_owner
                outside = args.known_people
                args.wait_identity = store.wait_recipient_identity(recipient, repo, outside)
                if args.wait_identity is None:
                    names = [args.project_owner, *repo.get('owner_aliases', ()), *sorted(outside.values())]
                    raise ValueError('unknown wait recipient. Valid names: ' + ', '.join(names)
                                     + '. Use board person-request DELIVERABLE --name NAME to ask the owner to confirm creating an outside person.')
                if args.wait_identity['kind'] == 'person':
                    if not args.check_in:
                        raise ValueError('waiting on an outside person requires --check-in')
                    if args.schedule or args.pr or args.design_url or args.design_workspace:
                        raise ValueError('outside waits take a check-in interval without owner scheduling, PR or design options')
                    args.waiting_on = args.wait_identity['name']
            guard_workflow_question(data, item, args)
            if args.verb == 'answer':
                if any(find(item['questions'], identifier, 'question').get('intent') == 'input'
                       for identifier in (args.question_id, *args.also)):
                    raise ValueError('submit Input on the linked Work Board server card')
            before = deepcopy(item)
            note, extras = args.handler(item, args, stamp, by)
            triggers_check = args.verb in ('ask', 'waiting', 'answer', 'with-owner', 'withdraw', 'outside-answer')
            if triggers_check or before['owner_wait'] != item['owner_wait'] or before['owner'] != item['owner']:
                handoff = extras.get('question') if args.verb == 'outside-answer' and args.handoff else None
                changed, pending_checks = board_question_check.reconcile(
                    item, datetime.fromisoformat(stamp), board_question_check.timeout(), begin=triggers_check,
                    confirmed_question=handoff['id'] if handoff else None, before=before)
                if changed and note is None:
                    note = 'Checked conflicting owner questions'
            if item['status'] in store.RUNNING:
                require_open_goal(goal)
            if deliverable_moved(before, item, note, by, args.verb):
                goal['updated_at'] = stamp
            if plan:
                receipt_id = remote['event'] if remote else uuid4().hex
                receipt = {'id': receipt_id, 'kind': args.verb, 'recipients': plan,
                           'question_id': getattr(args, 'question_id', None)}
                if remote and 'source_person' in remote:
                    receipt.update(routing_version=2, intent='decision', authority_person=remote['actor'],
                                   authority_kind=remote['authority'], source_person=remote['source_person'],
                                   consent_revision=remote['consent_revision'], question_version=remote['version'])
                if args.verb == 'answer' and 'approval_subject' in extras['question'] and not getattr(args, 'remote_feedback', None):
                    receipt['approval_binding'] = reserved_actions.answer_binding(extras['question'])
                if args.verb == 'discuss' and wait_since is not None:
                    receipt['wait_since'] = wait_since
                item.setdefault('delivery_receipts', []).append(receipt)
                extras['receipt_id'] = receipt['id']
        if note is not None:
            store.refresh_design(item, repo)
            item['updated_at'] = stamp
            pr_updated = (args.verb == 'link' and args.pr is not None
                          and store.pr_review_key(before['pr']) != store.pr_review_key(item['pr']))
            review_started = (args.verb != 'add' and item['status'] == 'in_review'
                              and before.get('_status_at') != item.get('_status_at'))
            store.record_activity(item, note, stamp, by, args.actor_identity,
                                  pr_updated=pr_updated, review_started=review_started)
    if pending_checks:
        launch_question_checks(root, repo['repository_key'])
    changed_next = args.verb == 'next' and before.get('_next_at') != item.get('_next_at')
    if ((changed_next or args.verb in ('add', 'start', 'ask', 'waiting', 'with-owner',
                                       'outside-answer', 'block', 'done', 'defer'))
            and reminders_pending(data, datetime.fromisoformat(stamp))):
        wake_reminders()
    if args.verb in ('answer', 'resolve', 'done', 'withdraw', 'outside-answer') or (args.verb == 'ask' and (args.follow_up or args.supersedes)):
        try:
            # Work Board has a short CLI deadline for receiving the saved delivery receipt.
            preview.schedule_sweep()
        except (OSError, ValueError) as exc:
            print(f'agent-kit preview: cleanup pending: {exc}', file=sys.stderr)
    projected = store.project_item(item, repo, datetime.fromisoformat(stamp), args.viewer)
    if 'question' in extras:
        extras['question'] = find(projected['questions'], extras['question']['id'], 'question')
        if 'preview' in extras:
            extras['preview'].update(extras['question']['preview'])
    if 'questions' in extras:
        extras['questions'] = [find(projected['questions'], question['id'], 'question') for question in extras['questions']]
    args.confirmation = f"Next: {args.next}" if args.verb in ('start', 'next') else note
    return {'item': projected, **extras}


def sweep_previews():
    try:
        for warning in preview.sweep():
            print(f'agent-kit preview: {warning}', file=sys.stderr)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        # Cleanup failure must leave the saved Board change and its delivery receipt intact.
        print(f'agent-kit preview: cleanup pending: {exc}', file=sys.stderr)


def display_state(row, state):
    if row and (outside := board_outside.active(row)):
        return 'waiting on '+outside['person']
    if row and (check := row.get('agent_check')):
        return {'checking': 'checking with agent', 'confirmed': state+' · Still needed',
                'unconfirmed': state+' · Agent did not confirm', 'no_agent': state+' · No agent'}[check['state']]
    if row and store.is_scheduled(row):
        return 'later (from '+row['derived']['activation_input']+')'
    if row and state in store.OPEN_QUESTIONS and row.get('discussion_started_at'):
        return 'discussing with orchestrator'
    return state


def display_status(item):
    if item.get('superseded'):
        return 'superseded'
    if item['derived'].get('answered_wait'):
        return 'answered, agent to act'
    if reasons := item['derived'].get('wait_reasons'):
        reason = reasons[0]
        return f"waiting on {reason['subject']} since {reason['since']}, check {reason['next_check_in_at']}"
    if item['derived'].get('needs_owner'):
        return 'needs an owner'
    wait = item['owner_wait'] if item['status'] == 'waiting_on_owner' else None
    return display_state(wait, item['status'])


def emit_questions(questions, *, details=False):
    for question in questions:
        print(f"  {question['id']} · {display_state(question, question['state'])} · {question['text']}")
        if details:
            emit_question_details(question)
        emit_answer(question)
        if (resolution := question.get('resolution')) and (resolution.get('superseded_by') or question.get('withdrawal')):
            print('    '+resolution['note'])


def emit_question_details(question):
    if blocks := question.get('blocks'):
        print('    Blocks: '+blocks)
    asker = identity_label(question['asker_identity']) or 'Unknown asker'
    recipient = identity_label(question['recipient_identity']) or 'Unknown recipient'
    host = question['origin_host'] or 'Unknown host'
    print(f"    Global ID: {question['global_id']} · From: {asker} · To: {recipient} · Origin: {host}")
    for note in question.get('notes', ()):
        print(f"    Note · {note['by']} · {note['at']} · {note['text']}")
    emit_outside_answers(question)


def identity_label(identity):
    return next((identity[key] for key in ('name', 'id', 'role', 'raw') if identity.get(key)), None)


def emit_outside_answers(row):
    for answer in row.get('outside_answers', ()):
        print(f"    Outside answer · {answer['person']} · {answer['at']} · {answer['text']}")


def emit_outside_waits(item):
    if item['waiting_on_others']:
        print(f"  Waiting on others ({len(item['waiting_on_others'])})")
    for wait in item['waiting_on_others']:
        target = wait.get('question_id', item['deliverable'])
        print(f"    {target} · {wait['person']} · Check-in: {wait['next_check_in_at']} · {wait['reason']}")


def emit_answer(question):
    answer = question.get('answer') or {}
    if answer.get('other') is True:
        print('    Other: '+answer['text'])
    if note := answer.get('note'):
        print('    Answer: '+answer['text'])
        print('    Explanation: '+note)


def emit_stale_brief(result):
    repositories = result.get('repositories', [result])
    if not repositories:
        print('No stale findings.')
    for repository in repositories:
        print(repository['project'])
        for goal in repository.get('goals', ()):
            stale = goal['stale']
            reasons = ', '.join(stale['reasons'])
            print(f"  {goal['id']} · {reasons} · {stale['days_without_movement']}d")
        for finding in repository.get('findings', ()):
            scope = finding.get('deliverable') or finding.get('goal_id') or repository['project']
            summary = finding['code']
            if summary == 'goal_step_deliverable_mismatch' and not finding['remaining_step_ids']:
                summary = 'All goal steps are complete. Review open deliverables '+', '.join(finding['open_deliverables'])
            print(f"  {scope} · {summary}")
        if not (repository.get('goals') or repository.get('findings')):
            print('  No stale findings.')


def emit(result, as_json, *, show_history=False, brief=False, confirmation=None):
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
        return
    if 'repositories' in result:
        for error in result.get('repository_errors', ()):
            label = error.get('project') or error['repository_key']
            print(f'Could not read the work board for {label}.', file=sys.stderr)
        for repository in result['repositories']:
            if 'project' in repository:
                print(repository['project'])
            emit(repository, False, brief=brief)
    elif 'items' in result:
        for item in result['items']:
            print(f"{item['deliverable']}\t{display_status(item)}\t{item['title']}")
            if not brief:
                emit_questions(item['questions'])
                emit_outside_waits(item)
    elif 'goals' in result:
        for goal in result['goals']:
            emit({'goal': goal}, False)
    elif 'goal' in result:
        goal = result['goal']
        status = goal['status']
        if status == 'scheduled':
            status += f" ({goal['activation_at']})"
        elif status == 'idle':
            status += f" ({goal['idle_hours']}h)"
            if goal['parked']:
                status += f" · {goal['parked']['reason']}"
        if count := goal.get('answered_wait_count'):
            status += f' · {count} answered, agent to act'
        if reasons := goal.get('waiting_reasons'):
            status = ' · '.join(f"{row['count']} waiting on {row['subject']}" for row in reasons)
        if count := goal.get('needs_owner_count'):
            status += f' · {count} needs an owner'
        print(f"{goal['id']}\t{status}\t{goal['title']}")
        if confirmation:
            print(confirmation)
        else:
            for step in goal['remaining_steps']:
                print(f"  {step['id']}\t{step['text']}")
    elif 'item' in result:
        item = result['item']
        print(f"{item['deliverable']} · {display_status(item)} · {item['title']}")
        if confirmation and not brief:
            print(confirmation)
        elif not brief and show_history and item['next']:
            print('Next: '+item['next'])
        if 'questions' in result:
            emit_questions(result['questions'])
        elif 'question' in result:
            question = result['question']
            headline = question.get('headline') or question['text'].splitlines()[0]
            summary = f"Question: {question['id']} · {display_state(question, question['state'])}"
            print(f'{summary} · {headline}' if brief else summary)
            emit_answer(question)
            if 'preview' in question:
                print('\n'.join(preview.link_lines(question['preview'])))
            if question.get('resolution') is not None:
                print('Resolution: '+question['resolution']['note'])
        elif show_history:
            emit_questions(item['questions'], details=True)
            emit_outside_answers(item)
        if show_history:
            emit_outside_waits(item)
    elif 'count' in result:
        print(f"{result['repository_key']}\t{result['count']}")
    else:
        print(result['repository_key'])


def parse_cli(argv):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:2] == ['check', '--stale']:
        argv[1] = 'stale'
    cli = parser()
    args, extra = cli.parse_known_args(argv)
    if spec := getattr(args, '_main_text', None):
        command, field, option, required, fallback, convert = spec
        positional, named = args._positional_text, getattr(args, field)
        try:
            if fallback and (candidate := getattr(args, fallback)) is not None:
                if positional is None and named is None:
                    if fallback == 'question_id' and question_reference(candidate, optional=True) is not None:
                        command.error('reply text is missing. Supply text after the question ID, '
                                      'or use --text for a standalone reply.')
                    positional = convert(candidate)
                    setattr(args, fallback, None)
                else:
                    validate = question_reference if fallback == 'question_id' else slug
                    setattr(args, fallback, validate(candidate))
        except argparse.ArgumentTypeError as exc:
            command.error(str(exc))
        if positional is not None and named is not None:
            command.error(f'use either positional text or {option}')
        if required and positional is None and named is None:
            command.error(f'supply positional text or {option}')
        setattr(args, field, positional if named is None else named)
    if extra:
        if args.verb == 'answer':
            args._answer_parser.error('unexpected arguments. Supply answer text with --text or --other.')
        cli.error('unrecognized arguments: '+' '.join(extra))
    if blocker_parser := getattr(args, '_blocker_parser', None):
        dependency = args.depends_on or args.pr_number
        if bool(dependency) != (args.wait_kind == 'dependency'):
            blocker_parser.error('use --wait-kind dependency with --depends-on DELIVERABLE or --pr N')
        if args.watcher and (args.wait_kind != 'ci' or not agent_id(args.watcher)):
            blocker_parser.error('--watcher requires --wait-kind ci and a valid agent ID')
        if args.ci_run_id and args.wait_kind != 'ci':
            blocker_parser.error('--run-id requires --wait-kind ci')
        if args.until and args.wait_kind != 'time':
            blocker_parser.error('--until requires --wait-kind time')
        if (args.job_id is not None) != (args.wait_kind == 'job') or (args.job_id and not re.fullmatch('[a-f0-9]{32}', args.job_id)):
            blocker_parser.error('use --wait-kind job with an attached --job notification ID')
        if (getattr(args, 'superseded_by', None) or getattr(args, 'superseded_by_question', None)) and (args.wait_kind or args.check_in):
            blocker_parser.error('supersession closes the item and takes no wait kind or check-in')
    if args.verb == 'answer':
        if args.also and args.payload_stdin:
            args._answer_parser.error('bundled answers require CLI answer text and recorded attribution')
        args.other = args.other_text is not None
        if args.other and not args.payload_stdin:
            args.text = args.other_text
        if args.text is None and not args.payload_stdin:
            args._answer_parser.error('answer requires --text or --other')
    if outside_parser := getattr(args, '_outside_parser', None):
        if (args.waiting_on and not args.check_in) or (args.verb != 'waiting' and args.check_in and not args.waiting_on):
            outside_parser.error('--waiting-on and --check-in must be provided together')
        if args.verb == 'waiting' and not (args.reason or args.waiting_on):
            outside_parser.error('waiting requires --reason')
        if args.verb == 'waiting' and not (args.waiting_on or args.recipient or args.question or args.pr):
            outside_parser.error('choose --for owner or --waiting-on PERSON for a standalone wait. '
                                 'Use board block --wait-kind for CI, dates, jobs and dependencies.')
        if args.waiting_on and (args.not_before or any(getattr(args, field, None) is not None for field in
                ('recipient', 'pr', 'design_url', 'design_workspace', 'preview_port', 'preview_helper_port'))):
            outside_parser.error('outside waits cannot be combined with owner, preview, PR or activation options')
    if args.verb in ('done', 'defer') and args.if_owner_wait_since is not None and args.if_updated_at is None:
        cli.error('--if-owner-wait-since requires --if-updated-at')
    if args.verb == 'list' and (args.attention_counts or args.queue) and (not args.all or args.deliverable):
        flag = '--queue' if args.queue else '--attention-counts'
        cli.error(flag+' requires --all and cannot be combined with --deliverable')
    if args.verb == 'list' and args.include_outside_check_ins and not args.attention_counts:
        cli.error('--include-outside-check-ins requires --attention-counts')
    if getattr(args, 'allow_partial', False) and not args.all:
        cli.error('--allow-partial requires --all')
    return args


def global_listing(directory, args, timestamp, configured_owner, *, goals):
    errors = []

    def unavailable(key, project=None):
        label = store.text(project)
        if label and re.search(r'[\ud800-\udfff]', label):
            label = ''
        errors.append({'repository_key': key, **({'project': label} if label else {})})

    boards = store.discovery(directory, configured_owner=configured_owner,
                             on_error=unavailable if args.allow_partial else None)
    if goals:
        boards = list(boards)
        activities = board_workers.read(item for data in boards for item in data['items'].values())
    repository_matches = cache(store.same_repository)
    repositories = []
    for data in boards:
        repo = data['repository']
        try:
            if goals:
                row = goal_listing(store.migrate(data), repo, args, timestamp, activities, repository_matches)
            elif args.attention_counts:
                row = attention_count(data, args.viewer or repo['project_owner'], timestamp, repository_matches,
                                      include_outside_check_ins=args.include_outside_check_ins)
            else:
                row = listing(data['items'], repo, args, timestamp)
            if args.allow_partial:
                # A row that cannot be emitted as UTF-8 JSON must not poison the aggregate.
                json.dumps(row, ensure_ascii=False, allow_nan=False).encode('utf-8')
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
            if not args.allow_partial:
                raise
            unavailable(repo['repository_key'], repo.get('project'))
        else:
            repositories.append(row)
    return {'repositories': repositories, **({'repository_errors': errors} if errors else {})}


def main(argv=None):
    args = parse_cli(argv)
    try:
        if getattr(args, 'payload_stdin', False):
            load_plugin_payload(args)
        if args.verb == 'answer' and args.text is None and not getattr(args, 'remote_feedback', None):
            args._answer_parser.error('answer requires --text or --other')
        if args.verb == 'delivery' and (args.agent_id is None or args.outcome is None):
            raise ValueError('delivery requires a recipient and outcome')
        if args.verb == 'identity':
            _, common = store.identity(Path.cwd())
            emit({'repository_key': store.repository_key(common)}, args.json)
            return 0
        directory = store.board_directory()
        if args.verb == 'export':
            _, common = store.identity(Path.cwd())
            board_export.emit(directory, store.repository_key(common))
            return 0
        if args.verb == 'server':
            board_server.run(args, directory)
            return 0
        timestamp = store.now()
        if args.verb == 'reminders':
            if args.stop_for is not None:
                from sync import locations
                board_reminder_worker.refresh(directory, None, locations()[1], stop_for=args.stop_for)
                result = {'worker_stopped': True}
            elif args.wake:
                wake_reminders()
                result = {'worker_requested': True}
            else:
                result = board_reminders.run(directory)
            if args.json:
                print(json.dumps(result))
            elif args.stop_for is not None:
                print('Board reminder worker stopped')
            elif args.wake:
                print('Board reminder worker requested')
            else:
                print(f"Queued {result['check_ins_queued']} check-ins and {result['digests_queued']} digests")
                if outside_due := result.get('outside_check_ins_due'):
                    print(f'{outside_due} outside check-ins need owner follow-up')
            return 0
        if args.verb == 'lint':
            board_lint.emit(board_lint.report(directory, args.all, timestamp), args.json)
            return 0
        configured_owner = cache(store.configured_owner_name)
        args.pr_read_deadline = time.monotonic() + 0.75
        args.viewer = getattr(args, 'viewer', None) or configured_owner()
        reading_goals = args.verb == 'goal' and args.goal == 'list'
        checking_stale = args.verb == 'check' and args.check == 'stale'
        if checking_stale:
            sweep_previews()
            result = stale_report(directory, args, timestamp, configured_owner)
        elif (reading_goals or args.verb == 'list') and args.all:
            result = global_listing(directory, args, timestamp, configured_owner, goals=reading_goals)
        else:
            root, common, repo = store.context(Path.cwd(), configured_owner=configured_owner)
            args.viewer = args.viewer or repo['project_owner']
            if reading_goals:
                data = store.local_goals(directory, repo, root, common)
                activities = board_workers.read(data['items'].values())
                result = goal_listing(data, repo, args, timestamp, activities)
                result['workspace_root'] = str(root)
            elif args.verb == 'reconcile-action':
                result = reserved_actions.ApprovalBoard.reconcile(
                    root, f'{args.deliverable}/{args.question_id}', args.attempt, args.outcome, args.note)
                args.confirmation = f'Reconciled reserved action {args.question_id}'
            elif args.verb == 'goal':
                result = mutate_goal(args, directory, root, common, repo)
            elif args.verb in ('list', 'show'):
                data = store.read_board(directory, repo['repository_key'])
                items = data['items'] if data else {}
                if args.verb == 'list':
                    items = store.refresh_local_designs(directory, repo, root, common, items,
                                                        lambda key: not args.deliverable or key == args.deliverable)
                    result = listing(items, repo, args, timestamp)
                    result['workspace_root'] = str(root)
                    result['viewer'] = args.viewer
                else:
                    label = None
                    if args.deliverable is None:
                        _, _, _, label = actor_context(args)
                    deliverable = args.deliverable or label
                    items = store.refresh_local_designs(directory, repo, root, common, items,
                                                        lambda key: key == deliverable)
                    item = locate(items, deliverable)
                    merged_wait = board_lint.PullRequests(repo['cwd'], repo['repository_key'],
                                                          deadline=args.pr_read_deadline).merged_wait
                    activities = board_workers.read([item])
                    result = {'item': store.project_item(item, repo, timestamp, args.viewer, merged_wait=merged_wait,
                                                         agent_activity=activities)}
                    if args.next_finding:
                        git = board_stale.LocalGit(repo['cwd'], repo['repository_key'],
                                                   time.monotonic() + board_stale.GIT_REPORT_SECONDS)
                        settings = store.project_overlay(identity=(root, common)).get('work_board', {})
                        result['next_finding'] = board_stale.next_finding(
                            result['item'], git, timestamp, board_stale.next_deadline(settings), projected=True)
            else:
                result = mutate(args, directory, root, common, repo)
        brief = getattr(args, 'brief', False)
        if checking_stale and brief and not args.json:
            emit_stale_brief(result)
        else:
            emit(result, args.json or checking_stale, show_history=args.verb == 'show', brief=brief,
                 confirmation=getattr(args, 'confirmation', None))
        return 0
    except board_server_answer.FeedbackWithdrawn as exc:
        print(f'agent-kit board: {exc}', file=sys.stderr)
        return 3
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f'agent-kit board: {exc}', file=sys.stderr)
        return 2
