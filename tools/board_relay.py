"""Private Work Board relay sessions and ordered receipt acknowledgements."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sys
from uuid import uuid4

from .board_contact import has_contact_details
from . import board_server as server, board_server_answer, board_server_mockup, board_store as store

_REFERENCE = re.compile(r'[a-f0-9]{32}\Z')
_EVENT = {
    'org', 'project', 'source', 'sequence', 'reference', 'deliverable', 'question', 'questionVersion',
    'displayVersion', 'actor', 'text', 'note', 'other', 'routingVersion', 'intent', 'authorityPerson',
    'authorityKind', 'sourcePerson', 'consentRevision', 'retryOf',
}
_COORDINATES = {'org', 'project', 'source', 'sequence', 'reference'}
_TERMINAL = {'delivered', 'uncertain', 'withdrawn', 'blocked', 'answered_locally', 'review_required'}
_FRAME_LIMIT = 64 * 1024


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


class Admission:
    def __init__(self, binding, event, request):
        self.binding = binding
        self.event = event
        self.request = request
        self.key = _event_key(binding, event)
        self.attempt = None

    def verify(self, board, item, question):
        if (question.get('resolution') or item.get('status') == 'done' or item.get('superseded')
                or question.get('outside_wait') or (question.get('agent_check') or {}).get('state') == 'checking'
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
        return
    if attempt := record.get('attempt'):
        item = board['items'].get(record['deliverable'])
        receipt = _receipt(item, key)
        if receipt and receipt['recipients'] == [attempt['recipient']]:
            receipt['recipients'][0]['status'] = outcome
    claim = {'kind': 'local', 'reference': event['reference'], 'binding': record['binding'], 'outcome': outcome,
             'receipt': server._fingerprint([key, record.get('attempt'), record.get('original'), outcome, reason])}
    if reason is not None:
        claim['reason'] = reason
    record['claim'] = claim


def _reserve(directory, board_path, admission, board, authorized):
    event, binding, key = admission.event, admission.binding, admission.key
    existing = _record(board, binding, event)
    if existing and existing.get('claim'):
        return None
    attempt = (existing or {}).get('attempt')
    if event.get('reconcileOnly') is True or not authorized:
        if attempt:
            _terminal(board, binding, event, 'unconfirmed')
        return None
    item, question = _question(board, event)
    if attempt:
        try:
            if not question or existing['event'] != _selected(event, _EVENT):
                raise ValueError('original Decision is unavailable')
            admission.verify(board, item, question)
            original = _original_answer(question, event, existing['original'])
            saved, first = _receipt(item, key), _receipt(item, existing['original'])
            recipient = attempt['recipient']
            if (not original or server._fingerprint(original) != existing['answer'] or not saved or not first
                    or saved.get('question_id') != question['id'] or first.get('question_id') != question['id']
                    or saved['recipients'] != [recipient] or recipient['agentId'] != question.get('asked_by')
                    or len(first['recipients']) != 1
                    or any(first['recipients'][0].get(field) != recipient[field]
                           for field in ('agentId', 'workspaceId', 'message'))):
                raise ValueError('original recipient or answer changed')
            if (attempt['mode'] != 'durable' or not admission.request['durable']
                    or admission.request['daemon'] != attempt['daemon'] or not attempt.get('messageId')):
                raise ValueError('original attempt cannot be replayed')
        except (ValueError, OSError):
            _terminal(board, binding, event, 'unconfirmed')
            return None
        return _reservation(attempt, replay=True)

    old_id = server._fingerprint(['work-board-answer', binding['origin'], board_path.stem,
                                  event['source'], event['sequence']])
    if (any((directory / (old_id + suffix)).exists() for suffix in ('.attempt', '.durable-attempt'))
            or _receipt(item, old_id)):
        _terminal(board, binding, event, 'unconfirmed')
        return None
    if not question or question.get('resolution') or item.get('status') == 'done':
        _terminal(board, binding, event, 'not_sent', 'local_closed')
        return None
    if event['retryOf'] is not None:
        try:
            return _retry(admission, board, item, question)
        except (OSError, ValueError):
            _terminal(board, binding, event, 'not_sent', 'policy')
            return None
    if question.get('answer'):
        answer = question['answer']
        if answer.get('source', {}).get('channel') == 'work-board-server':
            # An old, unbound recording cannot establish whether a send ran.
            _terminal(board, binding, event, 'unconfirmed')
        else:
            _terminal(board, binding, event, 'not_sent', 'local_answer')
        return None
    if not isinstance(admission.request.get('plan'), dict):
        _terminal(board, binding, event, 'not_sent', 'recipient')
        return None
    return 'record'


def _retry(admission, board, item, question):
    event = admission.event
    prior = next((row for row in board.get('_relay_receipts', {}).values()
                  if all(row.get(field) == event[field] for field in ('source', 'org', 'project'))
                  and row['sequence'] == event['retryOf']), None)
    if not prior or prior.get('claim', {}).get('outcome') != 'unconfirmed' or not prior.get('attempt'):
        raise ValueError('retry has no bound uncertain attempt')
    old = prior['event']
    fields = _EVENT - {'sequence', 'reference', 'retryOf'}
    if _selected(old, fields) != _selected(event, fields):
        raise ValueError('retry changes the original Decision')
    admission.verify(board, item, question)
    original_id = prior['original']
    answer = _original_answer(question, event, original_id)
    first = _receipt(item, original_id)
    previous = _receipt(item, _event_key(admission.binding, old))
    recipient = prior['attempt']['recipient']
    expected = {**recipient, 'status': 'unconfirmed'}
    if (not answer or server._fingerprint(answer) != prior['answer'] or not previous or not first
            or previous.get('question_id') != question['id'] or first.get('question_id') != question['id']
            or previous['recipients'] != [expected] or len(first['recipients']) != 1
            or recipient['agentId'] != question.get('asked_by')
            or any(first['recipients'][0].get(field) != recipient[field]
                   for field in ('agentId', 'workspaceId', 'message'))):
        raise ValueError('retry changes the original recipient or message')
    receipt = {**first, 'id': admission.key, 'retry_of': previous['id'], 'recipients': [recipient.copy()]}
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


def with_lease(args, board_directory, root, common, key):
    if (not isinstance(args.source, str) or not server._SOURCE.fullmatch(args.source)
            or not _hex(args.reference, _REFERENCE) or not _integer(args.sequence, 1)):
        raise ValueError('invalid relay event reference')
    directory = board_directory.parent / 'board-server'
    store.ensure_private(directory.lstat(), 0o700, server.stat.S_ISDIR)
    lease = server._fingerprint([key, args.source, args.reference]) + '.sender'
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
            with store.transaction(board_directory, repo, root, common, preserve_repository=True) as board:
                reserved = _reserve(state, path, admission, board, authorized)
            if reserved == 'record':
                try:
                    reserved = _initial(admission, board_directory, root, common, repo)
                except (OSError, ValueError):
                    with store.transaction(board_directory, repo, root, common, preserve_repository=True) as board:
                        saved = _record(board, binding, event)
                        if saved and saved.get('attempt'):
                            reserved = _reservation(saved['attempt'])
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
                    or record.get('attempt', {}).get('attempt') != result['attempt']):
                raise ValueError('delivery attempt changed before terminal write')
            _terminal(board, binding, event, outcome, 'recipient' if outcome == 'not_sent' else None)
        _emit({'terminal': True})


def acknowledge(args, state, path, binding, cursor):
    if args.sequence <= cursor:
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
    if claim and (event.get('binding', local['binding']) != local['binding']
                  or claim.get('receipt') != server._fingerprint([
                      _event_key(binding, event), local.get('attempt'), local.get('original'),
                      claim.get('outcome'), claim.get('reason'),
                  ])
                  or (claim.get('outcome') == 'accepted' and not local.get('attempt'))):
        raise ValueError('terminal receipt does not match the stored event or attempt')
    proof = event.get('proof')
    if not claim:
        if local or event.get('reconcileOnly') is not True:
            raise ValueError('answer acknowledgement requires a terminal receipt')
        claim = proof['claim'] if proof else {'kind': 'server', 'reference': event['reference'], 'status': event['status']}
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
    binding['answer_cursor'] = args.sequence
    server._save(path, binding)
    _emit({'cursor': args.sequence})
