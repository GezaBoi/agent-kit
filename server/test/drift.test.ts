import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { copyFile, mkdir, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

test('type drift check fails on edited generated output and on schema changes', async t => {
  const temp = await mkdtemp(join(tmpdir(), 'work-board-schema-test-'));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const files = ['schemas/work-board.schema.json', 'server/src/board.generated.ts', 'server/scripts/generate.mjs'];
  for (const file of files) {
    await mkdir(dirname(join(temp, file)), { recursive: true });
    await copyFile(new URL('../../' + file, import.meta.url), join(temp, file));
  }
  await symlink(fileURLToPath(new URL('../node_modules', import.meta.url)), join(temp, 'server/node_modules'), 'dir');
  const check = () => spawnSync(process.execPath, ['server/scripts/generate.mjs', '--check'], {
    cwd: temp, encoding: 'utf8',
  });
  assert.equal(check().status, 0);
  const output = join(temp, files[1]);
  const initial = await readFile(output, 'utf8');
  await writeFile(output, initial + '// changed\n');
  assert.match(check().stderr, /Work Board types are stale/);
  await writeFile(output, initial);
  const schema = join(temp, files[0]);
  const document = JSON.parse(await readFile(schema, 'utf8'));
  document.$defs.GlobalId.minLength = 2;
  await writeFile(schema, JSON.stringify(document));
  assert.match(check().stderr, /Work Board types are stale/);
});
