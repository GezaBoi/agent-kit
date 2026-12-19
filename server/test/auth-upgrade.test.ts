import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { digest } from '../src/auth-store.ts';
import { decompose } from '../src/board.ts';
import { normalize } from '../src/contract.ts';
import { BoardStore } from '../src/database.ts';
import { initialMigration } from '../src/migrations.ts';
import { openEngine } from '../src/sql.ts';
import type { DatabaseConfig } from '../src/sql.ts';
import { fixture } from './fixture.ts';
import { backends, testDatabase } from './storage.ts';

const scope = { org: 'org-alpha', project: 'project-beta' };
const owner = 'owner-id';
const member = 'member-id';
const first = { provider: 'oidc', instance: 'https://oidc.example.test', subject: 'verified-owner' } as const;
const legacy = { provider: 'github', instance: 'https://github.com', subject: '54321' } as const;

async function seedV1(config: DatabaseConfig, board: ReturnType<typeof fixture>) {
  const old = openEngine(config);
  try {
    await old.transaction(true, async db => {
      await db.script(initialMigration);
      await db.script('CREATE TABLE migrations (version INTEGER PRIMARY KEY); INSERT INTO migrations VALUES (1);');
      await db.run('INSERT INTO orgs VALUES (?)', scope.org);
      for (const [person, role] of [[owner, 'owner'], [member, 'admin']]) {
        await db.run('INSERT INTO persons (org, id, name) VALUES (?, ?, ?)', scope.org, person, role);
        await db.run('INSERT INTO org_members VALUES (?, ?, ?)', scope.org, person, role);
      }
      await db.run('INSERT INTO projects VALUES (?, ?, ?)', scope.org, scope.project, owner);
      for (const person of [owner, member]) {
        await db.run('INSERT INTO project_members VALUES (?, ?, ?)', scope.org, scope.project, person);
      }
      await db.run('INSERT INTO accounts VALUES (?, ?, ?, ?, ?, 1)', scope.org, member,
        legacy.provider, legacy.instance, legacy.subject);
      const { shape, records } = decompose(board, 'version-one');
      await db.run('INSERT INTO board_sources VALUES (?, ?, ?, ?)', scope.org, scope.project, 'version-one', shape);
      for (const { key, payload } of records.values()) {
        await db.run('INSERT INTO board_records VALUES (?, ?, ?, ?)', scope.org, scope.project, key, payload);
      }
    });
  } finally {
    await old.close();
  }
}

for (const backend of backends) {
  test(backend + ': populated v1 migration requires explicit verified owner binding and fresh enrollment', async t => {
    const temp = await mkdtemp(join(tmpdir(), 'work-board-upgrade-'));
    t.after(() => rm(temp, { recursive: true, force: true }));
    const config = await testDatabase(t, backend, join(temp, 'db.sqlite'));
    const board = fixture();
    await seedV1(config, board);
    const store = await BoardStore.open(config);
    t.after(() => store.close());
    const now = Date.now();
    assert.equal(await store.auth.signIn(scope, first, first, null, now), undefined);
    assert.equal(await store.auth.signIn(scope, first, first, null, now, member), undefined);
    assert.equal(await store.auth.signIn(scope, legacy, first, null, now, owner), undefined);
    const newSession = await store.auth.signIn(scope, first, first, null, now, owner);
    assert.ok(newSession);
    assert.equal((await store.auth.session(newSession, now))?.id, owner);
    assert.equal(await store.exportBoard(scope, owner, 'version-one'), normalize(board));

    assert.equal(await store.auth.issueInvite(scope, member, { id: owner }, now), undefined);
    assert.equal(await store.auth.issueInvite(scope, owner, { id: member }, now), undefined);
    await store.auth.changeMemberRole(scope.org, owner, member, 'member');
    const invite = await store.auth.issueInvite(scope, owner, { id: member }, now);
    assert.ok(invite);
    await store.auth.changeMemberRole(scope.org, owner, member, 'admin');
    assert.equal(await store.auth.signIn(scope, legacy, first, digest(invite.invite), now), undefined);
    await store.auth.changeMemberRole(scope.org, owner, member, 'member');
    const session = await store.auth.signIn(scope, legacy, first, digest(invite.invite), now);
    assert.ok(session);
    assert.equal((await store.auth.session(session, now))?.id, member);
    assert.equal(await store.auth.issueInvite(scope, owner, { id: member }, now), undefined);
    const replacement = { ...first, subject: 'replacement-owner' };
    assert.equal(await store.auth.signIn(scope, replacement, replacement, null, now, owner), undefined);
  });
}
