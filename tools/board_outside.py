"""Outside-person waits and their history on the machine-local Board."""
import argparse
from datetime import datetime, timedelta
import re


def valid_person_name(value):
    return (0 < len(value) <= 256 and not any(c in value for c in '@\0\n\r')
            and not re.search(r'[a-z][a-z0-9+.-]*://|\b(?:mailto|tel|sip):', value, re.I)
            and not re.fullmatch(r'[+\d ().-]+', value))


def interval(value):
    match = re.fullmatch(r'([1-9][0-9]{0,4})([hmwd])', value)
    if not match:
        raise argparse.ArgumentTypeError('expected a check-in interval like 12h or 3d')
    return int(match[1]) * {'m': 60, 'h': 3600, 'd': 86400, 'w': 604800}[match[2]]


def date(value):
    try:
        result = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return result if result.utcoffset() is not None else None


def active(row):
    if row.get('answer') is not None or row.get('resolution') is not None or row.get('status') == 'done':
        return None
    wait = row.get('outside_wait')
    if (isinstance(wait, dict) and isinstance(wait.get('person'), str) and wait['person'].strip()
            and isinstance(wait.get('reason'), str) and date(wait.get('since'))
            and date(wait.get('next_check_in_at')) and type(wait.get('interval_seconds')) is int
            and 60 <= wait['interval_seconds'] <= 99999 * 604800):
        return wait
    return None


def start(row, person, seconds, reason, stamp, repository_key):
    from .board_store import iso, outside_person_id

    if not valid_person_name(person):
        raise ValueError('outside person requires a display name without contact details')
    row['outside_wait'] = {'person': person, 'person_id': outside_person_id(person, repository_key),
                           'reason': reason, 'since': stamp, 'interval_seconds': seconds,
                           'next_check_in_at': iso(datetime.fromisoformat(stamp) + timedelta(seconds=seconds))}
    if 'id' in row:
        row['recipient_identity'] = {'kind': 'outside', 'name': person}
    for field in ('not_before', 'not_before_input'):
        row.pop(field, None)


def answer(row, wait, text, by, stamp, identity, repository_key):
    from .board_store import outside_person_id

    person = wait['person']
    identifier = wait.get('person_id') or outside_person_id(person, repository_key)
    row.setdefault('outside_answers', []).append({'person': person, 'text': text, 'by': by, 'at': stamp,
                                                 'answered_by': {'kind': 'person', 'name': person, 'id': identifier},
                                                 'recorded_by': identity})
    del row['outside_wait']


def pending(item):
    if item['status'] == 'done':
        return []
    rows = []
    if wait := active(item):
        rows.append((None, wait))
    for question in item['questions']:
        if wait := active(question):
            rows.append((question['id'], wait))
    return rows


def projection(item):
    return [{'deliverable': item['deliverable'], **({} if identifier is None else {'question_id': identifier}),
             **{key: value for key, value in wait.items() if not key.startswith('_')}}
            for identifier, wait in pending(item)]


def only_waiting(item, rows):
    if not rows or item.get('owner_wait') or item['blockers']:
        return False
    if any(question['answer'] is None and question.get('resolution') is None and not active(question)
           for question in item['questions']):
        return False
    next_at = date(item.get('_next_at'))
    return next_at is None or next_at <= min(date(wait['since']) for _, wait in rows)
