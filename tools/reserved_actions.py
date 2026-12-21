"""Use guarded Work Board decisions once for an exact reserved action."""

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager

from . import board_store as store, design_enrollment
from .merge_train_approval import SHA, parse_utc


CHOICES = ('Approve', 'Decline')
RECOVERY_OUTCOMES = ('completed', 'no-effect', 'partial-effect')
NEEDS_RECOVERY = ('started', 'uncertain')
MAX_INTEGRATION_PRS = 16
HEX_DIGEST = re.compile(r'[a-f0-9]{64}')
REPOSITORY = re.compile(r'[A-Za-z0-9._-]+/[A-Za-z0-9._-]+')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def validate_subject(subject, repository_key):
    fields = {'kind', 'repository_key', 'repository', 'repository_id', 'ref', 'plan_digest'}
    if (not isinstance(subject, dict) or not fields <= subject.keys()
            or subject['repository_key'] != repository_key
            or not matches(REPOSITORY, subject['repository'])
            or type(subject['repository_id']) is not int or subject['repository_id'] < 1
            or not matches(HEX_DIGEST, subject['plan_digest'])
            or not isinstance(subject['ref'], str)):
        raise ValueError('invalid approval subject')
    if subject['kind'] == 'deploy' and subject.keys() == fields | {'target', 'sha'}:
        if (matches(store.SLUG, subject['target']) and matches(SHA, subject['sha'])
                and re.fullmatch(r'refs/(?:heads|tags)/[^\s]+', subject['ref'])):
            return
    integration_fields = {'run_id', 'base_sha', 'pulls', 'candidate', 'gate_plan_digest'}
    if subject['kind'] == 'integrate-publish' and subject.keys() == fields | integration_fields:
        pulls = subject['pulls']
        if (matches(store.SLUG, subject['run_id']) and subject['run_id'].startswith('integration-')
                and matches(SHA, subject['base_sha']) and matches(SHA, subject['candidate'])
                and matches(HEX_DIGEST, subject['gate_plan_digest'])
                and re.fullmatch(r'refs/heads/[^\s]+', subject['ref'])
                and isinstance(pulls, list) and 1 <= len(pulls) <= MAX_INTEGRATION_PRS
                and all(isinstance(row, dict) and row.keys() == {'number', 'head'}
                        and type(row['number']) is int and 1 <= row['number'] <= 2**31 - 1
                        and matches(SHA, row['head']) for row in pulls)
                and len({row['number'] for row in pulls}) == len(pulls)):
            return
    raise ValueError('invalid approval subject')


def routed(question, owner):
    return (question.get('choices') == list(CHOICES) and question.get('free_text_allowed') is False
            and bool(question.get('with_owner_at')) and not question.get('resolution')
            and not question.get('withdrawal') and not question.get('outside_wait')
            and question.get('recipient_identity') == {'kind': 'owner', 'name': owner})


def guard_answer(item, question, args, by, other):
    if (other or args.text not in CHOICES or args.by or not args.payload_stdin or not args.if_updated_at
            or not args.repository_key or item['status'] == 'done' or by != args.project_owner
            or not routed(question, by)
            or not design_enrollment.has_primary_recipient(args.delivery_plan, question.get('asked_by'))):
        raise ValueError('Confirm this reserved action through Work Board as the project owner')
    validate_subject(question['approval_subject'], args.repository_key)


def answer_binding(question):
    return digest([question['global_id'], question['approval_subject'], question['text'], question['answer']])


def action_options(parser):
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true', help='show the exact plan and approval status')
    mode.add_argument('--request', metavar='DELIVERABLE', help='request owner approval through Work Board')
    mode.add_argument('--apply', action='store_true', help='perform the action using one exact owner approval')
    parser.add_argument('--approval', metavar='DELIVERABLE/q-N', help='select a recorded Work Board approval')


def validate_options(args, parser):
    if args.apply and os.environ.get('AGENT_KIT_GATE_ACTIVE') == '1':
        parser.error('reserved actions cannot apply from a project gate')
    if args.apply and not args.approval:
        parser.error('--apply requires --approval DELIVERABLE/q-N')
    if args.request is not None and args.approval is not None:
        parser.error('--request cannot be used with --approval')


def target_key(subject):
    target = subject['target'] if subject['kind'] == 'deploy' else subject['ref']
    return [subject['kind'], subject['repository_id'], target]


def approval_time(value):
    try:
        time = parse_utc(value)
        if store.iso(time) == value:
            return time
    except (ValueError, OverflowError):
        pass
    raise ValueError('reserved action has an ambiguous timestamp')


def attempt_time(attempt):
    started = approval_time(attempt.get('started_at'))
    if 'finished_at' not in attempt:
        return started
    finished = approval_time(attempt['finished_at'])
    if finished < started:
        raise ValueError('reserved action finished before its recorded start')
    return finished


class ApprovalBoard:
    def __init__(self, cwd, subject):
        self.root, self.common, self.repository = store.context(cwd)
        self.directory = store.board_directory()
        self.key = self.repository['repository_key']
        self.owner = self.repository['project_owner']
        validate_subject(subject, self.key)
        self.subject = subject

    def request(self, deliverable, text):
        from . import board

        caller = os.environ.get('PASEO_AGENT_ID', '')
        actor = board.agent_id(caller)
        if caller and not actor:
            raise ValueError('invalid PASEO_AGENT_ID')
        if actor:
            actor, _, _ = board.attribution(actor)
        with store.transaction(self.directory, self.repository, self.root, self.common) as data:
            item = board.locate(data['items'], deliverable)
            board.require_active(item)
            actor = actor or board.agent_id(store.text(item.get('owner')))
            if not actor:
                raise ValueError('approval requests need a Paseo caller or an assigned deliverable for the answer route')
            stamp = store.iso(store.now())
            identifier = board.next_id(item['questions'], 'q-')
            question = board.new_question(identifier, text, actor, stamp, self.owner,
                                          choices=list(CHOICES), free_text_allowed=False,
                                          seen_at=stamp, with_owner_at=stamp, approval_subject=self.subject)
            item['questions'].append(question)
            self.record(data, item, stamp, actor, question['asker_identity'], f'Requested approval {identifier}')
        return f'{deliverable}/{identifier}'

    @staticmethod
    def find(data, reference):
        deliverable, _, identifier = reference.partition('/')
        if not (store.SLUG.fullmatch(deliverable) and store.SLUG.fullmatch(identifier)):
            raise ValueError('approval must be a Work Board DELIVERABLE/q-N reference')
        item = (data or {}).get('items', {}).get(deliverable)
        questions = [row for row in item['questions'] if row['id'] == identifier] if item else []
        if len(questions) != 1:
            raise ValueError('approval question was not found on this repository’s Work Board')
        return item, questions[0]

    def verified(self, data, reference):
        item, question = self.find(data, reference)
        if question.get('approval_subject') != self.subject:
            raise ValueError('approval subject does not match the exact action plan')
        validate_subject(question['approval_subject'], self.key)
        if question.get('approval_attempt') is not None:
            raise ValueError('approval has already been consumed; inspect its Work Board attempt')
        answer = question.get('answer') or {}
        if (item['status'] == 'done' or not routed(question, self.owner)
                or answer.get('text') != CHOICES[0] or answer.get('by') != self.owner
                or answer.get('other') is True or not question.get('global_id')):
            raise ValueError('the exact action needs a current owner approval through Work Board')
        binding = answer_binding(question)
        receipts = [row for row in item.get('delivery_receipts', [])
                    if row.get('kind') == 'answer' and row.get('question_id') == question['id']
                    and row.get('approval_binding') == binding and matches(store.SLUG, row.get('id'))
                    and design_enrollment.has_primary_recipient(row.get('recipients'), question.get('asked_by'))]
        if len(receipts) != 1:
            raise ValueError('approval has no matching guarded Work Board answer receipt')
        return item, question, receipts[0]['id']

    def status(self, reference):
        if reference is None:
            return 'required'
        try:
            self.verified(store.read_board(self.directory, self.key), reference)
        except ValueError as exc:
            return str(exc)
        return 'approved'

    def require(self, reference):
        self.verified(store.read_board(self.directory, self.key), reference)

    @contextmanager
    def lock(self):
        store.ensure_private(self.directory.lstat(), 0o700, stat.S_ISDIR)
        name = f'action-{digest(target_key(self.subject))}.lock'
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(self.directory/name, flags, 0o600), 'r+') as guard:
            store.ensure_private(os.fstat(guard.fileno()), 0o600, stat.S_ISREG)
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('another attempt is active for this target') from None
            yield guard.fileno()

    @staticmethod
    def record(data, item, stamp, actor, identity, message):
        item['updated_at'] = stamp
        if goal := data['goals'].get(store.goal_id(item)):
            goal['updated_at'] = stamp
        store.record_activity(item, message, stamp, actor, identity)

    def start(self, reference):
        _, _, current = store.context(self.root)
        if (current['repository_key'], current['project_owner']) != (self.key, self.owner):
            raise ValueError('the project owner or repository changed; request fresh approval')
        with store.transaction(self.directory, self.repository, self.root, self.common) as data:
            item, question, receipt = self.verified(data, reference)
            now = store.now()
            self.check_recovery(data, question, now)
            stamp = store.iso(now)
            identity = store.local_person(self.owner, self.repository)
            attempt = {'receipt_id': receipt, 'started_at': stamp, 'state': 'started', 'started_by': identity}
            question['approval_attempt'] = attempt
            self.record(data, item, stamp, self.owner, identity, f'Started reserved action {question["id"]}')
        return attempt

    def recovery_boards(self, current):
        yield current
        try:
            names = sorted(os.listdir(self.directory))
        except OSError:
            raise ValueError('cannot enumerate Work Boards to verify reserved-action recovery') from None
        for name in names:
            key = name.removesuffix('.json')
            if not name.endswith('.json') or key == self.key or not store.REPO_KEY.fullmatch(key):
                continue
            try:
                data = store.read_board(self.directory, key)
            except (OSError, ValueError, RecursionError):
                raise ValueError('cannot read another Work Board to verify reserved-action recovery') from None
            if data is None:
                raise ValueError('another Work Board disappeared while checking reserved-action recovery')
            yield data

    def check_recovery(self, current, question, now):
        target = target_key(self.subject)
        asked = approval_time(question.get('asked_at'))
        approved = approval_time(question['answer'].get('at'))
        if not asked < approved < now:
            raise ValueError('approval timestamps are ambiguous; request a fresh guarded approval')
        # All starts and explicit reconciliations share this target's lease.
        # Atomic board reads therefore suffice even when another checkout has a different board key.
        try:
            for data in self.recovery_boards(current):
                for item in data['items'].values():
                    for prior in item['questions']:
                        attempt = prior.get('approval_attempt')
                        if attempt is None:
                            continue
                        state = attempt['state']
                        if state in ('succeeded', 'failed', 'rejected'):
                            continue
                        if state not in NEEDS_RECOVERY:
                            raise ValueError('unrecognized reserved-action attempt state')
                        subject = prior['approval_subject']
                        validate_subject(subject, data['repository']['repository_key'])
                        if target_key(subject) == target:
                            self.require_reconciled(attempt, asked, approved)
        except (AttributeError, KeyError, TypeError):
            raise ValueError('cannot read reserved-action recovery evidence on Work Board') from None

    @staticmethod
    def require_reconciled(attempt, asked, approved):
        recovery = attempt.get('reconciliation') or {}
        if recovery.get('outcome') not in RECOVERY_OUTCOMES or not store.text(recovery.get('note')):
            raise ValueError('reconcile the earlier attempt explicitly, then request fresh approval')
        last_attempt = attempt_time(attempt)
        observed = approval_time(recovery.get('at'))
        if not last_attempt < observed < asked < approved:
            raise ValueError('request and obtain fresh approval after the earlier attempt was reconciled')

    def finish(self, reference, attempt, state, exit_code=None):
        with store.transaction(self.directory, self.repository, self.root, self.common) as data:
            item, question = self.find(data, reference)
            if question.get('approval_attempt') != attempt or question.get('approval_subject') != self.subject:
                raise ValueError('action attempt changed; reconcile the outcome on Work Board')
            stamp = store.iso(store.now())
            identity = store.local_person(self.owner, self.repository)
            finished = {**attempt, 'state': state, 'finished_at': stamp, 'finished_by': identity}
            if exit_code is not None:
                finished['exit_code'] = exit_code
            question['approval_attempt'] = finished
            self.record(data, item, stamp, self.owner, identity, f'Reserved action {question["id"]} {state}')
        return finished

    @classmethod
    def reconcile(cls, cwd, reference, receipt, outcome, note):
        root, _, repository = store.context(cwd)
        directory = store.board_directory()
        _, question = cls.find(store.read_board(directory, repository['repository_key']), reference)
        subject = question.get('approval_subject')
        board = cls(root, subject)
        with board.lock(), store.transaction(directory, board.repository, root, board.common) as data:
            item, question = board.find(data, reference)
            attempt = question.get('approval_attempt') or {}
            if question.get('approval_subject') != subject or attempt.get('receipt_id') != receipt:
                raise ValueError('the question does not contain that exact reserved-action attempt')
            if attempt.get('state') not in NEEDS_RECOVERY or 'reconciliation' in attempt:
                raise ValueError('the reserved-action attempt does not require reconciliation')
            now = store.now()
            if not attempt_time(attempt) < now:
                raise ValueError('the attempt timestamp is ambiguous; verify the system clock')
            actor = os.environ.get('PASEO_AGENT_ID') or board.owner
            stamp = store.iso(now)
            identity = (store.local_agent(actor, store.origin_host(directory)) if actor != board.owner
                        else store.local_person(actor, repository))
            attempt['reconciliation'] = {'outcome': outcome, 'note': note, 'at': stamp, 'by': actor,
                                         'by_identity': identity}
            board.record(data, item, stamp, actor, identity, f'Reconciled reserved action {question["id"]}')
        projected = store.project_item(item, board.repository, now, board.owner)
        return {'item': projected, 'question': next(row for row in projected['questions']
                                                    if row['id'] == question['id'])}
