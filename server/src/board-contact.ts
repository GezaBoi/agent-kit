import { readFileSync } from 'node:fs';

type Mode = 'contact' | 'key' | 'legacyKey' | 'known' | 'knownProse' | 'importLegacy' | 'legacyLabel' | 'erasedLegacy' | 'erasedModern';
type Rule = { form?: 'NFC' | 'NFKC'; fold?: boolean; original?: boolean; code?: boolean; boundary: string;
  equivalents?: Record<string, string> };

const spec = JSON.parse(readFileSync(new URL('../../tools/board-contact.json', import.meta.url), 'utf8')) as {
  code: string[]; contact: string[]; contactKey: string; credential: string;
  grammar: { wordCategories: string; wordCharacters: string; edgeCategories: string; joiners: string;
    wordRun: string; isolatedEdges: string; edge: string; boundaryWidth: number; leftJoin: string; rightJoin: string };
  modes: Record<Mode, Rule>;
  erasureBudget: { perValue: number; operations: number; bytes: number; valueBytes: number };
};
const code = spec.code.map(pattern => new RegExp(pattern, 'gm'));
const contact = spec.contact.map(pattern => new RegExp(pattern, 'i'));
const contactKey = new RegExp(spec.contactKey, 'i');
const credential = new RegExp(spec.credential, 'u');
const { grammar } = spec;
const word = new RegExp('[' + [...grammar.wordCategories].map(category => '\\p{' + category + '}').join('') + ']', 'u');
const edge = new RegExp('[' + [...grammar.edgeCategories].map(category => '\\p{' + category + '}').join('') + ']', 'u');
const spanPatterns = [grammar.wordRun, grammar.isolatedEdges].map(pattern => new RegExp(pattern, 'g'));
const leftJoin = new RegExp(grammar.leftJoin), rightJoin = new RegExp(grammar.rightJoin);
const punctuation = new RegExp(grammar.edge);

export const erasureBudget = spec.erasureBudget;

export function normalizeContact(value: string, mode: Mode, source = false) {
  const { form, fold, code: strip, original, equivalents } = spec.modes[mode];
  if (source && original) return value;
  let text = form ? value.normalize(form) : value;
  if (source && strip) text = code.reduce((current, pattern) => current.replace(pattern, ' '), text);
  if (equivalents) text = [...text].map(char => equivalents[char] ?? char).join('');
  return fold ? text.toLowerCase() : text;
}

function tokenAlphabet(char: string) {
  if (word.test(char) || grammar.wordCharacters.includes(char)) return 'w';
  if (grammar.joiners.includes(char.normalize('NFKC'))) return 'j';
  return edge.test(char) ? 'p' : ' ';
}

const joinsLeft = (text: string, at: number) => leftJoin.test(text.slice(Math.max(0, at - grammar.boundaryWidth), at));
const joinsRight = (text: string, at: number) => rightJoin.test(text.slice(at, at + grammar.boundaryWidth));

// Enumerate whole values first, then token spans in increasing token width.
export function* contactCandidates(value: string, mode: Mode): Generator<string> {
  const text = normalizeContact(value, mode, true);
  if (!text) return;
  const points = [...text];
  yield text;
  if (spec.modes[mode].boundary !== 'token') return;
  const alphabet = points.map(tokenAlphabet).join('');
  const offsets = [0];
  for (const point of points) offsets.push(offsets.at(-1)! + point.length);
  const tokens = spanPatterns.flatMap(pattern => [...alphabet.matchAll(pattern)]
    .map(match => [match.index, match.index + match[0].length] as const)).sort((a, b) => a[0] - b[0]);
  for (let width = 1; width <= tokens.length; width++) {
    for (let i = 0; i + width <= tokens.length; i++) {
      const first = tokens[i][0], last = tokens[i + width - 1][1];
      for (let left = first; left >= 0; left--) {
        if (!joinsLeft(alphabet, left)) {
          for (let right = last; right <= points.length; right++) {
            if (!joinsRight(alphabet, right) && (left !== 0 || right !== points.length)) {
              yield text.slice(offsets[left], offsets[right]);
            }
            if (!punctuation.test(alphabet[right] ?? '')) break;
          }
        }
        if (!punctuation.test(alphabet[left - 1] ?? '')) break;
      }
    }
  }
}

function tokenCharacters(value: string) {
  return value.replace(/[^\x00-\x7f]/gu, char => /[\p{L}\p{M}]/u.test(char) ? 'a' : /\p{N}/u.test(char) ? '0' : ' ');
}

export function containsMirrorSecret(value: string) {
  return credential.test(value);
}

export function contactKeyName(value: string, mode: 'key' | 'legacyKey' = 'key') {
  const text = normalizeContact(value, mode);
  return contactKey.exec(text)?.[0] === text;
}

export function hasHandle(value: string, handles: ReadonlySet<string>, mode: 'known' | 'knownProse' | 'importLegacy' = 'known') {
  if (!handles.size) return false;
  const known = new Set([...handles].map(handle => normalizeContact(handle, mode)));
  if (spec.modes[mode].boundary === 'substring') {
    const text = normalizeContact(value, mode);
    return [...known].some(handle => text.includes(handle));
  }
  const text = normalizeContact(value, mode, true);
  const present = [...known].filter(handle => handle && text.includes(handle));
  if (!present.length) return false;
  const points = [...text];
  const alphabet = points.map(tokenAlphabet).join('');
  const offsets = new Map<number, number>();
  let offset = 0;
  points.forEach((point, index) => {
    offsets.set(offset, index);
    offset += point.length;
  });
  offsets.set(offset, points.length);
  for (const handle of present) {
    for (let at = text.indexOf(handle); at !== -1; at = text.indexOf(handle, at + handle.length)) {
      const first = offsets.get(at), last = offsets.get(at + handle.length);
      if (first !== undefined && last !== undefined && !joinsLeft(alphabet, first) && !joinsRight(alphabet, last)) return true;
    }
  }
  return false;
}

export function unsafeText(value: string, handles: ReadonlySet<string> = new Set()) {
  return containsMirrorSecret(value) ||
    contact.some(pattern => pattern.test(tokenCharacters(normalizeContact(value, 'contact', true)))) ||
    hasHandle(value, handles, 'knownProse');
}

export function hasProseHandle(value: string, handles: ReadonlySet<string>) {
  return hasHandle(value, handles, 'knownProse');
}
