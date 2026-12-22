"""Private Work Board relay sessions and ordered receipt acknowledgements."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sys
from uuid import uuid4

from .board_contact import has_contact_details
from . import board_question_check, board_server as server, board_server_answer, board_server_mockup, board_store as store

_REFERENCE = re.compile(r'[a-f0-9]{32}\Z')
_EVENT = {
    'org', 'project', 'source', 'sequence', 'reference', 'deliverable', 'question', 'questionVersion',
    'displayVersion', 'actor', 'text', 'note', 'other', 'routingVersion', 'intent', 'authorityPerson',
    'authorityKind', 'sourcePerson', 'consentRevision', 'retryOf',
}
_COORDINATES = {'org', 'project', 'source', 'sequence', 'reference'}
_TERMINAL = {'delivered', 'uncertain', 'withdrawn', 'blocked', 'answered_locally', 'review_required'}
_FRAME_LIMIT = 256 * 1024


def _integer(value, minimum=0):
    return type(value) is int and minimum <= value <= 2**53 - 1


def _hex(value, pattern=server._ACCOUNT):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _selected(value, keys):
    return {key: value[key] for key in keys}


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _line():
    raw = sys.stdin.buffer.readline(_FRAME_LIMIT + 1)
    if not raw:
        return None
    if len(raw) > _FRAME_LIMIT or not raw.endswith(b'\n'):
        raise ValueError('invalid relay session frame')
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError('invalid relay session frame') from None
    if not isinstance(value, dict):
        raise ValueError('invalid relay session frame')
    return value


def _emit(value):
    print(_encode(value), flush=True)


def _outcome(claim):
    if not isinstance(claim, dict) or not _hex(claim.get('reference'), _REFERENCE):
        raise ValueError('invalid relay terminal claim')
    if claim.get('kind') == 'server' and claim.keys() == {'kind', 'reference', 'status'}:
        if claim['status'] in _TERMINAL:
            return claim['status']
    if claim.get('kind') == 'local' and _hex(claim.get('binding')) and _hex(claim.get('receipt')):
        required = {'binding', 'receipt', 'outcome', 'kind', 'reference'}
        if claim.keys() == required:
            if claim['outcome'] == 'accepted':
                return 'delivered'
            if claim['outcome'] == 'unconfirmed':
                return 'uncertain'
        if claim.keys() == required | {'reason'} and claim['outcome'] == 'not_sent':
            if claim['reason'] == 'local_answer':
                return 'answered_locally'
            if claim['reason'] in ('local_closed', 'policy', 'recipient'):
                return 'blocked'
    raise ValueError('invalid relay terminal claim')


def _validate_proof(event, proof):
    if (not isinstance(proof, dict) or proof.keys() != _COORDINATES | {'claim', 'status'}
            or _encode(_selected(proof, _COORDINATES)) != _encode(_selected(event, _COORDINATES))
            or proof['status'] != _outcome(proof['claim']) or proof['claim']['reference'] != event['reference']):
        raise ValueError('invalid ordered relay proof')


def validate_offer(binding, offer, cursor):
    from .board_store import SLUG
    if (not isinstance(offer, dict) or any(offer.get(key) != binding[key] for key in ('org', 'project', 'source'))
            or not _integer(offer.get('sequence'), cursor + 1) or not _hex(offer.get('reference'), _REFERENCE)):
        raise ValueError('invalid server answer event')
    if offer.get('reconcileOnly') is True:
        if (offer.get('status') not in _TERMINAL or not offer.keys() <= _COORDINATES | {'status', 'reconcileOnly', 'proof'}):
            raise ValueError('invalid server terminal event')
        if 'proof' in offer:
            _validate_proof(offer, offer['proof'])
            if offer['status'] != offer['proof']['status']:
                raise ValueError('invalid server terminal event')
        return
    if (offer.keys() != _EVENT | {'status', 'binding'} or offer['status'] != 'pending'
            or any(not isinstance(offer[key], str) or not SLUG.fullmatch(offer[key])
                   for key in ('deliverable', 'question'))
            or not all(_hex(offer[key]) for key in ('binding', 'displayVersion', 'questionVersion'))
            or offer['binding'] != server._fingerprint(_selected(offer, _EVENT))
            or offer['routingVersion'] != 2 or offer['intent'] != 'decision'
            or offer['sourcePerson'] != binding['server_person'] or offer['actor'] != offer['authorityPerson']
            or not isinstance(offer['actor'], str) or not server._PERSON_ID.fullmatch(offer['actor'])
            or offer['authorityKind'] not in ('project_owner', 'source_holder')
            or not _integer(offer['consentRevision'])
            or not isinstance(offer['text'], str) or not 1 <= len(offer['text']) <= 4000
            or '\0' in offer['text']
            or (offer['note'] is not None and (not isinstance(offer['note'], str) or len(offer['note']) > 4000
                                               or '\0' in offer['note']))
            or has_contact_details([offer['text'], offer['note']])
            or type(offer['other']) is not bool
            or (offer['retryOf'] is not None and (not _integer(offer['retryOf'], 1)
                                                  or offer['retryOf'] >= offer['sequence']))):
        raise ValueError('invalid server answer event')


def _route(binding):
    return [binding[key] for key in ('origin', 'org', 'project', 'source')]


def _event_key(binding, event):
    return server._fingerprint([_route(binding), event['reference']])


def _ledger(board):
    return board.setdefault('_relay_receipts', {})


def _record(board, binding, event):
    return board.get('_relay_receipts', {}).get(_event_key(binding, event))


def _observe_conflict(board, binding, event, attempt_id, outcome):
    observations = board.setdefault('_relay_observations', {})
    key = _event_key(binding, event)
    if key not in observations or outcome == 'accepted':
        observations[key] = {'attempt': attempt_id, 'outcome': outcome}


def _has_conflict(board, binding, event):
    observation = board.get('_relay_observations', {}).get(_event_key(binding, event))
    return observation is not None and observation.get('resolution') != 'prior_not_sent'


def _question(board, event):
    item = board['items'].get(event.get('deliverable'))
    question = next((row for row in item.get('questions', ()) if row['id'] == event.get('question')), None) if item else None
    return item, question


def _display_version(binding, board, item, question):
    deliverable, identifier = item['deliverable'], question['id']
    mode = board_server_mockup.mode_for(binding)
    _, current = board_server_mockup.collect(board, mode, deliverable=deliverable, question=identifier) \
        if mode in ('static', 'interactive') else ({}, [])
    published = [ref for ref in binding.get('mockup_refs', ())
                 if ref['deliverable'] == deliverable and ref['question'] == identifier]
    def inputs(refs):
        return {(ref['input_hash'], ref.get('manifest_hash')) for ref in refs}
    if inputs(current) != inputs(published):
        raise ValueError('displayed mock-up inputs changed')
    hashes = sorted({':'.join((ref['hash'], ref['input_hash'], ref['manifest_hash'])) for ref in published})
    wait = item.get('owner_wait') or {}
    linked_review = bool(wait.get('question_id') == identifier and wait.get('design_url') and wait.get('design_workspace'))
    context = question.get('context')
    if not isinstance(context, dict) or context.get('questionRevision') != board_server_answer.version(question):
        context = None
    return server._fingerprint([
        board_server_answer.version(question, routed=True), question.get('headline'), question.get('choice_details'),
        question.get('preview'), hashes, linked_review, context,
    ])


def _remote(event, receipt_id):
    return {
        'event': receipt_id, 'source': event['source'], 'actor': event['actor'], 'version': event['questionVersion'],
        'source_person': event['sourcePerson'], 'authority': event['authorityKind'],
        'consent_revision': event['consentRevision'],
    }


def _receipt(item, identifier):
    return next((row for row in (item or {}).get('delivery_receipts', ()) if row['id'] == identifier), None)


def _original_answer(question, event, original_id):
    answer = question.get('answer')
    if not isinstance(answer, dict):
        return None
    if (answer.get('text') != event['text'] or answer.get('note') != event['note']
            or bool(answer.get('other')) != event['other']):
        return None
    provenance = board_server_answer.provenance(_remote(event, original_id), question)
    return answer if all(answer.get(key) == value for key, value in provenance.items()) else None


def _same_decision(left, right):
    fields = _EVENT - {'sequence', 'reference', 'retryOf'}
    return _selected(left, fields) == _selected(right, fields)


def _receipt_digest(key, record, outcome, reason):
    return server._fingerprint([key, record.get('attempt'), record.get('original'), outcome, reason])


def _matches_claim(record, key, claim):
    return (claim.get('kind') == 'local' and claim.get('reference') == record.get('reference')
            and claim.get('binding') == record.get('binding')
            and claim.get('receipt') == _receipt_digest(key, record, claim.get('outcome'), claim.get('reason')))


def _bound_receipt(board, binding, record, status, *, event=None):
    """Verify the local delivery receipt and every recorded retry back to the original answer."""
    try:
        original = record['original']
        saved = record['event']
        if event is not None and (saved != _selected(event, _EVENT) or record['binding'] != event['binding']):
            return None
        item, question = _question(board, saved)
        answer = _original_answer(question, saved, original) if question else None
        if not answer:
            return None
        answer_digest = server._fingerprint(answer)
        first = None
        recipient = record['attempt']['recipient']
        if recipient.get('status') != 'pending' or recipient.get('agentId') != question.get('asked_by'):
            return None
        generation = record['attempt']['generation']
        while True:
            entry = record['event']
            if (not _same_decision(saved, entry) or record['original'] != original
                    or answer_digest != record['answer']
                    or record['binding'] != server._fingerprint(entry)
                    or any(record.get(field) != entry[field] for field in _COORDINATES | {'deliverable', 'question'})):
                return None
            key = _event_key(binding, entry)
            attempt = record['attempt']
            mode = attempt.get('mode')
            if (mode not in ('durable', 'legacy') or not _hex(attempt.get('attempt'), _REFERENCE)
                    or not _hex(generation) or attempt.get('generation') != generation
                    or attempt.get('messageId') != (key if mode == 'durable' else None)
                    or not isinstance(attempt.get('daemon'), str) or not attempt['daemon']
                    or attempt.get('recipient') != recipient):
                return None
            matches = [row for row in item.get('delivery_receipts', ()) if row.get('id') == key]
            if len(matches) != 1:
                return None
            receipt = matches[0]
            expected = {
                'id': key, 'kind': 'answer', 'question_id': entry['question'],
                'recipients': [{**recipient, 'status': status}], 'receipt_version': 1,
                'routing_version': entry['routingVersion'], 'intent': entry['intent'],
                'authority_person': entry['authorityPerson'], 'authority_kind': entry['authorityKind'],
                'source_person': entry['sourcePerson'], 'consent_revision': entry['consentRevision'],
                'question_version': entry['questionVersion'], 'displayed_version': entry['displayVersion'],
            }
            if entry['retryOf'] is not None:
                expected['retry_of'] = receipt.get('retry_of')
            if _encode(receipt) != _encode(expected):
                return None
            if first is None:
                first = receipt
            if entry['retryOf'] is None:
                return first if key == original else None
            previous = receipt['retry_of']
            parent = board['_relay_receipts'].get(previous)
            if (not parent or not _integer(entry['retryOf'], 1) or entry['retryOf'] >= entry['sequence']
                    or parent['sequence'] != entry['retryOf'] or _event_key(binding, parent['event']) != previous):
                return None
            claim = parent.get('claim', {})
            if claim.get('outcome') != 'unconfirmed' or not _matches_claim(parent, previous, claim):
                return None
            record, status = parent, 'unconfirmed'
    except (KeyError, TypeError, ValueError):
        return None


class Admission:
    def __init__(self, binding, event, request):
        self.binding = binding
        self.event = event
        self.request = request
        self.key = _event_key(binding, event)
        self.attempt = None

    def verify(self, board, item, question):
        check = board_question_check.project(item, {**question, 'answer': None}, store.now())
        if (question.get('resolution') or item.get('status') == 'done' or item.get('superseded')
                or question.get('outside_wait') or (check or {}).get('state') == 'checking'
                or 'approval_subject' in question
                or store.unanswered_question_workflow(board, item['deliverable'], question)):
            raise ValueError('question is unavailable for mirrored delivery')
        if (_display_version(self.binding, board, item, question) != self.event['displayVersion']
                or board_server_answer.version(question, routed=True) != self.event['questionVersion']):
            raise ValueError('displayed Decision evidence changed')

    def record(self, board, receipt, answer, original=None):
        _, question = _question(board, self.event)
        if not question or _original_answer(question, self.event, original or self.key) != answer:
            raise ValueError('recorded answer does not match the authorized Decision')
        recipient = receipt['recipients'][0]
        attempt = uuid4().hex
        durable = self.request['durable']
        self.attempt = {
            'attempt': attempt, 'mode': 'durable' if durable else 'legacy',
            'daemon': self.request['daemon'], 'messageId': self.key if durable else None,
            'recipient': recipient.copy(), 'generation': server._generation(self.binding),
        }
        _ledger(board)[self.key] = {
            **_selected(self.event, _COORDINATES), 'binding': self.event['binding'], 'attempt': self.attempt,
            'deliverable': self.event['deliverable'], 'question': self.event['question'],
            'original': original or self.key, 'answer': server._fingerprint(answer),
            'event': _selected(self.event, _EVENT),
        }


def _terminal(board, binding, event, outcome, reason=None):
    key = _event_key(binding, event)
    record = _record(board, binding, event)
    if not record:
        record = _ledger(board)[key] = {**_selected(event, _COORDINATES), 'binding': event['binding']}
    if record.get('claim'):
        return False
    if attempt := record.get('attempt'):
        receipt = _bound_receipt(board, binding, record, 'pending',
                                 event=event if event.get('reconcileOnly') is not True else None)
        if not receipt:
            _observe_conflict(board, binding, event, attempt.get('attempt'), outcome)
            return False
        receipt['recipients'][0]['status'] = outcome
    claim = {'kind': 'local', 'reference': event['reference'], 'binding': record['binding'], 'outcome': outcome,
             'receipt': _receipt_digest(key, record, outcome, reason)}
    if reason is not None:
        claim['reason'] = reason
    record['claim'] = claim
    return True


def _prior_answer_record(board, event):
    _, question = _question(board, event)
    if not question or event.get('retryOf') is not None:
        return None
    answer = question.get('answer') or {}
    source = answer.get('source') or {}
    if source.get('channel') != 'work-board-server':
        return None
    return board.get('_relay_receipts', {}).get(source.get('message_ref'))


def _prior_proof(directory, board, binding, event, cursor):
    prior = _prior_answer_record(board, event)
    if (not prior or not _integer(prior.get('sequence'), 1)
            or not prior['sequence'] <= cursor < event['sequence']
            or prior.get('reference') == event['reference']
            or prior.get('claim', {}).get('outcome') != 'not_sent'
            or any(prior.get(field) != event[field] for field in ('org', 'project', 'source', 'deliverable', 'question'))):
        return None
    after = prior['sequence'] - 1
    try:
        rows = server._read_event(directory, binding, after)
        if rows:
            validate_offer(binding, rows[0], after)
            return rows[0].get('proof')
    except server.MirrorRequestError:
        raise
    except (ValueError, RecursionError):
        pass
    return None


def _record_distinct_non_send(board, admission, proof):
    event, binding, key = admission.event, admission.binding, admission.key
    prior = _prior_answer_record(board, event)
    observation = board.get('_relay_observations', {}).get(key)
    if (not proof or not prior or _record(board, binding, event)
            or (observation is not None and (
                observation.keys() - {'attempt', 'outcome', 'review_reported'}
                or 'attempt' not in observation or observation['attempt'] is not None
                or observation.get('outcome') != 'unconfirmed'))):
        return False
    claim = prior.get('claim', {})
    if (proof['status'] != 'blocked' or proof['claim'] != claim or claim.get('outcome') != 'not_sent'
            or any(proof[field] != prior.get(field) for field in _COORDINATES)
            or any(prior.get(field) != event[field] for field in ('org', 'project', 'source', 'deliverable', 'question'))
            or prior['sequence'] >= event['sequence'] or prior['reference'] == event['reference']
            or prior.get('attempt', {}).get('generation') != server._generation(binding)
            or not _matches_claim(prior, _event_key(binding, prior), claim)
            or _has_conflict(board, binding, prior)
            or not _bound_receipt(board, binding, prior, 'not_sent')):
        return False
    if not _terminal(board, binding, event, 'not_sent', 'policy'):
        return False
    record = _record(board, binding, event)
    record['blocked_item'] = event['deliverable']
    record['generation'] = server._generation(binding)
    if observation is not None:
        observation['resolution'] = 'prior_not_sent'
    return True


def _reserve(directory, board_path, admission, board, authorized, prior_proof):
    event, binding, key = admission.event, admission.binding, admission.key
    existing = _record(board, binding, event)
    if existing and existing.get('claim'):
        return None
    conflict = _has_conflict(board, binding, event)
    attempt = (existing or {}).get('attempt')
    if event.get('reconcileOnly') is True or not authorized:
        if attempt and not conflict:
            _terminal(board, binding, event, 'unconfirmed')
        return None
    fence = binding.get('erasure_fence', ())
    if any(cleanup_coordinate(event['deliverable'], question) in fence for question in (None, event['question'])):
        return None
    item, question = _question(board, event)
    if attempt:
        if conflict:
            _review_offer(board, binding, event, item)
            return None
        try:
            if not question or not _bound_receipt(board, binding, existing, 'pending', event=event):
                raise ValueError('original Decision is unavailable')
            admission.verify(board, item, question)
            if (attempt['mode'] != 'durable' or not admission.request['durable']
                    or admission.request['daemon'] != attempt['daemon']
                    or attempt['generation'] != server._generation(binding)):
                raise ValueError('original attempt cannot be replayed')
        except (ValueError, OSError):
            if not _terminal(board, binding, event, 'unconfirmed'):
                _review_offer(board, binding, event, item)
            return None
        return _reservation(attempt, replay=True)

    old_id = server._fingerprint(['work-board-answer', binding['origin'], board_path.stem,
                                  event['source'], event['sequence']])
    if (any((directory / (old_id + suffix)).exists() for suffix in ('.attempt', '.durable-attempt'))
            or _receipt(item, old_id) or _receipt(item, key)):
        _observe_conflict(board, binding, event, None, 'unconfirmed')
        board['_relay_observations'][key]['legacy_evidence'] = True
        _review_offer(board, binding, event, item)
        return None
    if _record_distinct_non_send(board, admission, prior_proof):
        return None
    if conflict:
        _review_offer(board, binding, event, item)
        return None
    if not question or question.get('resolution') or item.get('status') == 'done':
        _terminal(board, binding, event, 'not_sent', 'local_closed')
        return None
    if event['retryOf'] is not None:
        try:
            return _retry(admission, board, item, question)
        except (KeyError, OSError, TypeError, ValueError):
            _terminal(board, binding, event, 'not_sent', 'policy')
            return None
    if question.get('answer'):
        answer = question['answer']
        if answer.get('source', {}).get('channel') == 'work-board-server':
            # An old, unbound recording cannot establish whether a send ran.
            _observe_conflict(board, binding, event, None, 'unconfirmed')
            _review_offer(board, binding, event, item)
        else:
            _terminal(board, binding, event, 'not_sent', 'local_answer')
        return None
    if not isinstance(admission.request.get('plan'), dict):
        _terminal(board, binding, event, 'not_sent', 'recipient')
        return None
    return 'record'


def _review_offer(board, binding, event, item):
    observation = board.get('_relay_observations', {}).get(_event_key(binding, event))
    if item and observation and not observation.get('review_reported'):
        store.record_activity(item, 'Work Board Decision delivery needs review.', store.iso(store.now()), None)
        observation['review_reported'] = True


def _retry(admission, board, item, question):
    event = admission.event
    prior = next((row for row in board.get('_relay_receipts', {}).values()
                  if all(row.get(field) == event[field] for field in ('source', 'org', 'project'))
                  and row['sequence'] == event['retryOf']), None)
    if (not prior or prior.get('claim', {}).get('outcome') != 'unconfirmed' or not prior.get('attempt')
            or prior['attempt'].get('generation') != server._generation(admission.binding)
            or _has_conflict(board, admission.binding, prior['event'])):
        raise ValueError('retry has no bound uncertain attempt')
    old = prior['event']
    if not _same_decision(old, event) or not _matches_claim(prior, _event_key(admission.binding, old), prior['claim']):
        raise ValueError('retry changes the original Decision')
    admission.verify(board, item, question)
    original_id = prior['original']
    answer = _original_answer(question, event, original_id)
    previous = _bound_receipt(board, admission.binding, prior, 'unconfirmed')
    recipient = prior['attempt']['recipient']
    if not answer or not previous:
        raise ValueError('retry changes the original recipient or message')
    receipt = {**previous, 'id': admission.key, 'retry_of': previous['id'], 'recipients': [recipient.copy()]}
    item['delivery_receipts'].append(receipt)
    admission.record(board, receipt, answer, original_id)
    return _reservation(admission.attempt)


def _reservation(attempt, replay=False):
    return {'reserved': True, 'attempt': attempt['attempt'], 'recipient': attempt['recipient'],
            'messageId': attempt['messageId'], 'replay': replay}


def _initial(admission, directory, root, common, repo):
    from . import board
    event, request = admission.event, admission.request
    if has_contact_details([request['plan'].get('message'), request['plan'].get('title')]):
        raise ValueError('delivery message contains contact details')
    args = board.parse_cli(['answer', event['deliverable'], event['question'], '--payload-stdin',
                            '--repository-key', repo['repository_key'], '--if-updated-at', request['revision'], '--json'])
    args.viewer = repo['project_owner']
    board.load_plugin_payload(args, {
        'delivery_plan': [request['plan']], 'by': repo['project_owner'],
        'text': event['text'], **({'other': True} if event['other'] else {}),
        **({'note': event['note']} if event['note'] else {}),
        'remote': _remote(event, admission.key),
    })
    board.mutate(args, directory, root, common, repo, relay=admission)
    return _reservation(admission.attempt)


def _authorization(directory, binding, event):
    if event.get('reconcileOnly') is True:
        return False
    status, content = server._response(directory, binding, 'POST',
        f"{server._event_target(binding)}/{event['sequence']}/authorize", {'receiptVersion': 1})
    if status != 200 or len(content) > server._LIMIT:
        raise ValueError('could not check Decision authorization')
    permit = json.loads(content)
    if permit == {'authorized': False}:
        return False
    expected = {'authorized': True, 'event': _selected(event, _EVENT), 'binding': event['binding']}
    if _encode(permit) != _encode(expected):
        raise ValueError('server authorization does not match the offered Decision')
    return True


@contextmanager
def _binding(directory, root, common, key):
    with server._binding_state(directory, root, common, key, create=False) as link_directory:
        if link_directory is None:
            raise ValueError('this Work Board is not linked')
        path = link_directory / (key + '.json')
        yield link_directory, path, server._load(path)


def cleanup_coordinate(deliverable, question):
    return server._fingerprint([deliverable, question])


def sender_lease(key, source, reference):
    return server._fingerprint([key, source, reference]) + '.sender'


def with_lease(args, board_directory, root, common, key):
    if (not isinstance(args.source, str) or not server._SOURCE.fullmatch(args.source)
            or not _hex(args.reference, _REFERENCE) or not _integer(args.sequence, 1)):
        raise ValueError('invalid relay event reference')
    directory = board_directory.parent / 'board-server'
    store.ensure_private(directory.lstat(), 0o700, server.stat.S_ISDIR)
    lease = sender_lease(key, args.source, args.reference)
    if args.operation == 'ack':
        with server._lock(directory, lease), _binding(board_directory, root, common, key) as (state, path, binding):
            server._event_action(args, state, path, binding)
        return
    _session(args, board_directory, root, common, key, directory, lease)


def _session(args, board_directory, root, common, key, directory, lease):
    request = _line()
    if (not request or request.keys() != {'event', 'durable', 'daemon', 'plan', 'revision'}
            or type(request['durable']) is not bool
            or (request['plan'] is not None and not isinstance(request['revision'], str))
            or not isinstance(request['daemon'], str) or not 1 <= len(request['daemon']) <= 256):
        raise ValueError('invalid relay session request')
    event = request['event']
    _, _, repo = store.context(Path.cwd())
    with server._lock(directory, lease):
        with _binding(board_directory, root, common, key) as (state, path, binding):
            server._check_event_link(args, binding)
            cursor = binding.get('answer_cursor', 0)
            validate_offer(binding, event, cursor)
            if args.reference != event['reference'] or args.sequence != event['sequence']:
                raise ValueError('relay event changed')
            admission = Admission(binding, event, request)
            authorized = _authorization(state, binding, event)
            prior_proof = None
            if authorized:
                snapshot = store.read_board(board_directory, key) or {'items': {}}
                prior_proof = _prior_proof(state, snapshot, binding, event, cursor)
            with store.transaction(board_directory, repo, root, common, preserve_repository=True) as board:
                server._check_event_link(args, server._load(path))
                reserved = _reserve(state, path, admission, board, authorized, prior_proof)
            if reserved == 'record':
                try:
                    reserved = _initial(admission, board_directory, root, common, repo)
                except (OSError, ValueError):
                    with store.transaction(board_directory, repo, root, common, preserve_repository=True) as board:
                        saved = _record(board, binding, event)
                        if saved and saved.get('attempt'):
                            if (saved['attempt'] == admission.attempt
                                    and _bound_receipt(board, binding, saved, 'pending', event=event)):
                                reserved = _reservation(admission.attempt)
                            else:
                                _observe_conflict(board, binding, event, saved['attempt'].get('attempt'), 'unconfirmed')
                                reserved = None
                        else:
                            item, question = _question(board, event)
                            reason = ('local_closed' if not question or question.get('resolution') or item.get('status') == 'done'
                                      else 'local_answer' if question.get('answer') and not question['answer'].get('source')
                                      else 'policy')
                            _terminal(board, binding, event, 'not_sent', reason)
                            reserved = None
            attempt_snapshot = None
            if reserved:
                snapshot = store.read_board(board_directory, key)
                attempt_snapshot = _record(snapshot, binding, event)
        _emit(reserved or {'reserved': False})
        if not reserved:
            return

        result = _line()
        if result is None:
            return
        if (result.keys() != {'attempt', 'outcome'} or result['attempt'] != reserved['attempt']
                or result['outcome'] not in ('accepted', 'not_sent', 'unconfirmed')):
            raise ValueError('delivery result does not match the reserved attempt')
        outcome = result['outcome']
        if reserved['replay'] and outcome == 'not_sent':
            outcome = 'unconfirmed'
        if result['outcome'] == 'unconfirmed' and reserved['messageId']:
            # The stored attempt survives a transport failure and can replay under fresh authority.
            _emit({'terminal': False})
            return
        with _binding(board_directory, root, common, key), \
                store.transaction(board_directory, repo, root, common, preserve_repository=True) as board:
            record = _record(board, binding, event)
            if (not record or record != attempt_snapshot or record.get('claim')
                    or record.get('attempt', {}).get('attempt') != result['attempt']
                    or _has_conflict(board, binding, event)):
                _observe_conflict(board, binding, event, result['attempt'], outcome)
                terminal = False
            else:
                terminal = _terminal(board, binding, event, outcome, 'recipient' if outcome == 'not_sent' else None)
        _emit({'terminal': terminal})


@contextmanager
def _status_board(state):
    root, common, repo = store.context(Path.cwd())
    with store.transaction(state.parent / 'board', repo, root, common, preserve_repository=True) as board:
        yield board


def _ready_status(record, binding, cursor):
    proof = record.get('committed_proof')
    if (not record.get('blocked_item') or not proof or record.get('generation') != server._generation(binding)
            or any(record.get(field) != binding[field] for field in ('org', 'project', 'source'))
            or record['sequence'] > cursor):
        return False
    try:
        _validate_proof(record, proof)
        claim = record['claim']
        return (proof['claim'] == claim and claim.get('reason') == 'policy'
                and _matches_claim(record, _event_key(binding, record), claim))
    except (KeyError, TypeError, ValueError):
        return False


def finalize_status(state, path, binding, cursor):
    snapshot = store.read_board(state.parent / 'board', path.stem) or {}
    if not any(_ready_status(record, binding, cursor) and not record.get('status_reported')
               for record in snapshot.get('_relay_receipts', {}).values()):
        return
    with _status_board(state) as board:
        for record in board.get('_relay_receipts', {}).values():
            if not _ready_status(record, binding, cursor) or record.get('status_reported'):
                continue
            item = board['items'].get(record['blocked_item'])
            if item:
                store.record_activity(item, 'A second Work Board Decision was blocked because this question already had an answer.',
                                      store.iso(store.now()), None)
            record['status_reported'] = True


def acknowledge(args, state, path, binding, cursor, *, emit=True):
    if args.sequence <= cursor:
        finalize_status(state, path, binding, cursor)
        board = store.read_board(state.parent / 'board', path.stem) or {}
        record = _record(board, binding, {'reference': args.reference}) or {}
        if _ready_status(record, binding, cursor) and record['sequence'] == args.sequence:
            if emit:
                _emit({'cursor': cursor})
            return record['committed_proof']
        raise ValueError('answer link cursor already advanced')
    events = server._read_event(state, binding, cursor)
    if not events:
        raise ValueError('missing ordered server event')
    event = events[0]
    validate_offer(binding, event, cursor)
    if (event['reference'], event['sequence']) != (args.reference, args.sequence):
        raise ValueError('acknowledgement does not match the next event')
    board = store.read_board(state.parent / 'board', path.stem) or {}
    local = _record(board, binding, event)
    claim = (local or {}).get('claim')
    proof = event.get('proof')
    if proof:
        # A committed server proof is recovered in order even when the local receipt was lost later.
        if ((claim and proof['claim'] != claim) or (local and proof['claim']['kind'] == 'local'
                                                     and local['binding'] != proof['claim']['binding'])):
            raise ValueError('server proof does not match the terminal receipt')
        claim = proof['claim']
    elif _has_conflict(board, binding, event):
        raise ValueError('local relay receipt conflicts with the observed delivery')
    elif claim and (any(local.get(field) != event[field] for field in _COORDINATES)
                  or event.get('binding', local['binding']) != local['binding']
                  or not _matches_claim(local, _event_key(binding, event), claim)
                  or (local.get('attempt') and not _bound_receipt(board, binding, local, claim['outcome'],
                      event=event if event.get('reconcileOnly') is not True else None))
                or (claim.get('outcome') in ('accepted', 'unconfirmed') and not local.get('attempt'))):
        raise ValueError('terminal receipt does not match the stored event or attempt')
    if not claim:
        if local or event.get('reconcileOnly') is not True:
            raise ValueError('answer acknowledgement requires a terminal receipt')
        claim = {'kind': 'server', 'reference': event['reference'], 'status': event['status']}
    if not proof:
        status, content = server._response(state, binding, 'PUT', f"{server._event_target(binding)}/{args.sequence}",
                                           {'receiptVersion': 1, 'claim': claim})
        if status != 200 or len(content) > server._LIMIT:
            raise ValueError('answer acknowledgement was refused')
        proof = json.loads(content)
    _validate_proof(event, proof)
    if proof['claim'] != claim:
        raise ValueError('server proof does not match the terminal receipt')
    if server._load(path) != binding or binding.get('answer_cursor', 0) != cursor:
        raise ValueError('answer link changed before advancing the cursor')
    if local and local.get('blocked_item'):
        with _status_board(state) as board:
            saved = _record(board, binding, event)
            if saved != local or saved.get('generation') != server._generation(binding):
                raise ValueError('relay status changed before advancing the cursor')
            saved['committed_proof'] = proof
    binding['answer_cursor'] = args.sequence
    server._save(path, binding)
    if local and local.get('blocked_item'):
        finalize_status(state, path, binding, args.sequence)
    if emit:
        _emit({'cursor': args.sequence})
    return proof
