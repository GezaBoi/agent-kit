"""Owner-invoked Work Board erasure cleanup."""

from contextlib import ExitStack
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
from uuid import uuid4

from . import board_export, board_relay as relay, board_server as server, board_store as store

_MEDIA = 'application/vnd.agent-kit.erasure-check+json'
_REDACTED = 'deleted person'
_TEXT_FIELDS = {
    'answered_by', 'approved_by', 'body', 'by', 'comment', 'completed_by', 'description',
    'flagged_by', 'for', 'goal', 'headline', 'label', 'message', 'name', 'next', 'note', 'owner', 'person',
    'project_owner', 'raw', 'reason', 'recorded_by', 'review', 'summary', 'text', 'title',
}
_TEXT_LISTS = {'choices', 'owner_aliases'}
_ROOTS = {'items', 'goals', 'repository', 'ext'}
_ACTOR_LABELS = {'answered_by', 'approved_by', 'by', 'completed_by', 'flagged_by', 'for', 'owner',
                 'person', 'project_owner', 'recorded_by'}
_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I | re.ASCII)
_QUESTION_PROOF_FIELDS = {'answer', 'choice_details', 'choices', 'context', 'headline', 'preview', 'text'}


def _export_input(board, binding):
    export = board_export.snapshot(board)
    _, current = server._mockups(binding, export)
    return {'board': export, 'machine': binding['machine'], 'evidence': {
        'current': current, 'published': binding.get('mockup_refs', []),
    }}


def _expected(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _request(directory, binding, snapshot):
    nonce = uuid4().hex
    generation = server._generation(binding)
    body = _expected({**snapshot, 'nonce': nonce, 'generation': generation, 'version': 1,
                      'revision': binding['revision']})
    if len(body) > server._LIMIT:
        raise ValueError('Work Board cleanup export exceeds the server limit')
    status, content = server._response(directory, binding, 'POST', server._mirror_path(binding) + '/erasure-check',
                                       body, content_type=_MEDIA)
    if status != 200 or len(content) > server._LIMIT:
        raise ValueError('server could not complete the Work Board cleanup check')
    pin = {key: binding[key] for key in ('org', 'project', 'source')}
    pin.update(version=1, nonce=nonce, generation=generation, contentRevision=hashlib.sha256(body).hexdigest())
    try:
        plan = json.loads(content)
        if (not isinstance(plan, dict) or type(plan.get('version')) is not int
                or plan.keys() != pin.keys() | {'positions', 'machine', 'erasureRevision'}
                or any(plan[key] != value for key, value in pin.items())
                or type(plan['machine']) is not bool or not relay._integer(plan['erasureRevision'])
                or plan['erasureRevision'] < binding.get('erasure_revision', 0)
                or not isinstance(plan['positions'], list) or len(plan['positions']) > 4096):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError('server returned an unsupported or stale Work Board cleanup plan') from None
    return plan


def _field(board, position, order):
    if not isinstance(position, list) or not 2 <= len(position) <= 64:
        raise ValueError('unsupported Work Board cleanup position')
    value = board
    path = []
    for index in position:
        parent = value
        if type(index) is not int or index < 0 or not isinstance(parent, (list, dict)) or index >= len(parent):
            raise ValueError('unsupported Work Board cleanup position')
        # Match ECMAScript's lexical sort of UTF-16 code units.
        key = index
        if isinstance(parent, dict):
            if id(parent) not in order:
                order[id(parent)] = sorted(parent, key=lambda item: item.encode('utf-16-be', 'surrogatepass'))
            key = order[id(parent)][index]
        path.append(key)
        value = parent[key]
    return tuple(path), parent, key, value


@cache
def _definitions():
    schema = Path(__file__).resolve().parents[1] / 'schemas' / 'work-board.schema.json'
    return json.loads(schema.read_text(encoding='utf-8'))['$defs']


def _shapes(shape):
    if not shape:
        return
    if '$ref' in shape:
        yield from _shapes(_definitions()[shape['$ref'].split('/')[-1]])
        return
    yield shape
    for form in ('anyOf', 'oneOf', 'allOf'):
        for member in shape.get(form, ()):
            yield from _shapes(member)


def _actor_id(value, parent, key):
    if key not in _ACTOR_LABELS:
        return False
    if _UUID.fullmatch(value):
        return True
    display = False
    for ref in (parent.get(key + '_identity'), parent.get('recipient_identity'), parent.get('recorded_by'),
                parent.get('answered_by'), parent.get('lease')):
        while isinstance(ref, dict):
            if (ref.get('kind') in ('agent', 'person') and ref.get('id') == value) or ref.get('holder') == value:
                return True
            if ref.get('name') == value or ref.get('raw') == value:
                display = True
            ref = ref.get('on_behalf_of')
    return bool(store.AGENT_ID.fullmatch(value)) and not display


def _display_field(path, parent, value):
    if path[0] == 'ext':
        return True
    if (path[0] in ('items', 'goals') and len(path) < 3) or {'origin', 'project_ref'}.intersection(path):
        return False
    shape = {'$ref': '#/$defs/StoredBoard'}
    for offset, key in enumerate(path):
        shapes = tuple(_shapes(shape))
        if type(key) is int:
            if offset == len(path) - 1:
                return path[offset - 1] in _TEXT_LISTS
            shape = next((entry['items'] for entry in shapes if 'items' in entry), None)
            continue
        props = next((entry['properties'] for entry in shapes if key in entry.get('properties', {})), None)
        if offset == len(path) - 1:
            message = key == 'message' and (shape or {}).get('$ref') == '#/$defs/DeliveryRecipient'
            return key in _TEXT_FIELDS and (props is not None or message) and not _actor_id(value, parent, key)
        shape = (props[key] if props is not None else next(
            (entry['additionalProperties'] for entry in shapes if isinstance(entry.get('additionalProperties'), dict)),
            None))
    return False


def _fields(board, positions):
    edits = []
    seen = set()
    order = {}
    for position in positions:
        path, parent, _, value = _field(board, position, order)
        if path in seen or not isinstance(value, str) or path[0] not in _ROOTS:
            raise ValueError('unsupported Work Board cleanup position')
        seen.add(path)
        if not _display_field(path, parent, value):
            raise ValueError('unsupported Work Board cleanup field')
        if value == _REDACTED:
            continue
        edits.append((path, value))
    return edits


def _relay_scope(board, edits):
    leases, questions, receipts = set(), set(), set()
    for path, _ in edits:
        if path[0] == 'items':
            deliverable = path[1]
            item = board['items'][deliverable]
            question = None
            if len(path) > 3 and path[2] == 'questions' and type(path[3]) is int:
                question = item['questions'][path[3]]['id']
                if len(path) > 4 and path[4] in _QUESTION_PROOF_FIELDS:
                    questions.add((deliverable, question))
            elif len(path) > 3 and path[2] == 'delivery_receipts' and type(path[3]) is int:
                receipt = item['delivery_receipts'][path[3]]
                question = receipt.get('question_id')
                receipts.add(receipt['id'])
            leases.add((deliverable, question))
        else:
            leases.update((deliverable, None) for deliverable in board['items'])
    return leases, questions, receipts


def _affects(affected, deliverable, question):
    return (deliverable, question) in affected or (deliverable, None) in affected


def _recover_fences(board, binding, affected):
    remaining = set(binding.get('erasure_fence', ()))
    candidates = {(deliverable, question.get('id')) for deliverable, item in board['items'].items()
                  for question in item.get('questions', ())}
    candidates.update((deliverable, None) for deliverable in board['items'])
    candidates.update((record.get('deliverable'), record.get('question'))
                      for record in board.get('_relay_receipts', {}).values() if record.get('deliverable'))
    for deliverable, question in candidates:
        coordinate = relay.cleanup_coordinate(deliverable, question)
        if coordinate in remaining:
            affected.add((deliverable, question))
            remaining.remove(coordinate)
    return bool(remaining)


def _records(board, binding, affected, direct_receipts=()):
    records = {}
    unresolved = False
    ledger = board.get('_relay_receipts', {})
    lineage = {ledger[key].get('original') or key for key in direct_receipts if key in ledger}
    for key, record in ledger.items():
        event = record.get('event') or record
        applies = (_affects(affected, event.get('deliverable'), event.get('question'))
                   or (record.get('original') or key) in lineage)
        if record.get('redacted') or not applies:
            continue
        if (not relay._hex(record.get('reference'), relay._REFERENCE) or not relay._integer(record.get('sequence'), 1)
                or any(record.get(field) != binding[field] for field in ('source', 'org', 'project'))
                or key != relay._event_key(binding, record)):
            unresolved = True
            continue
        records[key] = record
    for deliverable, item in board['items'].items():
        for question in item.get('questions', ()):
            if not _affects(affected, deliverable, question['id']):
                continue
            origin = (question.get('answer') or {}).get('source') or {}
            if origin.get('channel') == 'work-board-server' and origin.get('message_ref') not in ledger:
                unresolved = True
    return records, unresolved


def _proof(state, path, binding, board, key, record):
    sequence = record['sequence']
    cursor = binding.get('answer_cursor', 0)
    after = sequence - 1 if sequence <= cursor else cursor
    events = server._read_event(state, binding, after)
    if not events:
        return None
    event = events[0]
    relay.validate_offer(binding, event, after)
    if any(record[field] != event[field] for field in relay._COORDINATES):
        return None
    claim = record.get('claim')
    attempt = record.get('attempt')
    if attempt and (attempt.get('generation') != server._generation(binding) or not claim
            or not relay._matches_claim(record, key, claim)
            or not relay._bound_receipt(board, binding, record, claim['outcome'])
            or relay._has_conflict(board, binding, event)):
        return None
    proof = event.get('proof')
    if proof:
        if (claim and claim != proof['claim']) or (proof['claim']['kind'] == 'local'
                and record.get('binding') != proof['claim']['binding']):
            return None
    elif event.get('reconcileOnly') is not True:
        return None
    if sequence > cursor:
        args = SimpleNamespace(sequence=sequence, reference=record['reference'])
        return relay.acknowledge(args, state, path, binding, cursor, emit=False)
    return proof


def _redact(board, edits, proofs):
    for path, expected_value in edits:
        parent = board
        for key in path[:-1]:
            parent = parent[key]
        key = path[-1]
        if parent[key] != expected_value:
            raise ValueError('Work Board changed during cleanup; run the command again')
        parent[key] = _REDACTED
    for key, proof in proofs.items():
        record = board['_relay_receipts'][key]
        board['_relay_receipts'][key] = {
            **relay._selected(record, relay._COORDINATES),
            **{name: record[name] for name in ('deliverable', 'question', 'original') if name in record},
            'binding': record.get('binding'),
            'redacted': True, 'proof': proof,
        }


def run(board_directory, root, common, key):
    if os.environ.get('PASEO_AGENT_ID'):
        raise ValueError('local Work Board cleanup requires the project owner')
    _, _, repo = store.context(Path.cwd())
    with relay._binding(board_directory, root, common, key) as (state, path, binding):
        if not binding or not binding['revision']:
            raise ValueError('publish the linked Work Board before cleanup')
        original = store.read_board(board_directory, key)
        if original is None:
            raise ValueError('no persisted Work Board for this repository')
        snapshot = _export_input(original, binding)
        if server._review(binding, server._outside_entries(snapshot['board']), snapshot['evidence']['current'])[3]:
            raise ValueError('review pending mirror disclosures before Work Board cleanup')
    expected_board = _expected(original)
    expected_binding = _expected(binding)
    expected_export = _expected(snapshot)
    plan = _request(state, binding, snapshot)
    edits = _fields(snapshot['board'], plan['positions'])
    lease_scope, affected, receipt_ids = _relay_scope(original, edits)
    recovered = set()
    unresolved_fence = _recover_fences(original, binding, recovered)
    records, unresolved = _records(original, binding, affected, receipt_ids)
    earlier_records, earlier_unresolved = _records(original, binding, recovered)
    lease_records, _ = _records(original, binding, lease_scope)
    required = {**earlier_records, **records}
    for record in records.values():
        event = record.get('event') or record
        if event.get('deliverable'):
            affected.add((event['deliverable'], event.get('question')))
    with ExitStack() as leases:
        for reference in sorted({record['reference'] for record in (lease_records | required).values()}):
            leases.enter_context(server._lock(state, relay.sender_lease(key, binding['source'], reference)))
        with relay._binding(board_directory, root, common, key) as (_, _, current):
            if (_expected(current) != expected_binding or _expected(store.read_board(board_directory, key)) != expected_board
                    or _expected(_export_input(original, current)) != expected_export):
                raise ValueError('Work Board or server link changed during cleanup; run the command again')
            if server._erasure_revision(state, current) != plan['erasureRevision']:
                raise ValueError('server erasure changed during cleanup; run the command again')
            server._remember_erasure(current, plan)
            fences = {relay.cleanup_coordinate(deliverable, question) for deliverable, question in affected}
            current['erasure_fence'] = sorted(set(current.get('erasure_fence', ())) | fences)
            server._save(path, current)
            if unresolved or earlier_unresolved or unresolved_fence:
                return {'redacted': 0, 'pending': True}
            proofs = {}
            for record_key, record in sorted(required.items(), key=lambda entry: entry[1]['sequence']):
                proof = _proof(state, path, current, original, record_key, record)
                if proof is None:
                    return {'redacted': 0, 'pending': True}
                proofs[record_key] = proof
            if proofs and server._erasure_revision(state, current) != plan['erasureRevision']:
                raise ValueError('server erasure changed during cleanup; run the command again')
            with store.transaction(board_directory, repo, root, common,
                                   preserve_repository=True, migrate_records=False) as board:
                if _expected(board) != expected_board or _expected(_export_input(board, current)) != expected_export:
                    raise ValueError('Work Board changed during cleanup; run the command again')
                _redact(board, edits, {key: proofs[key] for key in records})
                cleaned = board_export.snapshot(board)
            if plan['machine']:
                current['machine'] = 'Name withheld'
            current.pop('erasure_fence', None)
            current['erasure_cleaned_revision'] = plan['erasureRevision']
            current['erasure_cleaned_snapshot'] = server._fingerprint([cleaned, current['machine'], snapshot['evidence']['current']])
            server._save(path, current)
    return {'redacted': len(edits) + int(plan['machine']), 'pending': False}
