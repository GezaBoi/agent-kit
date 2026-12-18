"""Validate the provenance of a relayed Work Board answer under the board lock."""
import hashlib
import json
import re

_FINGERPRINT = re.compile(r'[a-f0-9]{64}\Z')


def version(question):
    detail = question.get('choice_details') or []
    parts = [question.get(key) for key in
             ('id', 'global_id', 'asked_by', 'asked_at', 'text', 'choices', 'free_text_allowed')]
    parts.append([isinstance(choice, dict) and choice.get('requires_note') is True for choice in detail])
    payload = json.dumps(parts, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def validate(value):
    if not isinstance(value, dict) or set(value) != {'event', 'source', 'actor', 'version'}:
        raise ValueError('invalid server answer provenance')
    from .board_server import _SOURCE
    if (not all(isinstance(field, str) for field in value.values())
            or not _FINGERPRINT.fullmatch(value['event']) or not _FINGERPRINT.fullmatch(value['version'])
            or not _SOURCE.fullmatch(value['source'])
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', value['actor'])):
        raise ValueError('invalid server answer provenance')
    return value


def authorize(remote, directory, repository_key):
    from .board_server import _load
    binding = _load(directory.parent / 'board-server' / (repository_key + '.json'))
    if (not binding or binding['source'] != remote['source']
            or binding.get('server_person') != remote['actor']):
        raise ValueError('server answer identity or source is not linked to the local owner')


def provenance(remote, question):
    if version(question) != remote['version']:
        raise ValueError('server answer targets an older question')
    return {
        'answered_by': {'kind': 'person', 'id': remote['actor']},
        'recorded_by': {'kind': 'agent', 'id': remote['source']},
        'source': {'channel': 'work-board-server', 'message_ref': remote['event']},
    }
