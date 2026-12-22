"""Outside-person waits and their history on the machine-local Board."""
import argparse
from datetime import datetime, timedelta
import re


# Require a domain suffix starting with a letter so package versions are ordinary text.
CONTACT_DETAILS = re.compile(
    r'(?<![\w.+%-])[\w.+%-]+@[\w-]+(?:\.[\w-]+)*\.[^\W\d_][\w-]*(?![\w-]|\.[\w-])'
    r'|(?<![\w/])@[\w-]+(?:\.[\w-]+)*(?![\w./-])'
    r'|\b(?:mailto|tel|sip):'
    r'|(?<![\w-])(?:\+\d(?:[ ().-]*\d){6,14}|(?:\(\d{3}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4})(?![\w-])',
    re.I,
)
# The generated Claude adapter has this exact import as a unified diff line.
ADAPTER_DIFF_LINE = re.compile(r'^[-+ ]@AGENTS\.md\r?$', re.M)


def has_contact_details(value):
    if isinstance(value, str):
        return bool(CONTACT_DETAILS.search(ADAPTER_DIFF_LINE.sub('', value)))
    if isinstance(value, dict):
        return any(has_contact_details(key) or has_contact_details(child) for key, child in value.items())
    if isinstance(value, (list, tuple)):
        return any(has_contact_details(child) for child in value)
    return False


def reject_contact_details(*values):
    if has_contact_details(values):
        raise ValueError('remove contact details from Work Board content')


def valid_person_name(value):
    return (0 < len(value) <= 256 and not any(c in value for c in '@\0\n\r')
            and not has_contact_details(value)
            and not re.search(r'[a-z][a-z0-9+.-]*://|\b(?:mailto|tel|sip):', value, re.I)
            and not re.fullmatch(r'[+\d ().-]+', value))


def person_label(row):
    person = row.get('person')
    return person if isinstance(person, str) and valid_person_name(person) else 'Outside person'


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


def server_question(row):
    return row.get('intent') == 'input' or bool(row.get('decision_recipient_identity'))


def active(row):
    if (server_question(row) or row.get('answer') is not None
            or row.get('resolution') is not None or row.get('status') == 'done'):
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

    if server_question(row):
        raise ValueError('questions addressed through the server cannot have an outside wait')
    if not valid_person_name(person):
        raise ValueError('outside person requires a display name without contact details')
    reject_contact_details(reason)
    previous = active(row)
    same_person = previous and previous['person'].casefold() == person.casefold()
    legacy = same_person and (previous.get('legacy_person') or not previous.get('person_id'))
    row['outside_wait'] = {'person': person, 'person_id': outside_person_id(person, repository_key),
                           'reason': reason, 'since': previous['since'] if same_person else stamp,
                           'interval_seconds': seconds,
                           'next_check_in_at': iso(datetime.fromisoformat(stamp) + timedelta(seconds=seconds))}
    if same_person and 'last_check_in' in previous:
        row['outside_wait']['last_check_in'] = previous['last_check_in']
    if legacy:
        row['outside_wait']['legacy_person'] = True
    if 'asked_by' in row:
        row['recipient_identity'] = {'kind': 'outside', 'name': person}
    for field in ('not_before', 'not_before_input'):
        row.pop(field, None)


def answer(row, wait, text, by, stamp, identity, repository_key):
    from .board_store import outside_person_id

    reject_contact_details(text, by)
    person = person_label(wait)
    entry = {'person': person, 'text': text, 'by': by, 'at': stamp, 'recorded_by': identity}
    if valid_person_name(wait['person']):
        identifier = wait.get('person_id') or outside_person_id(person, repository_key)
        entry['answered_by'] = {'kind': 'person', 'name': person, 'id': identifier}
        if wait.get('legacy_person') or not wait.get('person_id'):
            entry['legacy_person'] = True
    row.setdefault('outside_answers', []).append(entry)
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
             **{key: value for key, value in wait.items() if not key.startswith('_')}, 'person': person_label(wait)}
            for identifier, wait in pending(item)]


def only_waiting(item, rows):
    if not rows or item.get('owner_wait') or item['blockers']:
        return False
    if any(question['answer'] is None and question.get('resolution') is None and not active(question)
           for question in item['questions']):
        return False
    next_at = date(item.get('_next_at'))
    return next_at is None or next_at <= min(date(wait['since']) for _, wait in rows)
