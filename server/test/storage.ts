import { randomUUID } from 'node:crypto';
import type { TestContext } from 'node:test';
import pg from 'pg';
import { BoardStore } from '../src/database.ts';

type Backend = 'sqlite' | 'postgres';
const postgres = process.env.AGENT_KIT_TEST_POSTGRES_URL;
export const backends: Backend[] = postgres ? ['sqlite', 'postgres'] : ['sqlite'];

export async function openTestStore(t: TestContext, backend: Backend) {
  if (backend === 'sqlite') {
    const store = await BoardStore.open();
    t.after(() => store.close());
    return store;
  }
  if (!postgres) throw new Error('test PostgreSQL URL required');
  const pool = new pg.Pool({ connectionString: postgres });
  const schema = 'test_' + randomUUID().replaceAll('-', '');
  await pool.query('CREATE SCHEMA ' + schema);
  t.after(async () => {
    await pool.query('DROP SCHEMA ' + schema + ' CASCADE');
    await pool.end();
  });
  const url = new URL(postgres);
  url.searchParams.set('options', '-c search_path=' + schema);
  const store = await BoardStore.open({ postgres: url.toString() });
  // Close the store before the schema cleanup, including on assertion failures.
  t.after(() => store.close());
  return store;
}
