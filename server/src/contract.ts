import { contactKeyName, hasHandle as hasContactToken, hasProseHandle, unsafeText } from './board-contact.ts';

import { readFileSync } from 'node:fs';
import { Ajv2020 } from 'ajv/dist/2020.js';
import type { FeedbackPin, StoredBoard } from './board.generated.ts';
import type { ErasureText, Match } from './erasure-text.ts';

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
  enum?: unknown[];
  const?: unknown;
  format?: string;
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

function scan(value: unknown, handles: ReadonlySet<string>, shape: Shape | undefined, inExtension: boolean,
  knownOnly = false): boolean {
  if (typeof value === 'string') return (knownOnly ? hasProseHandle : unsafeText)(value, handles);
  const expanded = shapes(shape);
  if (Array.isArray(value)) {
    const element = expanded.find(candidate => candidate.items)?.items;
    return value.some(child => scan(child, handles, element, inExtension, knownOnly));
  }
  if (value === null || typeof value !== 'object') return false;
  return Object.entries(value).some(([key, child]) => {
    const position = field(expanded, key);
    return (!position.fixed && (hasContactToken(key, handles) || (!knownOnly && unsafeText(key, handles)))) ||
      (!knownOnly && (nonSecret.test(key) || contactKeyName(key) || (inExtension && extensionSecret.test(key)))) ||
      scan(child, handles, position.child, inExtension || (position.fixed && key === 'ext'), knownOnly);
  });
}

export function unsafeMirrorField(value: unknown, handles: ReadonlySet<string>, definition = 'StoredBoard'): boolean {
  return scan(value, handles, schema.$defs[definition], false);
}

export function mirrorFieldHasHandle(value: unknown, handles: ReadonlySet<string>, definition: string): boolean {
  return scan(value, handles, schema.$defs[definition], false, true);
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

// These fields carry protocol coordinates even when a historical display label
// happens to have the same spelling. Map keys still use the text policy.
const coordinateTypes = new Set(['GlobalId', 'RepositoryKey', 'RoutingPersonId', 'ContentHash', 'Timestamp', 'Slug']);
const coordinateFields = new Set(['question_id', 'source_person', 'authority_person', 'consent_revision',
  'question_version', 'displayed_version', 'questionRevision', 'message_ref', 'attachment_hash', 'retry_of']);
const identityTypes = new Set(['PersonIdentity', 'AgentIdentity', 'ProjectRef', 'DeliveryReceipt']);
const definitionName = (shape?: Shape) => shape?.$ref?.split('/').at(-1) ?? '';

export function projectErased(value: Json, policy: ErasureText, definition = 'StoredBoard', preserveIncomplete = false,
  positionMatched?: (path: number[]) => void) {
  let matches = 0;
  let unfinished = 0;
  let removedKey = false;
  if (!policy.revision) return { value, matches, incomplete: false, removedKey };

  function check(text: string): Match {
    const result = policy.match(text);
    if (result === 'match') matches++;
    if (result === 'incomplete') unfinished++;
    return result;
  }
  function visit(value: Json, shape?: Shape, position?: string, parent?: Shape, path: number[] = []): Json {
    const expanded = shapes(shape);
    if (typeof value === 'string') {
      const questionKey = position === 'id' && definitionName(parent) === 'StoredQuestion';
      if ((!questionKey && coordinateTypes.has(definitionName(shape))) || (shape && position && coordinateFields.has(position))
          || (position === 'id' && identityTypes.has(definitionName(parent)))
          || (position === 'id' && objectIdentity(parent))
          || expanded.some(member => member.const === value || member.enum?.includes(value) || member.format === 'date-time')) {
        return value;
      }
      const result = check(value);
      if (result === 'match') positionMatched?.(path);
      return result === 'match' || (result === 'incomplete' && !preserveIncomplete) ? 'deleted person' : value;
    }
    if (Array.isArray(value)) {
      const element = expanded.find(member => member.items)?.items;
      return value.flatMap((child, index) => {
        const before = matches + (preserveIncomplete ? 0 : unfinished);
        const projected = visit(child, element, undefined, undefined, positionMatched ? [...path, index] : path);
        const detachable = ['StoredQuestion', 'Activity'].includes(definitionName(element));
        return detachable && matches + (preserveIncomplete ? 0 : unfinished) !== before ? [] : [projected];
      });
    }
    if (!object(value)) return value;
    const keys = Object.keys(value);
    if (positionMatched) keys.sort();
    return Object.fromEntries(keys.flatMap((key, index) => {
      const child = value[key];
      const fieldPosition = field(expanded, key);
      if (!fieldPosition.fixed) {
        const result = check(key);
        if (result === 'match' || (result === 'incomplete' && !preserveIncomplete)) {
          removedKey = true;
          return [];
        }
      }
      return [[key, visit(child, fieldPosition.child, fieldPosition.fixed ? key : undefined, shape,
        positionMatched ? [...path, index] : path)]];
    }));
  }
  function objectIdentity(shape?: Shape) {
    return shapes(shape).some(member => member.properties?.kind?.const === 'person' ||
      member.properties?.kind?.const === 'agent');
  }
  const projected = visit(value, { $ref: '#/$defs/' + definition });
  return { value: projected, matches, incomplete: unfinished > 0, removedKey };
}

export function foldLabel(value: string): string {
  return value.normalize('NFC').toLowerCase();
}

// Imported historical sources keep their existing registry contract. Mirror
// routes use the token-aware, schema-position-aware projection above.
const registryAccountField = /^(?:accounts?|linked[_-]?accounts?|contact[_-]?handles?|handles?|email|phone)$/iu;

export function hasHandle(value: string, handles: ReadonlySet<string>): boolean {
  const folded = foldLabel(value);
  return [...handles].some(handle => folded.includes(foldLabel(handle)));
}

export function unsafeField(value: unknown, handles: ReadonlySet<string>, inExtension = false): boolean {
  if (typeof value === 'string') return hasHandle(value, handles);
  if (Array.isArray(value)) return value.some(child => unsafeField(child, handles, inExtension));
  if (value === null || typeof value !== 'object') return false;
  return Object.entries(value).some(([key, child]) =>
    nonSecret.test(key) || registryAccountField.test(key) || hasHandle(key, handles) ||
    (inExtension && extensionSecret.test(key)) || unsafeField(child, handles, inExtension || key === 'ext'));
}
