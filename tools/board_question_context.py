"""Publish and project revision-bound question context."""
import json

from .board_outside import reject_contact_details
from .board_server_answer import version


MAX_BYTES = 12 * 1024
SOURCE_KINDS = ('project', 'goal', 'deliverable', 'attachment')


def plain_text(value, field, *, minimum=0, maximum=MAX_BYTES):
    if (not isinstance(value, str) or not minimum <= len(value) <= maximum
            or (minimum and not value.strip())
            or any(ord(char) < 32 and char not in '\t\n\r' for char in value)):
        raise ValueError(f'invalid question context {field}')


def validate(value, choices):
    if (not isinstance(value, dict) or 'summary' not in value
            or value.keys() - {'summary', 'optionNotes', 'sources'}):
        raise ValueError('question context takes summary, optionNotes and sources')
    plain_text(value['summary'], 'summary', minimum=1, maximum=1000)
    options = value.get('optionNotes', [])
    if not isinstance(options, list) or len(options) > 6:
        raise ValueError('question context accepts up to six option notes')
    noted = set()
    for row in options:
        if (not isinstance(row, dict) or row.keys() != {'optionId', 'note'}
                or not isinstance(row['optionId'], str) or row['optionId'] not in choices
                or row['optionId'] in noted):
            raise ValueError('each question context option note must name a different recorded choice')
        noted.add(row['optionId'])
        plain_text(row['note'], 'option note', maximum=500)
    sources = value.get('sources', [])
    if not isinstance(sources, list) or len(sources) > 8:
        raise ValueError('question context accepts up to eight sources')
    for row in sources:
        if (not isinstance(row, dict) or not {'kind', 'ref', 'label'} <= row.keys()
                or row.keys() - {'kind', 'ref', 'revision', 'label'} or row['kind'] not in SOURCE_KINDS):
            raise ValueError('question context sources require a supported kind, ref and label')
        plain_text(row['ref'], 'source reference', minimum=1)
        plain_text(row['label'], 'source label', maximum=120)
        if 'revision' in row:
            plain_text(row['revision'], 'source revision')
    if options:
        order = {choice: index for index, choice in enumerate(choices)}
        value = {**value, 'optionNotes': sorted(options, key=lambda row: order[row['optionId']])}
    return value


def publish(question, value, stamp, publisher):
    value = validate(value, question.get('choices') or [])
    previous = question.get('context')
    revision = previous.get('contextRevision', 0) if isinstance(previous, dict) else 0
    if type(revision) is not int or revision < 0:
        raise ValueError('saved question context has an invalid revision')
    context = {**value, 'questionRevision': version(question),
               'contextRevision': revision + 1,
               'publishedAt': stamp, 'publishedBy': publisher}
    reject_contact_details(context)
    encoded = json.dumps(context, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(encoded) > MAX_BYTES:
        raise ValueError('question context exceeds 12 KiB of UTF-8')
    question['context'] = context


def current(question):
    context = question.get('context')
    return isinstance(context, dict) and context.get('questionRevision') == version(question)
