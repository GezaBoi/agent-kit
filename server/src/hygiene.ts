import { hasHandle } from './board-contact.ts';
import { unsafeField } from './contract.ts';
import type { Sql } from './sql.ts';

export async function boardHasHandle(db: Sql, org: string, handle: string): Promise<boolean> {
  const sources = await db.all('SELECT source, shape FROM board_sources WHERE org = ?', org);
  const records = await db.all('SELECT payload FROM board_records WHERE org = ?', org);
  const handles = new Set([handle]);
  return sources.some(row => hasHandle(String(row.source), handles, 'importLegacy') ||
    unsafeField(JSON.parse(String(row.shape)), handles)) ||
    records.some(row => unsafeField(JSON.parse(String(row.payload)), handles));
}
