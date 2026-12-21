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
    visited = set()
    while previous := receipt.get('retry_of'):
        if previous in visited or previous not in by_id:
            raise ValueError('invalid delivery retry history')
        visited.add(previous)
        receipt = by_id[previous]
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
    routed = {'source_person', 'authority', 'consent_revision'}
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
            or value['authority'] not in ('project_owner', 'source_holder')
            or type(value['consent_revision']) is not int or value['consent_revision'] < 0):
        raise ValueError('invalid server Decision authority')
    return value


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


def provenance(remote, question, host):
    if version(question, routed='source_person' in remote) != remote['version']:
        raise ValueError('server answer targets an older question')
    return {
        'answered_by': {'kind': 'person', 'id': remote['actor']},
        'recorded_by': {'kind': 'agent', 'id': remote['source'], 'host': host},
        'source': {'channel': 'work-board-server', 'message_ref': remote['event']},
    }
