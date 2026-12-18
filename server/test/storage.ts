import { randomUUID } from 'node:crypto';
import type { TestContext } from 'node:test';
import pg from 'pg';
import { BoardStore } from '../src/database.ts';
import type { DatabaseConfig } from '../src/sql.ts';

type Backend = 'sqlite' | 'postgres';
const postgres = process.env.AGENT_KIT_TEST_POSTGRES_URL;
export const backends: Backend[] = postgres ? ['sqlite', 'postgres'] : ['sqlite'];

export async function testDatabase(t: TestContext, backend: Backend, sqlite = ':memory:'): Promise<DatabaseConfig> {
  if (backend === 'sqlite') return { sqlite };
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
  return { postgres: url.toString() };
}

export async function openTestStore(t: TestContext, backend: Backend) {
  const store = await BoardStore.open(await testDatabase(t, backend));
  t.after(() => store.close());
  return store;
}
