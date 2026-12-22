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
// Cleanup annotations are consumed by the two position evaluators. They do
// not change the stored Board validation or its exported record shape.
ajv.addKeyword({ keyword: 'x-erasure-role', schemaType: 'string',
  metaSchema: { enum: ['display', 'coordinate', 'actor', 'extension'] }, valid: true });
ajv.addKeyword({ keyword: 'x-erasure-actor-references', schemaType: 'object',
  metaSchema: { additionalProperties: { enum: ['associate', 'coordinate'] } }, valid: true });
ajv.addKeyword({ keyword: 'x-erasure-legacy-properties', schemaType: 'object',
  metaSchema: { additionalProperties: {
    type: 'object', required: ['type', 'x-erasure-role'], additionalProperties: false,
    properties: { type: { const: 'string' }, 'x-erasure-role': { const: 'display' } },
  } }, valid: true });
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

type CleanupRole = 'display' | 'coordinate' | 'actor' | 'extension';

type ActorReferences = Record<string, 'associate' | 'coordinate'>;

type Shape = {
  type?: string;
  required?: string[];
  'x-erasure-role'?: CleanupRole;
  'x-erasure-actor-references'?: ActorReferences;
  'x-erasure-legacy-properties'?: Record<string, Shape>;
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
const uuid = /^[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$(?![\s\S])/u;
const routeId = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$(?![\s\S])/u;

function schemaType(value: Json) {
  if (value === null) return 'null';
  if (Array.isArray(value)) return 'array';
  return typeof value;
}

// Pick stored union branches using their declared scalar discriminants and
// required fields. Full Board validation takes place before planning.
function positionMatches(shape: Shape, value: Json, inspectFields = true): boolean {
  if (shape.$ref && !positionMatches(schema.$defs[definitionName(shape)], value, inspectFields)) return false;
  if (shape.type && shape.type !== schemaType(value) &&
      !(shape.type === 'integer' && typeof value === 'number' && Number.isInteger(value))) return false;
  if ((Object.hasOwn(shape, 'const') && shape.const !== value) || (shape.enum && !shape.enum.includes(value))) return false;
  if (object(value) && inspectFields) {
    if (shape.required?.some(key => !Object.hasOwn(value, key))) return false;
    for (const [key, member] of Object.entries(shape.properties ?? {})) {
      if (Object.hasOwn(value, key) && !positionMatches(member, value[key], false)) return false;
    }
  }
  return (shape.allOf ?? []).every(member => positionMatches(member, value, inspectFields)) &&
    [shape.anyOf, shape.oneOf].every(variants => !variants || variants.some(member => positionMatches(member, value, inspectFields)));
}

function selectedPosition(shape: Shape | undefined, value: Json): Shape[] {
  if (!shape || !positionMatches(shape, value)) return [];
  const members: Shape[] = [...(shape.allOf ?? [])];
  if (shape.$ref) members.push(schema.$defs[definitionName(shape)]);
  for (const variants of [shape.anyOf, shape.oneOf]) {
    if (!variants) continue;
    const matches = variants.filter(member => positionMatches(member, value));
    if (matches.length !== 1) return [];
    members.push(matches[0]);
  }
  const selected = [shape];
  for (const member of members) {
    const branch = selectedPosition(member, value);
    if (!branch.length) return [];
    selected.push(...branch);
  }
  return selected;
}

// Properties are relative to the selected schema node. Only a declared map
// can pass its value shape through an arbitrary key.
function cleanupChild(members: Shape[], key: string | number): Shape | undefined {
  const positions = typeof key === 'number' ? members.map(member => member.items) :
    members.map(member => {
      for (const fields of [member.properties, member['x-erasure-legacy-properties']]) {
        if (fields && Object.hasOwn(fields, key)) return fields[key];
      }
    });
  const fixed = positions.filter(position => position !== undefined);
  if (fixed.length) return fixed.length === 1 ? fixed[0] : undefined;
  if (typeof key === 'number') return undefined;
  const maps = members.map(member => member.additionalProperties).filter(value => typeof value === 'object');
  return maps.length === 1 ? maps[0] : undefined;
}

function actorField(value: string, parent: JsonObject, members: Shape[], references: ActorReferences):
  'display' | 'coordinate' | 'unsupported' {
  if (uuid.test(value)) return 'coordinate';
  let display = false;
  for (const [key, role] of Object.entries(references)) {
    let identity = parent[key];
    let shape = cleanupChild(members, key);
    let primary = true;
    while (object(identity)) {
      const current = selectedPosition(shape, identity);
      if (!current.length) break;
      const fieldRole = (field: string) => cleanupChild(current, field)?.['x-erasure-role'];
      if (fieldRole('id') === 'coordinate' && identity.id === value) return 'coordinate';
      if (primary && role === 'associate' && fieldRole('name') === 'display' && identity.name === value) display = true;
      primary = false;
      const delegate = cleanupChild(current, 'on_behalf_of');
      shape = delegate ?? cleanupChild(current, 'holder');
      identity = delegate ? identity.on_behalf_of : identity.holder;
    }
  }
  return routeId.test(value) && !display ? 'unsupported' : 'display';
}

export function cleanupField(board: JsonObject, path: number[], order: WeakMap<JsonObject, string[]>):
  'display' | 'coordinate' | 'unsupported' {
  let node: Json = board;
  let shape: Shape | undefined = schema;
  let extension = false;
  let parent: Json = null;
  let parentMembers: Shape[] = [];
  for (let offset = 0; ; offset++) {
    const members = selectedPosition(shape, node);
    if (!members.length) return 'unsupported';
    const roles = members.flatMap(member => member['x-erasure-role'] ? [member['x-erasure-role']] : []);
    if (roles.includes('coordinate')) return 'coordinate';
    if (roles.includes('extension')) extension = true;
    if (offset === path.length) {
      if (typeof node !== 'string') return 'unsupported';
      if (roles.includes('actor') && object(parent)) {
        const references: ActorReferences = Object.assign({},
          ...members.map(member => member['x-erasure-actor-references']));
        return actorField(node, parent, parentMembers, references);
      }
      return extension || roles.includes('display') ? 'display' : 'unsupported';
    }
    const index = path[offset];
    let key: string | number;
    let child: Json;
    if (Array.isArray(node)) {
      if (index >= node.length) return 'unsupported';
      key = index;
      child = node[index];
    } else if (object(node)) {
      let keys = order.get(node);
      if (!keys) {
        keys = Object.keys(node).sort();
        order.set(node, keys);
      }
      if (index >= keys.length) return 'unsupported';
      key = keys[index];
      child = node[key];
    } else {
      return 'unsupported';
    }
    parent = node;
    parentMembers = members;
    shape = cleanupChild(members, key);
    node = child;
  }
}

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

// Imported historical sources keep their existing registry contract. Mirror
// routes use the token-aware, schema-position-aware projection above.
export function unsafeField(value: unknown, handles: ReadonlySet<string>, inExtension = false): boolean {
  if (typeof value === 'string') return hasContactToken(value, handles, 'importLegacy');
  if (Array.isArray(value)) return value.some(child => unsafeField(child, handles, inExtension));
  if (value === null || typeof value !== 'object') return false;
  return Object.entries(value).some(([key, child]) =>
    nonSecret.test(key) || contactKeyName(key, 'legacyKey') || hasContactToken(key, handles, 'importLegacy') ||
    (inExtension && extensionSecret.test(key)) || unsafeField(child, handles, inExtension || key === 'ext'));
}
