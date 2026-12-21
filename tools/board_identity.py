"""Validate changed actor and address references against the Board contract."""
from collections import defaultdict
from functools import cache
import json
from pathlib import Path
import re


WRITE_IDENTITIES = {
    'StoredActorIdentity': 'ActorIdentity',
    'StoredAskerIdentity': 'ActorIdentity',
    'StoredAgentIdentity': 'AgentIdentity',
    'IdentityRef': 'AddressIdentity',
    'QuestionIdentity': 'AddressIdentity',
    'StoredPersonIdentity': 'PersonIdentity',
    'Origin': 'Origin',
}
IDENTIFIERS = ('global_id', 'id', 'deliverable', 'created_at')
CLOCKS = ('since', 'at', 'recorded_at', 'receipt_id')
MISSING = object()
DISPLAY_FIELDS = {
    'actor_identity': 'agent',
    'approved_by_identity': 'approved_by',
    'asked_by_identity': 'asked_by',
    'asker_identity': 'asked_by',
    'by_identity': 'by',
    'completed_by_identity': 'completed_by',
    'flagged_by_identity': 'flagged_by',
    'owner_identity': 'owner',
    'project_owner_identity': 'project_owner',
}


@cache
def definitions():
    path = Path(__file__).resolve().parents[1] / 'schemas' / 'work-board.schema.json'
    return json.loads(path.read_text())['$defs']


def reference(shape):
    return shape['$ref'].removeprefix('#/$defs/')


def matches(value, shape):
    """Match the subset of schema keywords used by writable identities and Origin."""
    if '$ref' in shape:
        return matches(value, definitions()[reference(shape)])
    if 'anyOf' in shape:
        return any(matches(value, variant) for variant in shape['anyOf'])
    if 'enum' in shape:
        return value in shape['enum']
    if shape.get('type') == 'string' or 'pattern' in shape:
        return (isinstance(value, str) and len(value) >= shape.get('minLength', 0)
                and ('pattern' not in shape or re.search(shape['pattern'], value) is not None)
                and ('not' not in shape or not matches(value, shape['not'])))
    if shape.get('type') == 'object':
        return (isinstance(value, dict) and all(key in value for key in shape.get('required', ()))
                and all(matches(key, shape['propertyNames']) for key in value)
                and all(matches(value[key], child) for key, child in shape['properties'].items() if key in value))
    raise ValueError('unsupported Board identity contract')


def record_keys(row):
    return ({key: row[key] for key in (*IDENTIFIERS, *CLOCKS) if isinstance(row.get(key), str)}
            if isinstance(row, dict) else {})


def same_record(value, before):
    if not isinstance(before, dict):
        return False
    current, previous = record_keys(value), record_keys(before)
    if not current or not previous:
        # A named property can have an older shape without its own record ID.
        return True
    shared = current.keys() & previous.keys()
    shared = shared.intersection(IDENTIFIERS) or shared
    return bool(shared) and all(current[key] == previous[key] for key in shared)


def paired_rows(rows, previous, moved):
    old_rows = previous
    if moved is not None:
        old_rows = [*previous, moved]
    index = defaultdict(set)
    for position, row in enumerate(old_rows):
        for key in record_keys(row).items():
            index[key].add(position)
    used = set()
    for row in rows:
        candidates = set().union(*(index[key] for key in record_keys(row).items()))
        candidates = {position for position in candidates if same_record(row, old_rows[position])}
        if len(candidates) == 1 and (position := candidates.pop()) not in used:
            used.add(position)
            yield row, old_rows[position]
        else:
            yield row, None


def validate_changes(value, before, shape, path):
    if value == before:
        return
    if '$ref' in shape:
        name = reference(shape)
        if strict := WRITE_IDENTITIES.get(name):
            if not matches(value, definitions()[strict]):
                raise ValueError(f'{path} requires a valid {strict}')
            return
        if name == 'StoredPreview' and isinstance(value, dict) and 'origin' not in value:
            raise ValueError(f'{path} requires a preview origin')
        validate_changes(value, before, definitions()[name], path)
        return
    for parent in (*shape.get('allOf', ()), *shape.get('anyOf', ())):
        validate_changes(value, before, parent, path)
    if isinstance(value, dict):
        previous = before if same_record(value, before) else {}
        for key, child in shape.get('properties', {}).items():
            label = DISPLAY_FIELDS.get(key)
            relabeled = label is not None and label in value and value[label] != previous.get(label)
            if key not in value:
                if key in previous and '$ref' in child and reference(child) in WRITE_IDENTITIES and key != 'origin':
                    raise ValueError(f'{path}.{key} cannot be removed from an existing record')
                if relabeled:
                    raise ValueError(f'{path}.{key} is required for a changed attribution')
                continue
            if (key == 'prior_closures' and isinstance(closure := previous.get('closure'), dict)
                    and value.get('closure') is None):
                # A reopen moves this goal's active closure into history. Compare the
                # closure fields to that exact record; the new reopen actor is checked.
                closed = {k: v for k, v in closure.items() if k != 'reopened'}
                candidates = [row for row in value[key] if isinstance(row, dict) and
                              {k: v for k, v in row.items() if k != 'reopened'} == closed]
                moved = closure if len(candidates) == 1 else None
                validate_rows(value[key], previous.get(key), child['items'], f'{path}.{key}', moved)
            elif key == '_lifecycle' and key not in previous and isinstance(value[key], dict):
                event = {k: v for k, v in value[key].items() if k != 'stage'}
                old_event = next((row for row in previous.get('activity', ()) if row == event), None)
                validate_changes(value[key], old_event, child, f'{path}.{key}')
            else:
                old_value = MISSING if relabeled else previous.get(key, MISSING)
                validate_changes(value[key], old_value, child, f'{path}.{key}')
        if isinstance(child := shape.get('additionalProperties'), dict) and '$ref' in child:
            # The maps for items and goals have schema-defined records. Extensions
            # can carry arbitrary payloads and do not participate in actor policy.
            if reference(child) in ('StoredItem', 'StoredGoal'):
                for key, row in value.items():
                    validate_changes(row, previous.get(key), child, f'{path}.{key}')
    elif isinstance(value, list) and 'items' in shape:
        validate_rows(value, before, shape['items'], path)


def validate_rows(rows, previous, shape, path, moved=None):
    if not isinstance(rows, list):
        return
    for index, (row, old) in enumerate(paired_rows(rows, previous if isinstance(previous, list) else [], moved)):
        validate_changes(row, old, shape, f'{path}[{index}]')


def validate_write(data, before):
    validate_changes(data, before, definitions()['StoredBoardV2'], 'Board')
