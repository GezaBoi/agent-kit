import { createHmac } from 'node:crypto';
import { erasureBudget, normalizeContact, scanErasedCandidates, type Match } from './board-contact.ts';
import type { Sql } from './sql.ts';

export type { Match } from './board-contact.ts';
export type ErasureText = Awaited<ReturnType<typeof erasureText>>;

export function labelDigest(key: string, org: string, label: string, modern = false) {
  const normalized = normalizeContact(label, modern ? 'erasedModern' : 'erasedLegacy');
  return normalizedDigest(key, org, normalized, modern);
}

function normalizedDigest(key: string, org: string, normalized: string, modern: boolean) {
  const input = modern ? [2, org, normalized] : [org, normalized];
  const digest = createHmac('sha256', key).update(JSON.stringify(input)).digest('hex');
  return modern ? 'v2:' + digest : digest;
}

export async function erasureText(db: Sql, org: string, storedKey?: string) {
  const rows = await db.all('SELECT digest FROM erased_labels WHERE org = ?', org);
  const key = storedKey ?? (rows.length ? String((await db.get('SELECT key FROM erasure_key WHERE id = 1'))?.key) : '');
  const fingerprints = new Set(rows.map(row => String(row.digest)));
  const modes = [
    ...([...fingerprints].some(value => !value.startsWith('v2:')) ? ['erasedLegacy'] as const : []),
    ...([...fingerprints].some(value => value.startsWith('v2:')) ? ['erasedModern'] as const : []),
  ];
  const work = { operations: erasureBudget.operations, bytes: erasureBudget.bytes };
  const cache = new Map<string, Match>();

  function match(value: string): Match {
    if (!fingerprints.size || !value) return 'clear';
    const saved = cache.get(value);
    if (saved) return saved;
    const result = scanErasedCandidates(value, modes, (normalized, mode) =>
      fingerprints.has(normalizedDigest(key, org, normalized, mode === 'erasedModern')), work);
    if (cache.size < erasureBudget.perValue) cache.set(value, result);
    return result;
  }
  return { match, revision: rows.length };
}
