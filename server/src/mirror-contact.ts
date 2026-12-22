import { hasContactDetails } from './contract.ts';
import type { Sql } from './sql.ts';

export async function organizationHandles(db: Sql, org: string) {
  return new Set((await db.all('SELECT handle FROM accounts WHERE org = ?', org)).map(row => String(row.handle)));
}

export function publicDisplayName(name: string, handles: ReadonlySet<string>) {
  return hasContactDetails(name, handles) ? 'Name withheld' : name;
}
