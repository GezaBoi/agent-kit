import { mkdir } from 'node:fs/promises';
import { dirname } from 'node:path';
import { createApp } from './app.ts';
import { listener } from './config.ts';
import { BoardStore } from './database.ts';

async function start() {
  const config = listener(process.env);
  const url = process.env.CLOUDRON_POSTGRESQL_URL ?? process.env.DATABASE_URL;
  const sqlite = process.env.AGENT_KIT_SQLITE_PATH ?? ':memory:';
  if (!url && sqlite !== ':memory:') await mkdir(dirname(sqlite), { recursive: true, mode: 0o700 });
  const store = await BoardStore.open(url ? { postgres: url } : { sqlite });
  const fixture = { org: 'org-alpha', project: 'project-beta' };
  const id = 'owner-id';
  try {
    if (config.fixtures) await store.ensureFixture(fixture, id);
    const app = createApp({
      store, fixtures: config.fixtures, viewer: async () => ({ id }), canImport: async () => false,
    });
    let stopping = false;
    const stop = async () => {
      if (stopping) return;
      stopping = true;
      try {
        await app.close();
        await store.close();
      } catch {
        process.exitCode = 1;
      }
    };
    await app.listen({ host: config.host, port: config.port });
    process.once('SIGINT', stop);
    process.once('SIGTERM', stop);
  } catch (error) {
    await store.close();
    throw error;
  }
}

start().catch(() => {
  process.stderr.write('Work Board server startup failed. Check mode, login configuration and database availability.\n');
  process.exitCode = 1;
});
