"""Validate the provenance of a relayed Work Board answer under the board lock."""
import hashlib
import json
import math
import re

_FINGERPRINT = re.compile(r'[a-f0-9]{64}\Z')

class FeedbackWithdrawn(ValueError):
    pass


def original_receipt_id(receipt, receipts):
    by_id = {row['id']: row for row in receipts}
    visited = {receipt['id']}
    routed = receipt.get('routing_version') == 2
    while previous := receipt.get('retry_of'):
        if previous in visited or previous not in by_id:
            raise ValueError('invalid delivery retry history')
        visited.add(previous)
        parent = by_id[previous]
        if routed and (any(receipt.get(key) != parent.get(key) for key in _DECISION_RECEIPT_FIELDS)
                       or not any(row['status'] == 'unconfirmed' for row in parent['recipients'])):
            raise ValueError('invalid delivery retry history')
        receipt = parent
    return receipt['id']


def _person(identity):
    if isinstance(identity, dict) and identity.get('kind') == 'person':
        return identity.get('id')
    return None


def version(question, routed=False):
    detail = question.get('choice_details') or []
    parts = [question.get(key) for key in
             ('id', 'global_id', 'asked_by', 'asked_at', 'text', 'choices', 'free_text_allowed')]
    parts.append([isinstance(choice, dict) and choice.get('requires_note') is True for choice in detail])
    if routed:
        parts.extend((question.get('intent', 'decision'), _person(question.get('requester_identity')),
                      _person(question.get('decision_recipient_identity')), question.get('decision_authority')))
    payload = json.dumps(parts, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def validate(value):
    required = {'event', 'source', 'actor', 'version'}
    routed = {'source_person', 'authority', 'consent_revision', 'displayed_version'}
    if not isinstance(value, dict) or set(value) not in (required, required | routed):
        raise ValueError('invalid server answer provenance')
    from .board_server import _SOURCE
    if (not all(isinstance(value[field], str) for field in required)
            or not _FINGERPRINT.fullmatch(value['event']) or not _FINGERPRINT.fullmatch(value['version'])
            or not _SOURCE.fullmatch(value['source'])
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', value['actor'])):
        raise ValueError('invalid server answer provenance')
    if 'source_person' in value and (
            not isinstance(value['source_person'], str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', value['source_person'])
            or not isinstance(value['displayed_version'], str)
            or not _FINGERPRINT.fullmatch(value['displayed_version'])
            or value['authority'] not in ('project_owner', 'source_holder')
            or type(value['consent_revision']) is not int or value['consent_revision'] < 0):
        raise ValueError('invalid server Decision authority')
    return value


def decision_receipt(remote, question_id):
    return {'kind': 'answer', 'routing_version': 2, 'intent': 'decision', 'question_id': question_id,
            'authority_person': remote['actor'], 'authority_kind': remote['authority'],
            'source_person': remote['source_person'], 'consent_revision': remote['consent_revision'],
            'question_version': remote['version'], 'displayed_version': remote['displayed_version']}


_DECISION_RECEIPT_FIELDS = (
    'kind', 'routing_version', 'intent', 'question_id', 'authority_person', 'authority_kind', 'source_person',
    'consent_revision', 'question_version', 'displayed_version',
)


def matching_receipt(receipt, remote, question_id, receipts, previous=None):
    return (receipt['id'] == remote['event'] and receipt.get('retry_of') == previous
            and all(receipt.get(key) == value for key, value in decision_receipt(remote, question_id).items())
            and len(receipt['recipients']) == 1
            and valid_lineage(receipt, receipts))


def valid_lineage(receipt, receipts):
    try:
        original_receipt_id(receipt, receipts)
    except ValueError:
        return False
    return True


def verify_display(remote, binding, board, item, question):
    from .board_server_mockup import collect, mode_for
    from .board_question_context import current
    hashes = []
    mode = mode_for(binding)
    if mode in ('static', 'interactive'):
        published = {ref['input_hash']: ref['hash'] for ref in binding.get('mockup_refs', ())
                     if ref['deliverable'] == item['deliverable'] and ref['question'] == question['id']}
        try:
            _, local = collect(board, mode, deliverable=item['deliverable'], question=question['id'])
        except (OSError, ValueError):
            raise ValueError('server Decision displayed evidence changed') from None
        if {ref['input_hash'] for ref in local} != published.keys():
            raise ValueError('server Decision displayed evidence changed')
        hashes = sorted(set(published.values()))
    wait = item.get('owner_wait') or {}
    linked_review = bool(wait.get('question_id') == question['id'] and wait.get('design_url')
                         and wait.get('design_workspace'))
    # Match the server's normalized JSON for the complete displayed snapshot.
    parts = [version(question, routed=True), question.get('headline'), question.get('choice_details'),
             question.get('preview'), hashes, linked_review, question['context'] if current(question) else None]
    payload = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if hashlib.sha256(payload.encode('utf-8')).hexdigest() != remote['displayed_version']:
        raise ValueError('server Decision displayed evidence changed')


def verify_pending_receipt(remote, binding, board, item, receipt, receipts):
    question = next((row for row in item.get('questions', ()) if row['id'] == receipt['question_id']), None)
    answer = question.get('answer') if question else None
    source = {'channel': 'work-board-server', 'message_ref': original_receipt_id(receipt, receipts)}
    if (not question or question.get('resolution') or question.get('withdrawal') or question.get('approval_subject') or not answer
            or answer.get('source') != source or answer.get('recorded_by') != {'kind': 'agent', 'id': remote['source']}
            or answer.get('answered_by') != {'kind': 'person', 'id': remote['actor']}
            or version(question, routed=True) != remote['version']):
        raise ValueError('server Decision delivery no longer matches the recorded question')
    verify_decision(remote, question, receipt['recipients'])
    verify_display(remote, binding, board, item, question)


def authorize(remote, directory, repository_key):
    from .board_server import _load
    binding = _load(directory.parent / 'board-server' / (repository_key + '.json'))
    if (not binding or binding['source'] != remote['source']
            or binding.get('server_person') != remote.get('source_person', remote['actor'])
            or (binding.get('routing_version') == 2 and 'source_person' not in remote)):
        raise ValueError('server answer identity or source does not match the local link')
    return binding


def verify_decision(remote, question, plan):
    if 'source_person' not in remote:
        return
    expected = _person(question.get('decision_recipient_identity'))
    authority = question.get('decision_authority', 'project_owner')
    if expected is None and 'intent' not in question and 'decision_recipient_identity' not in question:
        expected = remote['source_person']
    if (question.get('intent') == 'input' or expected != remote['actor'] or authority != remote['authority']
            or (authority == 'source_holder' and remote['source_person'] != expected)
            or not plan or len(plan) != 1 or plan[0]['agentId'] != question.get('asked_by')):
        raise ValueError('the server Decision does not match this question’s approved route')


def feedback(value):
    if not isinstance(value, dict) or set(value) != {'comment', 'pins'}:
        raise ValueError('invalid server mock-up feedback')
    comment, pins = value['comment'], value['pins']
    if (not isinstance(comment, str) or not comment.strip() or len(comment) > 4000 or '\0' in comment
            or not isinstance(pins, list) or len(pins) > 10):
        raise ValueError('invalid server mock-up feedback')
    for pin in pins:
        if (not isinstance(pin, dict) or not {'kind', 'attachment_hash', 'x', 'y'} <= set(pin)
                or not isinstance(pin['attachment_hash'], str)
                or not _FINGERPRINT.fullmatch(pin['attachment_hash'])
                or any(type(pin[axis]) not in (int, float) or not 0 <= pin[axis] <= 1 or not math.isfinite(pin[axis])
                       for axis in ('x', 'y'))):
            raise ValueError('invalid server mock-up pin')
        extras = set(pin) - {'kind', 'attachment_hash', 'x', 'y'}
        if pin['kind'] == 'raster' and not extras:
            continue
        if (pin['kind'] != 'html' or not {'screen', 'viewport_width', 'viewport_height'} <= extras
                or extras - {'screen', 'viewport_width', 'viewport_height', 'element_path'}
                or not isinstance(pin['screen'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', pin['screen'])
                or any(type(pin[field]) is not int or not 1 <= pin[field] <= 8192
                       for field in ('viewport_width', 'viewport_height'))
                or ('element_path' in pin and (not isinstance(pin['element_path'], str)
                                                or not 1 <= len(pin['element_path']) <= 512))):
            raise ValueError('invalid server HTML mock-up pin')
    return value


def authorize_feedback(binding, board, deliverable, question, pins):
    from .board_server_mockup import collect, mode_for
    try:
        _, current = collect(board, mode_for(binding), deliverable=deliverable, question=question)
    except (OSError, ValueError):
        raise FeedbackWithdrawn('server feedback targets a mock-up that is no longer available') from None
    original = {ref['input_hash'] for ref in current}
    published = {ref['hash'] for ref in binding.get('mockup_refs', ())
                 if ref['deliverable'] == deliverable and ref['question'] == question and ref['input_hash'] in original}
    if not published or any(pin['attachment_hash'] not in published for pin in pins):
        raise FeedbackWithdrawn('server feedback targets a mock-up that is no longer attached')


def provenance(remote, question):
    if version(question, routed='source_person' in remote) != remote['version']:
        raise ValueError('server answer targets an older question')
    return {
        'answered_by': {'kind': 'person', 'id': remote['actor']},
        'recorded_by': {'kind': 'agent', 'id': remote['source']},
        'source': {'channel': 'work-board-server', 'message_ref': remote['event']},
    }
