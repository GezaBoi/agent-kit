"""Generate Work Board's TypeScript schemas and types from the JSON contract."""

import argparse
from hashlib import sha256
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / 'schemas' / 'work-board.schema.json'
OUTPUT = ROOT / 'plugins' / 'work-board' / 'shared' / 'board.generated.ts'
PLUGIN_DEFINITIONS = (
    'Slug', 'RepositoryKey', 'Timestamp', 'ProjectedPreview', 'ProjectedOwnerWait',
    'BoardQuestion', 'BoardItem', 'BoardGoal', 'GoalStep', 'DeliveryRecipient',
    'ShowResult', 'ItemResult', 'GoalResult', 'AllListResult', 'AllGoalListResult', 'AttentionResult',
)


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
        keys = schema.keys() - {'title', 'description', 'propertyNames'}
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
        expected = {
            'object': {'properties', 'required', 'allOf'},
            'array': {'items', 'maxItems'},
            'string': {'pattern', 'format', 'minLength', 'maxLength'},
            'integer': {'minimum', 'maximum'},
            'boolean': set(),
            'null': set(),
        }
        if kind not in expected or keys - {'type'} - expected[kind]:
            raise ValueError(f'Unsupported plugin schema: {schema}')
        if kind == 'object':
            properties, required = self.shape(schema)
            lines = []
            for name, child in properties.items():
                expression = self.render(child, level + 1)
                suffix = '' if name in required else '.optional()'
                lines.append('  ' * (level + 1) + f'{json.dumps(name)}: {expression}{suffix},')
            return 'z.object({\n' + '\n'.join(lines) + '\n' + '  ' * level + '})'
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
        for keyword, method in (('maxItems', 'max'), ('minimum', 'min'), ('maximum', 'max')):
            if keyword in schema:
                rendered += f'.{method}({schema[keyword]})'
        for keyword, comparison in (('minLength', '>='), ('maxLength', '<=')):
            if keyword in schema:
                rendered += f'.refine((value) => [...value].length {comparison} {schema[keyword]})'
        return rendered


def generate(source):
    definitions = json.loads(source)['$defs']
    generator = Generator(definitions)
    for name in PLUGIN_DEFINITIONS:
        generator.declare(name)
    return (
        '// Generated by python3 tools/generate_board_schema.py.\n'
        f'// Schema SHA-256: {sha256(source).hexdigest()}\n'
        'import { z } from "zod";\n\n' + '\n'.join(generator.generated.values())
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='fail if generated output is stale')
    args = parser.parse_args()
    generated = generate(SCHEMA.read_bytes())
    if not args.check:
        OUTPUT.write_text(generated, encoding='utf-8')
    elif not OUTPUT.is_file() or OUTPUT.read_bytes() != generated.encode('utf-8'):
        parser.exit(1, 'Work Board schema output is stale. Run python3 tools/generate_board_schema.py.\n')


if __name__ == '__main__':
    main()
