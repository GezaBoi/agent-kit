import assert from 'node:assert/strict';
import { test } from 'node:test';
import { openTestStore, backends } from './storage.ts';

for (const backend of backends) {
test(backend + ': identity resolution, project owner changes, merges and erasure', async t => {
  const store = await openTestStore(t, backend);
  const scope = { org: 'org-alpha', project: 'project-beta' };
  const owner = await store.createOrganization(scope.org, 'owner', 'owner-id');
  const partner = await store.createPerson(scope.org, owner, 'partner', 'partner-id');
  const duplicate = await store.createPerson(scope.org, owner, 'duplicate', 'duplicate-id');
  const duplicateAgain = await store.createPerson(scope.org, owner, 'duplicate two', 'duplicate-two-id');
  await store.setOrgMember(scope.org, owner, partner, 'member');
  await store.createProject(scope, owner, owner);
  await store.setProjectMember(scope, owner, partner, true);
  await store.addAlias(scope.org, owner, partner, 'alias for partner');
  await store.addAccount(scope.org, owner, partner, { type: 'example', instance: 'test', handle: 'partner_contact', verified: true });
  const ownerRole = { kind: 'role', role: 'owner' } as const;
  const person = { kind: 'person', id: owner } as const;
  assert.equal(await store.waitingOnViewer(scope, owner, ownerRole), true);
  await store.setProjectOwner(scope, owner, partner);
  assert.equal(await store.waitingOnViewer(scope, owner, ownerRole), false);
  assert.equal(await store.waitingOnViewer(scope, partner, ownerRole), true);
  assert.equal(await store.waitingOnViewer(scope, owner, person), true);
  assert.equal(await store.waitingOnViewer(scope, partner, {
    kind: 'agent', host: 'host-alpha', id: 'agent-id', on_behalf_of: { kind: 'person', id: partner },
  }), true);
  assert.equal(await store.waitingOnViewer(scope, partner, { kind: 'legacy', raw: 'alias for partner' }), true);
  assert.equal(await store.waitingOnViewer(scope, owner, { kind: 'owner', name: 'owner' }), true);
  assert.deepEqual(await store.resolve(scope, owner, 'unknown'), {
    kind: 'unresolved', label: 'needs identity', reference: 'unknown',
  });
  await assert.rejects(store.listAccounts(scope.org, partner, partner), { code: 'forbidden' });
  await assert.rejects(store.mergePerson(scope.org, owner, owner, partner), { code: 'role_conflict' });
  await store.mergePerson(scope.org, owner, duplicate, duplicateAgain);
  await store.mergePerson(scope.org, owner, duplicateAgain, partner);
  await store.mergePerson(scope.org, owner, duplicate, partner);
  const old = { kind: 'person', id: duplicate } as const;
  assert.deepEqual(await store.resolve(scope, owner, old), { kind: 'person', id: partner, label: 'partner' });
  await store.deletePerson(scope.org, owner, partner);
  assert.deepEqual(await store.resolve(scope, owner, old), { kind: 'deleted', id: partner, label: 'deleted person' });
  assert.deepEqual(await store.listAccounts(scope.org, owner, partner), []);
  await assert.rejects(store.resolve(scope, partner, old), { code: 'not_found' });
});

test(backend + ': data access checks project membership even for org administrators', async t => {
  const store = await openTestStore(t, backend);
  const beta = { org: 'org-alpha', project: 'project-beta' };
  const gamma = { org: 'org-alpha', project: 'project-gamma' };
  const other = { org: 'org-other', project: 'project-beta' };
  const owner = await store.createOrganization(beta.org, 'owner', 'owner-id');
  const admin = await store.createPerson(beta.org, owner, 'admin', 'admin-id');
  const otherOwner = await store.createOrganization(other.org, 'other owner', 'other-id');
  await store.setOrgMember(beta.org, owner, admin, 'admin');
  await store.createProject(beta, owner, owner);
  await store.createProject(gamma, owner, owner);
  await store.createProject(other, otherOwner, otherOwner);
  await store.setProjectMember(beta, owner, admin, true);
  const reference = { kind: 'person', id: owner } as const;
  assert.equal((await store.resolve(beta, admin, reference)).kind, 'person');
  await assert.rejects(store.resolve(gamma, admin, reference), { code: 'not_found' });
  await assert.rejects(store.resolve(other, admin, reference), { code: 'not_found' });
  await assert.rejects(store.mergePerson(beta.org, owner, otherOwner, admin), { code: 'inactive_person' });
  await store.setProjectMember(beta, owner, admin, false);
  await assert.rejects(store.resolve(beta, admin, reference), { code: 'not_found' });
});
}

for (const backend of backends) {
  test(backend + ': Unicode aliases normalize consistently and ambiguous labels stay unresolved', async t => {
    const store = await openTestStore(t, backend);
    const scope = { org: 'org-alpha', project: 'project-beta' };
    const owner = await store.createOrganization(scope.org, 'owner');
    await store.createProject(scope, owner, owner);
    const member = await store.createPerson(scope.org, owner, 'member');
    await store.addAlias(scope.org, owner, member, 'Équipe');
    assert.equal((await store.resolve(scope, owner, 'E\u0301QUIPE')).kind, 'person');
    await store.addAlias(scope.org, owner, owner, 'équipe');
    assert.equal((await store.resolve(scope, owner, 'ÉQUIPE')).kind, 'unresolved');
  });
}
