import { DatabaseSync } from 'node:sqlite';
import pg from 'pg';
import type { PoolClient } from 'pg';

type Parameter = string | number | null | Uint8Array;
export type Row = Record<string, Parameter>;

export interface Sql {
  run(statement: string, ...args: Parameter[]): Promise<void>;
  all(statement: string, ...args: Parameter[]): Promise<Row[]>;
  get(statement: string, ...args: Parameter[]): Promise<Row | undefined>;
  script(statement: string): Promise<void>;
}

export interface Engine {
  transaction<T>(write: boolean, action: (sql: Sql) => Promise<T>): Promise<T>;
  close(): Promise<void>;
}

function sqlite(path: string): Engine {
  const db = new DatabaseSync(path);
  db.exec('PRAGMA foreign_keys = ON; PRAGMA secure_delete = ON; PRAGMA busy_timeout = 5000;');
  const sql: Sql = {
    async run(statement, ...args) { db.prepare(statement).run(...args); },
    async all(statement, ...args) { return db.prepare(statement).all(...args) as Row[]; },
    async get(statement, ...args) { return db.prepare(statement).get(...args) as Row | undefined; },
    async script(statement) { db.exec(statement); },
  };
  let pending: Promise<unknown> = Promise.resolve();
  return {
    transaction<T>(write: boolean, action: (sql: Sql) => Promise<T>) {
      const current = pending.then(async () => {
        db.exec(write ? 'BEGIN IMMEDIATE' : 'BEGIN');
        try {
          const result = await action(sql);
          db.exec('COMMIT');
          return result;
        } catch (error) {
          db.exec('ROLLBACK');
          throw error;
        }
      });
      pending = current.catch(() => undefined);
      return current;
    },
    async close() {
      await pending;
      db.close();
    },
  };
}

function postgresSql(client: PoolClient): Sql {
  function query(statement: string, args: Parameter[]) {
    let index = 0;
    // Store statements use ? only for bind parameters. Data is always bound separately.
    return client.query<Row>(statement.replaceAll('?', () => '$' + ++index), args);
  }
  return {
    async run(statement, ...args) { await query(statement, args); },
    async all(statement, ...args) { return (await query(statement, args)).rows; },
    async get(statement, ...args) { return (await query(statement, args)).rows[0]; },
    async script(statement) { await client.query(statement); },
  };
}

function postgres(url: string): Engine {
  const pool = new pg.Pool({ connectionString: url, max: 4, connectionTimeoutMillis: 5000 });
  // An idle pool can report a lost connection outside the request that was using it.
  pool.on('error', () => process.stderr.write('PostgreSQL connection lost\n'));
  return {
    async transaction<T>(write: boolean, action: (sql: Sql) => Promise<T>) {
      const client = await pool.connect();
      let broken = false;
      try {
        await client.query(write ? 'BEGIN' : 'BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY');
        if (write) await client.query('SELECT pg_advisory_xact_lock(78170019375420)');
        const result = await action(postgresSql(client));
        await client.query('COMMIT');
        return result;
      } catch (error) {
        try {
          await client.query('ROLLBACK');
        } catch {
          broken = true;
        }
        throw error;
      } finally {
        client.release(broken);
      }
    },
    async close() { await pool.end(); },
  };
}

export type DatabaseConfig = { sqlite: string } | { postgres: string };

export function openEngine(config: DatabaseConfig): Engine {
  return 'postgres' in config ? postgres(config.postgres) : sqlite(config.sqlite);
}
