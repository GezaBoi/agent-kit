import { readFileSync } from 'node:fs';

type ErasedMode = 'erasedLegacy' | 'erasedModern';
type Mode = 'contact' | 'key' | 'legacyKey' | 'known' | 'knownProse' | 'importLegacy' | 'legacyLabel' | ErasedMode;
type Rule = { form?: 'NFC' | 'NFKC'; fold?: boolean; original?: boolean; code?: boolean; boundary: string;
  equivalents?: Record<string, string> };

const spec = JSON.parse(readFileSync(new URL('../../tools/board-contact.json', import.meta.url), 'utf8')) as {
  lineBreaks: string[]; lineCode: string; inlineCode: string[]; contact: string[]; contactKey: string; credential: string;
  grammar: { wordCategories: string; wordCharacters: string; edgeCategories: string; joiners: string;
    wordRun: string; isolatedEdges: string; isolatedSpans: 'contiguous'; edge: string; boundaryWidth: number; leftJoin: string; rightJoin: string };
  modes: Record<Mode, Rule>;
  erasureBudget: { perValue: number; operations: number; bytes: number; valueBytes: number };
};
const lineBreak = new RegExp('(' + spec.lineBreaks.join('|') + ')', 'u');
const lineCode = new RegExp(spec.lineCode, 'u');
const inlineCode = spec.inlineCode.map(pattern => new RegExp(pattern, 'g'));
const contact = spec.contact.map(pattern => new RegExp(pattern, 'i'));
const contactKey = new RegExp(spec.contactKey, 'i');
const credential = new RegExp(spec.credential, 'u');
const { grammar } = spec;
const word = new RegExp('[' + [...grammar.wordCategories].map(category => '\\p{' + category + '}').join('') + ']', 'u');
const edge = new RegExp('[' + [...grammar.edgeCategories].map(category => '\\p{' + category + '}').join('') + ']', 'u');
const wordRun = new RegExp(grammar.wordRun, 'g');
const isolatedEdges = new RegExp(grammar.isolatedEdges, 'g');
const leftJoin = new RegExp(grammar.leftJoin), rightJoin = new RegExp(grammar.rightJoin);
const punctuation = new RegExp(grammar.edge);

export const erasureBudget = spec.erasureBudget;

export function normalizeContact(value: string, mode: Mode, source = false) {
  const { form, fold, code: strip, original, equivalents } = spec.modes[mode];
  if (source && original) return value;
  let text = form ? value.normalize(form) : value;
  if (source && strip) {
    text = text.split(lineBreak).map((part, index) =>
      index % 2 === 0 && lineCode.exec(part)?.[0] === part ? ' ' : part).join('');
    for (const code of inlineCode) text = text.replace(code, ' ');
  }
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

// Attempt the whole value, isolated punctuation spans, then mixed token spans.
export function* contactCandidates(value: string, mode: Mode): Generator<string> {
  const text = normalizeContact(value, mode, true);
  if (!text) return;
  const points = [...text];
  yield text;
  if (spec.modes[mode].boundary !== 'token') return;
  const alphabet = points.map(tokenAlphabet).join('');
  const offsets = [0];
  for (const point of points) offsets.push(offsets.at(-1)! + point.length);
  const spans = (pattern: RegExp) => [...alphabet.matchAll(pattern)]
    .map(match => [match.index, match.index + match[0].length] as const);
  const isolated = spans(isolatedEdges);
  if (grammar.isolatedSpans === 'contiguous') {
    for (const [first, last] of isolated) {
      // The token pass covers the full run. Attempt every proper inner span.
      for (let width = 1; width < last - first; width++) {
        for (let start = first; start + width <= last; start++) {
          const end = start + width;
          if (!joinsLeft(alphabet, start) && !joinsRight(alphabet, end)) {
            yield text.slice(offsets[start], offsets[end]);
          }
        }
      }
    }
  }
  const tokens = [...spans(wordRun), ...isolated].sort((a, b) => a[0] - b[0]);
  for (let width = 1; width <= tokens.length; width++) {
    for (let i = 0; i + width <= tokens.length; i++) {
      const first = tokens[i][0], last = tokens[i + width - 1][1];
      for (let left = first; left >= 0; left--) {
        if (!joinsLeft(alphabet, left)) {
          for (let right = last; right <= points.length; right++) {
            if (!joinsRight(alphabet, right)) {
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

export type Match = 'clear' | 'match' | 'incomplete';

export function scanErasedCandidates(value: string, modes: readonly ErasedMode[],
  membership: (normalized: string, mode: ErasedMode) => boolean, work: { operations: number; bytes: number }): Match {
  const size = Buffer.byteLength(value);
  if (size > erasureBudget.valueBytes || work.bytes < size || !work.operations) return 'incomplete';
  work.bytes -= size;
  let remaining = erasureBudget.perValue;
  const forms = modes.map(mode => ({ mode, values: contactCandidates(value, mode), seen: new Set<string>(), done: false }));
  while (forms.some(form => !form.done)) {
    for (const form of forms) {
      if (form.done) continue;
      const next = form.values.next();
      if (next.done) {
        form.done = true;
        continue;
      }
      const length = Buffer.byteLength(next.value);
      if (!remaining || !work.operations || work.bytes < length) return 'incomplete';
      remaining--;
      work.operations--;
      work.bytes -= length;
      const normalized = normalizeContact(next.value, form.mode);
      if (form.seen.has(normalized)) continue;
      form.seen.add(normalized);
      if (membership(normalized, form.mode)) return 'match';
    }
  }
  return 'clear';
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
