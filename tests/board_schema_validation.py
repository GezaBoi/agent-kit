"""Small test-only validator for the draft 2020-12 vocabulary used in schema tests."""
from datetime import datetime
import math
import re


TYPES = {
    'object': lambda value: isinstance(value, dict),
    'array': lambda value: isinstance(value, list),
    'string': lambda value: isinstance(value, str),
    'integer': lambda value: type(value) is int or (type(value) is float
                                                  and math.isfinite(value) and value.is_integer()),
    'number': lambda value: type(value) is int or (type(value) is float and math.isfinite(value)),
    'boolean': lambda value: type(value) is bool,
    'null': lambda value: value is None,
}
KEYWORDS = {
    '$ref', '$schema', '$id', '$defs', 'title', 'description', 'default',
    'type', 'anyOf', 'allOf', 'not', 'enum', 'const', 'properties',
    'required', 'propertyNames', 'additionalProperties', 'items',
    'pattern', 'format', 'minLength', 'maxLength', 'minItems', 'maxItems', 'uniqueItems',
    'minimum', 'maximum',
}
ERASURE_ANNOTATIONS = {'x-erasure-role', 'x-erasure-actor-references', 'x-erasure-legacy-properties'}


def check_erasure_annotations(schema):
    if 'x-erasure-role' in schema and schema['x-erasure-role'] not in (
            'display', 'coordinate', 'actor', 'extension'):
        raise ValueError('Invalid x-erasure-role annotation')
    if 'x-erasure-actor-references' in schema:
        references = schema['x-erasure-actor-references']
        if not isinstance(references, dict) or any(
                not isinstance(key, str) or role not in ('associate', 'coordinate')
                for key, role in references.items()):
            raise ValueError('Invalid x-erasure-actor-references annotation')
    if 'x-erasure-legacy-properties' in schema:
        properties = schema['x-erasure-legacy-properties']
        if not isinstance(properties, dict) or any(
                not isinstance(key, str) or child != {'type': 'string', 'x-erasure-role': 'display'}
                for key, child in properties.items()):
            raise ValueError('Invalid x-erasure-legacy-properties annotation')


class InvalidValue(AssertionError):
    pass


def json_equal(left, right):
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    return left == right


class Validator:
    def __init__(self, schema):
        self.schema = schema
        self.check_keywords(schema)

    def check_keywords(self, schema):
        unknown = schema.keys() - KEYWORDS - ERASURE_ANNOTATIONS
        if unknown:
            raise ValueError(f'Unsupported schema keywords: {sorted(unknown)}')
        check_erasure_annotations(schema)
        if 'type' in schema and schema['type'] not in TYPES:
            raise ValueError(f"Unsupported schema type: {schema['type']}")
        if 'format' in schema and schema['format'] != 'date-time':
            raise ValueError(f"Unsupported schema format: {schema['format']}")
        if '$ref' in schema:
            self.resolve(schema['$ref'])
        for key in ('properties', '$defs'):
            for child in schema.get(key, {}).values():
                self.check_keywords(child)
        for key in ('anyOf', 'allOf'):
            for child in schema.get(key, []):
                self.check_keywords(child)
        for key in ('items', 'not', 'propertyNames', 'additionalProperties'):
            if key in schema and type(schema[key]) is not bool:
                self.check_keywords(schema[key])

    def resolve(self, reference):
        prefix = '#/$defs/'
        if not reference.startswith(prefix) or reference[len(prefix):] not in self.schema['$defs']:
            raise ValueError(f'Unsupported schema reference: {reference}')
        return self.schema['$defs'][reference[len(prefix):]]

    def validate(self, value, definition):
        self.check(value, self.schema['$defs'][definition], '$')

    def check(self, value, schema, path):
        def require(condition, reason):
            if not condition:
                raise InvalidValue(f'{path}: {reason}')

        if type(schema) is bool:
            require(schema, 'schema forbids value')
            return
        if '$ref' in schema:
            self.check(value, self.resolve(schema['$ref']), path)
        for choice in schema.get('allOf', []):
            self.check(value, choice, path)
        if 'anyOf' in schema:
            failures = []
            for choice in schema['anyOf']:
                try:
                    self.check(value, choice, path)
                    break
                except InvalidValue as exc:
                    failures.append(str(exc))
            else:
                require(False, 'no permitted variant (' + ' | '.join(failures) + ')')
        if 'not' in schema:
            try:
                self.check(value, schema['not'], path)
            except InvalidValue:
                pass
            else:
                require(False, 'matches a forbidden schema')
        if kind := schema.get('type'):
            require(TYPES[kind](value), f'expected {kind}')
        if 'enum' in schema:
            require(any(json_equal(value, option) for option in schema['enum']), 'unexpected enum value')
        if 'const' in schema:
            require(json_equal(value, schema['const']), 'unexpected constant')
        if isinstance(value, dict):
            properties = schema.get('properties', {})
            for name in schema.get('required', []):
                require(name in value, f'missing property {name}')
            for name, child in value.items():
                if 'propertyNames' in schema:
                    self.check(name, schema['propertyNames'], f'{path}.{name}')
                rule = properties.get(name, schema.get('additionalProperties', True))
                self.check(child, rule, f'{path}.{name}')
        if isinstance(value, list):
            require(len(value) >= schema.get('minItems', 0), 'too few items')
            require('maxItems' not in schema or len(value) <= schema['maxItems'], 'too many items')
            for index, child in enumerate(value):
                if schema.get('uniqueItems'):
                    require(not any(json_equal(child, previous) for previous in value[:index]), 'duplicate item')
                self.check(child, schema.get('items', True), f'{path}[{index}]')
        if isinstance(value, str):
            require('pattern' not in schema or re.search(schema['pattern'], value), 'pattern mismatch')
            require(len(value) >= schema.get('minLength', 0), 'string too short')
            require(len(value) <= schema.get('maxLength', len(value)), 'string too long')
            if schema.get('format') == 'date-time':
                match = re.fullmatch(r'\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})', value)
                require(match, 'expected date-time with offset')
                try:
                    datetime.fromisoformat(value.upper())
                except ValueError:
                    require(False, 'invalid date-time')
        if type(value) in (int, float):
            require('minimum' not in schema or value >= schema['minimum'], 'number below minimum')
            require('maximum' not in schema or value <= schema['maximum'], 'number above maximum')
