import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { isBoard, normalize } from '../src/contract.ts';
import type { JsonObject } from '../src/contract.ts';
import { BoardStore } from '../src/database.ts';
import { fixture, historicalActors } from './fixture.ts';
import { backends, openTestStore } from './storage.ts';

const scope = { org: 'org-alpha', project: 'project-beta' };
const viewer = 'owner-id';
async function setup(store: BoardStore) {
  await store.createOrganization(scope.org, 'owner', viewer);
  await store.createProject(scope, viewer, viewer);
}

function item(board: JsonObject): JsonObject {
  return (board.items as Record<string, JsonObject>)['deliverable-beta'];
}

test('Board read contract accepts historical actors and validates preview origin when present', () => {
  const board = historicalActors();
  assert.ok(isBoard(board));
  const preview = (item(board).questions as JsonObject[])[0].preview as JsonObject;
  preview.origin = { host: 'fixture-install', repository: 'fixture-repository' };
  assert.ok(isBoard(board));
  preview.origin = { host: 'fixture-install' };
  assert.equal(isBoard(board), false);
});

for (const backend of backends) {
  test(backend + ': round trips across board styles and source idempotence', async t => {
    const store = await openTestStore(t, backend);
    await setup(store);
    for (const style of ['orchestrator', 'project', 'kit'] as const) {
      const current = { ...scope, project: style };
      await store.createProject(current, viewer, viewer);
      const board = fixture(style);
      const first = await store.importBoard(current, viewer, 'machine-alpha', board);
      assert.equal(first.added, style === 'orchestrator' ? 4 : 5);
      assert.equal(await store.exportBoard(current, viewer, 'machine-alpha'), normalize(board));
      assert.deepEqual(await store.importBoard(current, viewer, 'machine-alpha', board), { added: 0 });
      assert.deepEqual(await store.importBoard(current, viewer, 'machine-beta', board), { added: 0 });
      assert.equal(await store.exportBoard(current, viewer, 'machine-beta'), normalize(board));
    }
  });

  test(backend + ': conflict rolls back new records, and query access is membership-scoped', async t => {
    const store = await openTestStore(t, backend);
    await setup(store);
    const board = fixture();
    await store.importBoard(scope, viewer, 'machine-alpha', board);
    const changed = fixture();
    item(changed).title = 'Conflicting edit';
    (changed.goals as JsonObject)['goal-new'] = {
      ...(changed.goals as Record<string, JsonObject>)['goal-beta'], id: 'goal-new', global_id: 'new-id',
    };
    await assert.rejects(store.importBoard(scope, viewer, 'machine-beta', changed), {
      message: 'board_conflict', keys: ['["global","item-id"]'],
    });
    await assert.rejects(store.exportBoard(scope, viewer, 'machine-beta'), { code: 'not_found' });
    item(changed).title = item(board).title;
    assert.deepEqual(await store.importBoard(scope, viewer, 'machine-beta', changed), { added: 1 });
    const admin = await store.createPerson(scope.org, viewer, 'admin');
    await store.setOrgMember(scope.org, viewer, admin, 'admin');
    const foreign = await store.createOrganization('org-other', 'other');
    for (const unauthorised of [admin, foreign]) {
      await assert.rejects(store.exportBoard(scope, unauthorised, 'machine-alpha'), { code: 'not_found' });
      await assert.rejects(store.importBoard(scope, unauthorised, 'machine-alpha', changed), { code: 'not_found' });
    }
  });

  test(backend + ': credential rejection and tombstone erasure apply to records and replays', async t => {
    const store = await openTestStore(t, backend);
    await setup(store);
    const partner = await store.createPerson(scope.org, viewer, 'partner', 'partner-id');
    const other = await store.createPerson(scope.org, viewer, 'retired label', 'old-id');
    await store.addAccount(scope.org, viewer, partner, {
      type: 'example', instance: 'test', handle: 'partner_contact', verified: true,
    });
    const board = fixture('kit');
    const question = (item(board).questions as JsonObject[])[0];
    (question.answer as JsonObject).by_identity = { kind: 'person', id: other, name: 'display copy' };
    for (const ext of [
      { 'x-fixture': [{ nested: { sessionToken: 'placeholder' } }] },
      { 'x-fixture': [{ nested: { handle: 'placeholder' } }] },
      { 'x-fixture': { notes: 'Use partner_contact to reach the recipient' } },
    ]) {
      await assert.rejects(store.importBoard(scope, viewer, 'bad', { ...board, ext }), { code: 'unsafe_board' });
    }
    await assert.rejects(store.importBoard(scope, viewer, 'bad', {
      ...board, unknown: [{ credentials: 'placeholder' }],
    }), { code: 'unsafe_board' });
    await store.importBoard(scope, viewer, 'machine-alpha', board);
    await store.mergePerson(scope.org, viewer, other, partner);
    await store.deletePerson(scope.org, viewer, partner);
    const clean = await store.exportBoard(scope, viewer, 'machine-alpha');
    assert.doesNotMatch(clean, /"partner"|retired label|display copy|partner_contact/);
    const answer = ((item(JSON.parse(clean)).questions as JsonObject[])[0].answer as JsonObject);
    assert.deepEqual(answer.by_identity, { id: 'old-id', kind: 'person' });
    assert.equal(answer.by, 'deleted person');
    assert.equal((await store.resolve(scope, viewer, 'retired label')).kind, 'deleted');
    assert.deepEqual(await store.importBoard(scope, viewer, 'machine-alpha', board), { added: 0 });
    assert.equal(await store.exportBoard(scope, viewer, 'machine-alpha'), clean);
  });
}

test('SQLite file persists across reopen and transfers to PostgreSQL by board export', async t => {
  const temp = await mkdtemp(join(tmpdir(), 'work-board-test-'));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const db = { sqlite: join(temp, 'storage.sqlite') };
  const writer = await BoardStore.open(db);
  const board = fixture('kit');
  try {
    await setup(writer);
    await writer.importBoard(scope, viewer, 'machine-alpha', board);
  } finally {
    await writer.close();
  }
  const reader = await BoardStore.open(db);
  const exported = await reader.exportBoard(scope, viewer, 'machine-alpha').finally(() => reader.close());
  assert.equal(exported, normalize(board));
  if (backends.includes('postgres')) {
    const postgres = await openTestStore(t, 'postgres');
    await setup(postgres);
    await postgres.importBoard(scope, viewer, 'machine-alpha', JSON.parse(exported));
    assert.equal(await postgres.exportBoard(scope, viewer, 'machine-alpha'), exported);
  }
});

for (const backend of backends) {
  test(backend + ': erasure traverses repository metadata and preserves constrained states', async t => {
    const store = await openTestStore(t, backend);
    await setup(store);
    const person = await store.createPerson(scope.org, viewer, 'building', 'person-building');
    const board = fixture('kit');
    const repository = board.repository as JsonObject;
    repository.project_owner = 'display copy';
    repository.project_owner_identity = { kind: 'person', id: person, name: 'display copy' };
    item(board)._lifecycle = { at: '2026-01-02T03:04:05Z', agent: null, text: 'Updated', stage: 'building' };
    await store.importBoard(scope, viewer, 'first', board);
    await store.deletePerson(scope.org, viewer, person);
    const scrubbed = JSON.parse(await store.exportBoard(scope, viewer, 'first'));
    assert.equal(scrubbed.repository.project_owner, 'deleted person');
    assert.deepEqual(scrubbed.repository.project_owner_identity, { id: person, kind: 'person' });
    assert.equal(scrubbed.items['deliverable-beta']._lifecycle.stage, 'building');
    assert.deepEqual(await store.importBoard(scope, viewer, 'first', board), { added: 0 });
  });

  test(backend + ': adding a contact later checks existing source identifiers', async t => {
    const store = await openTestStore(t, backend);
    await setup(store);
    const person = await store.createPerson(scope.org, viewer, 'member');
    await store.importBoard(scope, viewer, 'fixture-contact-source', fixture());
    await assert.rejects(store.addAccount(scope.org, viewer, person, {
      type: 'example', instance: 'test', handle: 'fixture-contact', verified: true,
    }), { code: 'unsafe_board' });
  });
}

for (const backend of backends) {
  test(backend + ': legacy q-N labels are source and item scoped without inventing exported IDs', async t => {
    const store = await openTestStore(t, backend);
    await setup(store);
    const board = fixture('orchestrator');
    const first = item(board);
    for (const record of [first, first.owner_wait, (first.questions as JsonObject[])[0],
      (first.questions as JsonObject[])[0].answer] as JsonObject[]) {
      delete record.global_id;
      delete record.origin;
    }
    const second = structuredClone(first);
    second.deliverable = 'second-deliverable';
    (board.items as JsonObject)['second-deliverable'] = second;
    const question = (second.questions as JsonObject[])[0];
    question.asked_by = 'unknown legacy name';
    assert.deepEqual(await store.importBoard(scope, viewer, 'legacy-source', board), { added: 8 });
    assert.deepEqual(await store.importBoard(scope, viewer, 'legacy-source', board), { added: 0 });
    assert.equal(await store.exportBoard(scope, viewer, 'legacy-source'), normalize(board));
    assert.deepEqual(await store.resolve(scope, viewer, 'unknown legacy name'), {
      kind: 'unresolved', label: 'needs identity', reference: 'unknown legacy name',
    });
  });
}
