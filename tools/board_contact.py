"""Evaluate the shared Work Board contact and text matching definition."""
import json
from pathlib import Path
import re
import unicodedata

_SPEC = json.loads(Path(__file__).with_name('board-contact.json').read_text(encoding='utf-8'))
_CODE = [re.compile(pattern, re.M | re.ASCII) for pattern in _SPEC['code']]
_CONTACT = [re.compile(pattern, re.I | re.ASCII) for pattern in _SPEC['contact']]
_KEY = re.compile(_SPEC['contactKey'], re.I | re.ASCII)
_CREDENTIAL = re.compile(_SPEC['credential'], re.ASCII)
_GRAMMAR = _SPEC['grammar']
_SPANS = tuple(re.compile(_GRAMMAR[field]) for field in ('wordRun', 'isolatedEdges'))
_LEFT_JOIN = re.compile(_GRAMMAR['leftJoin'])
_RIGHT_JOIN = re.compile(_GRAMMAR['rightJoin'])
_EDGE = re.compile(_GRAMMAR['edge'])


def normalize_contact(value, mode, *, source=False):
    rule = _SPEC['modes'][mode]
    if source and rule.get('original'):
        return value
    text = unicodedata.normalize(rule['form'], value) if 'form' in rule else value
    if source and rule.get('code'):
        for code in _CODE:
            text = code.sub(' ', text)
    if equivalents := rule.get('equivalents'):
        text = ''.join(equivalents.get(char, char) for char in text)
    return text.lower() if rule.get('fold') else text


def _token_alphabet(character):
    category = unicodedata.category(character)[0]
    if category in _GRAMMAR['wordCategories'] or character in _GRAMMAR['wordCharacters']:
        return 'w'
    if unicodedata.normalize('NFKC', character) in _GRAMMAR['joiners']:
        return 'j'
    return 'p' if category in _GRAMMAR['edgeCategories'] else ' '


def _joins_left(text, index):
    return _LEFT_JOIN.search(text[max(0, index - _GRAMMAR['boundaryWidth']):index])


def _joins_right(text, index):
    return _RIGHT_JOIN.search(text[index:index + _GRAMMAR['boundaryWidth']])


def contact_candidates(value, mode):
    text = normalize_contact(value, mode, source=True)
    if not text:
        return
    yield text
    if _SPEC['modes'][mode]['boundary'] != 'token':
        return
    alphabet = ''.join(map(_token_alphabet, text))
    tokens = sorted(match.span() for pattern in _SPANS for match in pattern.finditer(alphabet))

    for width in range(1, len(tokens) + 1):
        for index in range(len(tokens) - width + 1):
            first, last = tokens[index][0], tokens[index + width - 1][1]
            for left in range(first, -1, -1):
                if not _joins_left(alphabet, left):
                    for right in range(last, len(alphabet) + 1):
                        if not _joins_right(alphabet, right) and (left != 0 or right != len(alphabet)):
                            yield text[left:right]
                        if right == len(alphabet) or not _EDGE.fullmatch(alphabet[right]):
                            break
                if left == 0 or not _EDGE.fullmatch(alphabet[left - 1]):
                    break


def has_handle(value, handles, mode='known'):
    known = {normalize_contact(handle, mode) for handle in handles}
    if _SPEC['modes'][mode]['boundary'] == 'substring':
        text = normalize_contact(value, mode)
        return any(handle in text for handle in known)
    text = normalize_contact(value, mode, source=True)
    present = {handle for handle in known if handle and handle in text}
    if not present:
        return False
    alphabet = ''.join(map(_token_alphabet, text))
    for handle in present:
        start = text.find(handle)
        while start != -1:
            end = start + len(handle)
            if not _joins_left(alphabet, start) and not _joins_right(alphabet, end):
                return True
            start = text.find(handle, end)
    return False


def _token_characters(text):
    translated = []
    for character in text:
        if character.isascii():
            translated.append(character)
        else:
            category = unicodedata.category(character)[0]
            translated.append('a' if category in 'LM' else '0' if category == 'N' else ' ')
    return ''.join(translated)


def contact_key_name(value, mode='key'):
    return bool(_KEY.fullmatch(normalize_contact(value, mode)))


def has_contact_details(value):
    if isinstance(value, str):
        if _CREDENTIAL.search(value):
            return True
        characters = _token_characters(normalize_contact(value, 'contact', source=True))
        return any(pattern.search(characters) for pattern in _CONTACT)
    if isinstance(value, dict):
        return any(contact_key_name(key) or has_contact_details(key) or has_contact_details(child)
                   for key, child in value.items())
    if isinstance(value, (list, tuple)):
        return any(has_contact_details(child) for child in value)
    return False


def reject_contact_details(*values):
    if has_contact_details(values):
        raise ValueError('remove contact details from Work Board content')
