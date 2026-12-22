import { contactKeyName, hasHandle, unsafeText } from './board-contact.ts';
export { hasHandle } from './board-contact.ts';
import { readFileSync } from 'node:fs';
import { Ajv2020 } from 'ajv/dist/2020.js';
import type { FeedbackPin, StoredBoard } from './board.generated.ts';

export type Json = null | boolean | number | string | Json[] | JsonObject;
export interface JsonObject { [key: string]: Json }

export function object(value: Json | undefined): value is JsonObject {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

const schema = JSON.parse(readFileSync(new URL('../../schemas/work-board.schema.json', import.meta.url), 'utf8'));
const nonSecret = new RegExp(schema.$defs.NonSecretName.not.pattern, 'iu');
const extensionSecret = new RegExp(schema.$defs.ExtensionKeySafety.not.pattern, 'u');
const dateTime = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:Z|[+-](\d{2}):(\d{2}))$/iu;

const ajv = new Ajv2020({ strictSchema: true, strictTypes: false });
ajv.addFormat('date-time', value => {
  const match = dateTime.exec(value);
  if (!match) return false;
  const [, year, month, day, hour, minute, second, zoneHour = '00', zoneMinute = '00'] = match;
  const days = new Date(Date.UTC(Number(year) + 400, Number(month), 0)).getUTCDate();
  return Number(month) > 0 && Number(month) <= 12 && Number(day) > 0 && Number(day) <= days &&
    Number(hour) < 24 && Number(minute) < 60 && Number(second) <= 60 &&
    Number(zoneHour) < 24 && Number(zoneMinute) < 60;
});
const validate = ajv.compile<StoredBoard>(schema);
const validatePin = ajv.compile<FeedbackPin>({ $defs: schema.$defs, $ref: '#/$defs/FeedbackPin' });

export function isFeedbackPin(value: unknown): value is FeedbackPin {
  return validatePin(value);
}

export function isBoard(value: unknown): value is StoredBoard & JsonObject {
  return validate(value);
}

export function normalize(value: Json): string {
  if (Array.isArray(value)) return '[' + value.map(normalize).join(',') + ']';
  if (!object(value)) return JSON.stringify(value);
  return '{' + Object.keys(value).sort()
    .map(key => JSON.stringify(key) + ':' + normalize(value[key])).join(',') + '}';
}

type Shape = {
  $ref?: string;
  properties?: Record<string, Shape>;
  additionalProperties?: Shape | boolean;
  items?: Shape;
  anyOf?: Shape[];
  oneOf?: Shape[];
  allOf?: Shape[];
};

function shapes(shape: Shape | undefined): Shape[] {
  if (!shape) return [];
  if (shape.$ref) return shapes(schema.$defs[shape.$ref.split('/').at(-1)!]);
  return [shape, ...(shape.anyOf ?? []).flatMap(shapes), ...(shape.oneOf ?? []).flatMap(shapes),
    ...(shape.allOf ?? []).flatMap(shapes)];
}

function field(shape: Shape[], key: string) {
  const fixed = shape.find(candidate => candidate.properties && Object.hasOwn(candidate.properties, key));
  if (fixed) return { fixed: true, child: fixed.properties![key] };
  const map = shape.find(candidate => typeof candidate.additionalProperties === 'object');
  return { fixed: false, child: map?.additionalProperties as Shape | undefined };
}

function scan(value: unknown, handles: ReadonlySet<string>, shape: Shape | undefined, inExtension: boolean): boolean {
  if (typeof value === 'string') return unsafeText(value, handles);
  const expanded = shapes(shape);
  if (Array.isArray(value)) {
    const element = expanded.find(candidate => candidate.items)?.items;
    return value.some(child => scan(child, handles, element, inExtension));
  }
  if (value === null || typeof value !== 'object') return false;
  return Object.entries(value).some(([key, child]) => {
    const position = field(expanded, key);
    return nonSecret.test(key) || contactKeyName(key) || (!position.fixed && (hasHandle(key, handles) || unsafeText(key, handles))) ||
      (inExtension && extensionSecret.test(key)) ||
      scan(child, handles, position.child, inExtension || (position.fixed && key === 'ext'));
  });
}

export function unsafeField(value: unknown, handles: ReadonlySet<string>, definition = 'StoredBoard'): boolean {
  return scan(value, handles, schema.$defs[definition], false);
}

function declared(value: Json, shape: Shape | undefined, extension: boolean): Json {
  const expanded = shapes(shape);
  if (Array.isArray(value)) {
    const element = expanded.find(candidate => candidate.items)?.items;
    return value.map(child => declared(child, element, extension));
  }
  if (!object(value)) return value;
  return Object.fromEntries(Object.entries(value).flatMap(([key, child]) => {
    const position = field(expanded, key);
    if (!position.child && !extension) return [];
    return [[key, declared(child, position.child, extension || (position.fixed && key === 'ext'))]];
  }));
}

export function declaredRecord(value: JsonObject, definition: string): JsonObject {
  return declared(value, schema.$defs[definition], false) as JsonObject;
}

export function foldLabel(value: string): string {
  return value.normalize('NFC').toLowerCase();
}
