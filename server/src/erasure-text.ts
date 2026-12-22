import { createHmac } from 'node:crypto';
import { contactCandidates, erasureBudget, normalizeContact } from './board-contact.ts';
import type { Sql } from './sql.ts';

export type Match = 'clear' | 'match' | 'incomplete';
export type ErasureText = Awaited<ReturnType<typeof erasureText>>;

export function labelDigest(key: string, org: string, label: string, modern = false) {
  const normalized = normalizeContact(label, modern ? 'erasedModern' : 'erasedLegacy');
  const input = modern ? [2, org, normalized] : [org, normalized];
  const digest = createHmac('sha256', key).update(JSON.stringify(input)).digest('hex');
  return modern ? 'v2:' + digest : digest;
}

export async function erasureText(db: Sql, org: string, storedKey?: string) {
  const rows = await db.all('SELECT digest FROM erased_labels WHERE org = ?', org);
  const key = storedKey ?? (rows.length ? String((await db.get('SELECT key FROM erasure_key WHERE id = 1'))?.key) : '');
  const fingerprints = new Set(rows.map(row => String(row.digest)));
  const legacy = [...fingerprints].some(value => !value.startsWith('v2:'));
  const modern = [...fingerprints].some(value => value.startsWith('v2:'));
  let candidates = erasureBudget.operations;
  let bytes = erasureBudget.bytes;
  const cache = new Map<string, Match>();

  function examine(value: string): Match {
    const size = Buffer.byteLength(value);
    if (size > erasureBudget.valueBytes || bytes < size || candidates === 0) return 'incomplete';
    bytes -= size;
    let remaining = erasureBudget.perValue;
    const forms = [
      ...(legacy ? [{ values: contactCandidates(value, 'erasedLegacy'), modern: false }] : []),
      ...(modern ? [{ values: contactCandidates(value, 'erasedModern'), modern: true }] : []),
    ];
    function check(candidate: string, keyVersion: boolean): Match {
      const length = Buffer.byteLength(candidate);
      if (!remaining || !candidates || bytes < length) return 'incomplete';
      remaining--;
      candidates--;
      bytes -= length;
      return fingerprints.has(labelDigest(key, org, candidate, keyVersion)) ? 'match' : 'clear';
    }
    let examining = true;
    while (examining) {
      examining = false;
      for (const form of forms) {
        const next = form.values.next();
        if (next.done) continue;
        examining = true;
        const result = check(next.value, form.modern);
        if (result !== 'clear') return result;
      }
    }
    return 'clear';
  }

  function match(value: string): Match {
    if (!fingerprints.size || !value) return 'clear';
    const saved = cache.get(value);
    if (saved) return saved;
    const result = examine(value);
    if (cache.size < erasureBudget.perValue) cache.set(value, result);
    return result;
  }
  return { match, revision: rows.length };
}
