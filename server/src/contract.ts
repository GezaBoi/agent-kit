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
const handleField = /^(?:accounts?|linked[_-]?accounts?|contact[_-]?handles?|handles?|email|phone)$/iu;
// Match the contact forms rejected by tools/board_outside.py.
const contactDetails = [
  /(?<![\p{L}\p{N}_.+%-])[\p{L}\p{N}_.+%-]+@[\p{L}\p{N}_-]+(?:\.[\p{L}\p{N}_-]+)*\.\p{L}[\p{L}\p{N}_-]*(?![\p{L}\p{N}_-]|\.[\p{L}\p{N}_-])/u,
  /(?<![\p{L}\p{N}_/])@[\p{L}\p{N}_-]+(?:\.[\p{L}\p{N}_-]+)*(?![\p{L}\p{N}_./-])/u,
  /\b(?:mailto|tel|sip):/iu,
  /(?<![\p{L}\p{N}_-])(?:\+\d(?:[ ().-]*\d){6,14}|(?:\(\d{3}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4})(?![\p{L}\p{N}_-])/u,
];
const adapterDiffLine = /^[-+ ]@AGENTS\.md\r?$/gm;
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

export function unsafeField(value: unknown, handles: ReadonlySet<string>, inExtension = false): boolean {
  if (typeof value === 'string') return hasHandle(value, handles);
  if (Array.isArray(value)) return value.some(child => unsafeField(child, handles, inExtension));
  if (value === null || typeof value !== 'object') return false;
  return Object.entries(value).some(([key, child]) =>
    nonSecret.test(key) || handleField.test(key) || hasHandle(key, handles) ||
    (inExtension && extensionSecret.test(key)) || unsafeField(child, handles, inExtension || key === 'ext'));
}

export function hasContactDetails(value: unknown, handles?: ReadonlySet<string>): boolean {
  if (typeof value === 'string') {
    const text = value.replace(adapterDiffLine, '');
    return contactDetails.some(pattern => pattern.test(text)) || (!!handles && hasHandle(value, handles));
  }
  if (Array.isArray(value)) return value.some(child => hasContactDetails(child, handles));
  return value !== null && typeof value === 'object' &&
    Object.entries(value).some(([key, child]) => hasContactDetails(key, handles) || hasContactDetails(child, handles));
}

export function foldLabel(value: string): string {
  return value.normalize('NFC').toLowerCase();
}

export function hasHandle(value: string, handles: ReadonlySet<string>): boolean {
  const folded = foldLabel(value);
  return [...handles].some(handle => folded.includes(foldLabel(handle)));
}
