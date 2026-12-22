import { readFileSync } from 'node:fs';

const spec = JSON.parse(readFileSync(new URL('../../tools/board-contact.json', import.meta.url), 'utf8')) as {
  code: string[]; contact: string[]; contactKey: string; joiners: string;
};
const code = spec.code.map(pattern => new RegExp(pattern, 'gm'));
const contact = spec.contact.map(pattern => new RegExp(pattern, 'i'));
const contactKey = new RegExp(spec.contactKey, 'i');
const word = /[\p{L}\p{M}\p{N}_]/u;
const mirrorSecret = /akm_[A-Za-z0-9_-]{43}/u;

function tokenCharacters(value: string) {
  return value.replace(/[^\x00-\x7f]/gu, char => /[\p{L}\p{M}]/u.test(char) ? 'a' : /\p{N}/u.test(char) ? '0' : ' ');
}

export function contactKeyName(value: string) {
  return contactKey.test(value.normalize('NFKC'));
}

export function hasHandle(value: string, handles: ReadonlySet<string>) {
  const text = value.normalize('NFKC').toLowerCase();
  const characters = [...text];
  function joined(index: number, step: number) {
    return word.test(characters[index] ?? '') ||
      (!!characters[index] && spec.joiners.includes(characters[index]) && word.test(characters[index + step] ?? ''));
  }
  for (const handle of handles) {
    const candidate = handle.normalize('NFKC').toLowerCase();
    if (!candidate) continue;
    for (let at = text.indexOf(candidate); at !== -1; at = text.indexOf(candidate, at + candidate.length)) {
      const first = [...text.slice(0, at)].length;
      const last = first + [...candidate].length;
      if (!joined(first - 1, -1) && !joined(last, 1)) return true;
    }
  }
  return false;
}

export function unsafeText(value: string, handles: ReadonlySet<string> = new Set()) {
  if (mirrorSecret.test(value)) return true;
  const normalized = prose(value);
  const characters = tokenCharacters(normalized);
  return contact.some(pattern => pattern.test(characters)) || hasHandle(normalized, handles);
}

function prose(value: string) {
  return code.reduce((text, pattern) => text.replace(pattern, ' '), value.normalize('NFKC'));
}

export function hasProseHandle(value: string, handles: ReadonlySet<string>) {
  return hasHandle(prose(value), handles);
}
