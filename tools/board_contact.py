"""Portable Work Board contact classification for the offline CLI."""
import json
from pathlib import Path
import re
import unicodedata

_SPEC = json.loads(Path(__file__).with_name('board-contact.json').read_text())
_CODE = [re.compile(pattern, re.M | re.ASCII) for pattern in _SPEC['code']]
_CONTACT = [re.compile(pattern, re.I | re.ASCII) for pattern in _SPEC['contact']]
_KEY = re.compile(_SPEC['contactKey'], re.I | re.ASCII)


def _token_characters(text):
    # The shared grammar uses ASCII classes. Unicode letters and marks have the
    # same transitions as ASCII letters, and all Unicode numbers act as digits.
    translated = []
    for character in text:
        if character.isascii():
            translated.append(character)
        else:
            category = unicodedata.category(character)[0]
            translated.append('a' if category in 'LM' else '0' if category == 'N' else ' ')
    return ''.join(translated)


def has_contact_details(value):
    if isinstance(value, str):
        text = unicodedata.normalize('NFKC', value)
        for code in _CODE:
            text = code.sub(' ', text)
        characters = _token_characters(text)
        return any(pattern.search(characters) for pattern in _CONTACT)
    if isinstance(value, dict):
        return any(_KEY.fullmatch(unicodedata.normalize('NFKC', key)) or has_contact_details(key)
                   or has_contact_details(child) for key, child in value.items())
    if isinstance(value, (list, tuple)):
        return any(has_contact_details(child) for child in value)
    return False


def reject_contact_details(*values):
    if has_contact_details(values):
        raise ValueError('remove contact details from Work Board content')
