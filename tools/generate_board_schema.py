"""Generate Work Board's TypeScript schemas and Python types from the JSON contract."""

import argparse
from hashlib import sha256
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / 'schemas' / 'work-board.schema.json'
OUTPUT = ROOT / 'plugins' / 'work-board' / 'shared' / 'board.generated.ts'
PYTHON_OUTPUT = ROOT / 'tools' / 'board_types.py'
RESERVED_DEFINITIONS = ('MessageEnvelope', 'RequestDisposition', 'PreviewVersion')
PLUGIN_DEFINITIONS = (
    'Slug', 'RepositoryKey', 'Timestamp', 'ProjectedPreview', 'ProjectedOwnerWait',
    'BoardQuestion', 'BoardItem', 'BoardGoal', 'GoalStep', 'DeliveryRecipient',
    'ShowResult', 'ItemResult', 'GoalResult', 'AllListResult', 'AllGoalListResult', 'AttentionResult',
)
ERASURE_ANNOTATIONS = {'x-erasure-role', 'x-erasure-actor-references', 'x-erasure-legacy-properties'}


def type_definitions(source):
    # Cleanup annotations describe stored positions. They do not add types or
    # validation rules to the generated client contracts.
    return json.loads(source, object_hook=lambda entry: {
        key: value for key, value in entry.items() if key not in ERASURE_ANNOTATIONS
    })['$defs']


def identifier(name):
    return name[0].lower() + name[1:] + 'Schema'


class Generator:
    def __init__(self, definitions):
        self.definitions = definitions
        self.generated = {}

    def reference(self, reference):
        prefix = '#/$defs/'
        if not reference.startswith(prefix) or reference[len(prefix):] not in self.definitions:
            raise ValueError(f'Unsupported reference: {reference}')
        return reference[len(prefix):]

    def declare(self, name):
        if name not in self.generated:
            expression = self.render(self.definitions[name])
            self.generated[name] = (
                f'export const {identifier(name)} = {expression};\n'
                f'export type {name} = z.output<typeof {identifier(name)}>;\n'
            )
        return identifier(name)

    def shape(self, schema):
        properties = {}
        required = set()
        for parent in schema.get('allOf', []):
            if parent.keys() != {'$ref'}:
                raise ValueError('Object allOf requires named object fields')
            parent_schema = self.definitions[self.reference(parent['$ref'])]
            inherited, inherited_required = self.shape(parent_schema)
            if inherited.keys() & properties.keys():
                raise ValueError('Inherited object fields overlap')
            properties.update(inherited)
            required.update(inherited_required)
        if properties.keys() & schema.get('properties', {}).keys():
            raise ValueError('Object fields override inherited fields')
        properties.update(schema.get('properties', {}))
        required.update(schema.get('required', []))
        return properties, required

    def render(self, schema, level=0):
        # The plugin only exposes declared properties. The test validator
        # validates property names and unknown-field behavior on disk and CLI JSON.
        keys = schema.keys() - {'title', 'description', 'propertyNames', 'default'}
        if keys == {'$ref'}:
            return self.declare(self.reference(schema['$ref']))
        if keys == {'const'}:
            return f'z.literal({json.dumps(schema["const"])})'
        if keys == {'enum'}:
            return f'z.enum({json.dumps(schema["enum"])})'
        if keys == {'anyOf'}:
            choices = schema['anyOf']
            if len(choices) == 2 and choices[1] == {'type': 'null'}:
                return self.render(choices[0], level) + '.nullable()'
            return 'z.union([' + ', '.join(self.render(choice, level) for choice in choices) + '])'

        kind = schema.get('type')
        if schema == self.definitions['Extensions']:
            return ('z.record(z.string().regex(extensionNamespace).refine(isSafeExtensionKey), '
                    'z.unknown().refine(hasSafeExtensionKeys).pipe(z.json()))')
        expected = {
            'object': {'properties', 'required', 'allOf', 'additionalProperties'},
            'array': {'items', 'minItems', 'maxItems'},
            'string': {'pattern', 'format', 'minLength', 'maxLength'},
            'integer': {'minimum', 'maximum'},
            'number': {'minimum', 'maximum'},
            'boolean': set(),
            'null': set(),
        }
        if kind not in expected or keys - {'type'} - expected[kind]:
            raise ValueError(f'Unsupported plugin schema: {schema}')
        if kind == 'object':
            if schema.get('additionalProperties', False) is not False:
                raise ValueError(f'Unsupported plugin object properties: {schema}')
            properties, required = self.shape(schema)
            lines = []
            for name, child in properties.items():
                expression = self.render(child, level + 1)
                suffix = '' if name in required else '.optional()'
                lines.append('  ' * (level + 1) + f'{json.dumps(name)}: {expression}{suffix},')
            reject_extra = schema.get('additionalProperties') is False
            constructor = 'z.strictObject' if reject_extra else 'z.object'
            return constructor + '({\n' + '\n'.join(lines) + '\n' + '  ' * level + '})'
        if kind == 'array':
            rendered = f'z.array({self.render(schema["items"], level)})'
        elif kind == 'integer':
            rendered = 'z.number().int()'
        elif kind == 'string' and 'format' in schema:
            if schema['format'] != 'date-time':
                raise ValueError(f'Unsupported string format: {schema["format"]}')
            rendered = 'z.iso.datetime({ offset: true })'
        else:
            rendered = f'z.{kind}()'
        if 'pattern' in schema:
            rendered += f'.regex(new RegExp({json.dumps(schema["pattern"])}, "u"))'
        for keyword, method in (('minItems', 'min'), ('maxItems', 'max'), ('minimum', 'min'), ('maximum', 'max')):
            if keyword in schema:
                rendered += f'.{method}({schema[keyword]})'
        for keyword, comparison in (('minLength', '>='), ('maxLength', '<=')):
            if keyword in schema:
                rendered += f'.refine((value) => [...value].length {comparison} {schema[keyword]})'
        return rendered


class PythonGenerator(Generator):
    def declare(self, name):
        if name not in self.generated:
            schema = self.definitions[name]
            if schema.get('type') == 'object' and 'properties' in schema:
                properties, required = self.shape(schema)
                fields = []
                for key, child in properties.items():
                    annotation = self.render(child)
                    if key not in required:
                        annotation = f'NotRequired[{annotation}]'
                    fields.append(f'    {key!r}: {annotation},')
                self.generated[name] = (
                    f'{name} = TypedDict({name!r}, {{\n' + '\n'.join(fields) + '\n})\n'
                )
            else:
                self.generated[name] = f'{name} = {self.render(schema)}\n'
        return name

    def render(self, schema):
        if '$ref' in schema:
            return self.declare(self.reference(schema['$ref']))
        if 'const' in schema:
            return f'Literal[{schema["const"]!r}]'
        if 'enum' in schema:
            values = ', '.join(repr(value) for value in schema['enum'])
            return f'Literal[{values}]'
        if 'anyOf' in schema:
            return ' | '.join(self.render(choice) for choice in schema['anyOf'])
        kind = schema['type']
        if kind == 'array':
            return f'list[{self.render(schema["items"])}]'
        if kind == 'object':
            value = schema.get('additionalProperties')
            child = self.render(value) if value and value != {'$ref': '#/$defs/ExtensionValue'} else 'object'
            return f'dict[str, {child}]'
        return {'string': 'str', 'integer': 'int', 'number': 'float', 'boolean': 'bool', 'null': 'None'}[kind]


def generate_python(source):
    definitions = type_definitions(source)
    generator = PythonGenerator(definitions)
    for name in ('StoredBoard', *PLUGIN_DEFINITIONS, *RESERVED_DEFINITIONS):
        generator.declare(name)
    namespace = definitions['ExtensionName']['pattern']
    forbidden = definitions['ExtensionKeySafety']['not']['pattern']
    return (
        '# Generated by python3 tools/generate_board_schema.py.\n'
        f'# Schema SHA-256: {sha256(source).hexdigest()}\n'
        'from typing import Literal, NotRequired, TypedDict\n\n'
        f'EXTENSION_NAMESPACE_PATTERN = {namespace!r}\n'
        f'EXTENSION_FORBIDDEN_PATTERN = {forbidden!r}\n\n'
        + '\n'.join(generator.generated.values())
    )


def generate(source):
    definitions = type_definitions(source)
    generator = Generator(definitions)
    for name in (*PLUGIN_DEFINITIONS, *RESERVED_DEFINITIONS):
        generator.declare(name)
    namespace = json.dumps(definitions['ExtensionName']['pattern'])
    forbidden = json.dumps(definitions['ExtensionKeySafety']['not']['pattern'])
    return (
        '// Generated by python3 tools/generate_board_schema.py.\n'
        f'// Schema SHA-256: {sha256(source).hexdigest()}\n'
        'import { z } from "zod";\n\n'
        f'const extensionNamespace = new RegExp({namespace}, "u");\n'
        f'const forbiddenExtensionKey = new RegExp({forbidden}, "u");\n\n'
        'function isSafeExtensionKey(key: string): boolean {\n'
        '  return !forbiddenExtensionKey.test(key);\n'
        '}\n\n'
        'function hasSafeExtensionKeys(value: unknown): boolean {\n'
        '  if (Array.isArray(value)) return value.every(hasSafeExtensionKeys);\n'
        '  if (value === null || typeof value !== "object") return true;\n'
        '  return Object.entries(value).every(([key, child]) =>\n'
        '    isSafeExtensionKey(key) && hasSafeExtensionKeys(child));\n'
        '}\n\n'
        + '\n'.join(generator.generated.values())
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='fail if generated output is stale')
    args = parser.parse_args()
    source = SCHEMA.read_bytes()
    for path, generated in ((OUTPUT, generate(source)), (PYTHON_OUTPUT, generate_python(source))):
        if not args.check:
            path.write_text(generated, encoding='utf-8')
        elif not path.is_file() or path.read_bytes() != generated.encode('utf-8'):
            parser.exit(1, 'Work Board schema output is stale. Run python3 tools/generate_board_schema.py.\n')


if __name__ == '__main__':
    main()
