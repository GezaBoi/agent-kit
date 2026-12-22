import { createHmac } from 'node:crypto';
import { lexicalSpans } from './board-contact.ts';
import { foldLabel } from './contract.ts';
import type { Sql } from './sql.ts';

const valueLimit = 4096;
const operationLimit = 65_536;
const byteLimit = 8 * 1024 * 1024;
const valueBytes = 128 * 1024;

export type Match = 'clear' | 'match' | 'incomplete';
export type ErasureText = Awaited<ReturnType<typeof erasureText>>;

export function labelDigest(key: string, org: string, label: string, modern = false) {
  const input = modern ? [2, org, label.normalize('NFKC').toLowerCase()] : [org, foldLabel(label)];
  const digest = createHmac('sha256', key).update(JSON.stringify(input)).digest('hex');
  return modern ? 'v2:' + digest : digest;
}

export async function erasureText(db: Sql, org: string, storedKey?: string) {
  const rows = await db.all('SELECT digest FROM erased_labels WHERE org = ?', org);
  const key = storedKey ?? (rows.length ? String((await db.get('SELECT key FROM erasure_key WHERE id = 1'))?.key) : '');
  const fingerprints = new Set(rows.map(row => String(row.digest)));
  const legacy = [...fingerprints].some(value => !value.startsWith('v2:'));
  const modern = [...fingerprints].some(value => value.startsWith('v2:'));
  let candidates = operationLimit;
  let bytes = byteLimit;
  const cache = new Map<string, Match>();

  function examine(value: string): Match {
    const size = Buffer.byteLength(value);
    if (size > valueBytes || bytes < size || candidates === 0) return 'incomplete';
    bytes -= size;
    let remaining = valueLimit;
    const forms = [
      ...(legacy ? [{ text: value, modern: false }] : []),
      ...(modern ? [{ text: value.normalize('NFKC').toLowerCase(), modern: true }] : []),
    ];
    function check(candidate: string, keyVersion: boolean): Match {
      const length = Buffer.byteLength(candidate);
      if (!remaining || !candidates || bytes < length) return 'incomplete';
      remaining--;
      candidates--;
      bytes -= length;
      return fingerprints.has(labelDigest(key, org, candidate, keyVersion)) ? 'match' : 'clear';
    }
    for (const form of forms) {
      const result = check(form.text, form.modern);
      if (result !== 'clear') return result;
    }
    const spans = forms.map(form => ({ ...form, tokens: lexicalSpans(form.text) }));
    const widthLimit = Math.max(...spans.map(form => form.tokens.length));
    for (let width = 1; width <= widthLimit; width++) {
      for (const { text, modern, tokens } of spans) {
        for (let start = 0; start + width <= tokens.length; start++) {
          const first = tokens[start][0], last = tokens[start + width - 1][1];
          if (first === 0 && last === text.length) continue;
          const result = check(text.slice(first, last), modern);
          if (result !== 'clear') return result;
        }
      }
    }
    return 'clear';
  }

  function match(value: string): Match {
    if (!fingerprints.size || !value) return 'clear';
    const saved = cache.get(value);
    if (saved) return saved;
    const result = examine(value);
    if (cache.size < valueLimit) cache.set(value, result);
    return result;
  }
  return { match, revision: rows.length };
}
