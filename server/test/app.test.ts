import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import { createApp } from '../src/app.ts';
import { configuration } from '../src/config.ts';
import { BoardStore } from '../src/database.ts';
import { fixture } from './fixture.ts';

test('startup guards keep direct fixtures on loopback and packaged mode behind login', async () => {
  assert.equal((await configuration({})).host, '127.0.0.1');
  await assert.rejects(configuration({ AGENT_KIT_HOST: '0.0.0.0' }), /invalid_local_exposure/);
  await assert.rejects(configuration({}, ['--packaged']), /invalid_local_exposure/);
  await assert.rejects(configuration({
    AGENT_KIT_MODE: 'public', AGENT_KIT_PUBLIC_ORIGIN: 'https://board.example.test',
    AGENT_KIT_FIRST_OWNER_PROVIDER: 'github', AGENT_KIT_FIRST_OWNER_SUBJECT: '12345',
  }), /login_provider_required/);
  await assert.rejects(configuration({}, ['--cloudron']), /cloudron_database_required/);
  const hosted = await configuration({
    CLOUDRON_POSTGRESQL_URL: 'postgresql://fixture@postgres/fixture',
    CLOUDRON_APP_ORIGIN: 'https://board.example.test', CLOUDRON_OIDC_ISSUER: 'https://oidc.example.test',
    CLOUDRON_OIDC_CLIENT_ID: 'fixture-client', CLOUDRON_OIDC_CLIENT_SECRET: 'placeholder',
    AGENT_KIT_FIRST_OWNER_PROVIDER: 'oidc', AGENT_KIT_FIRST_OWNER_SUBJECT: 'fixture-owner',
  }, ['--cloudron']);
  assert.equal(hosted.mode, 'cloudron');
  assert.equal(hosted.fixtures, false);
  const manifest = JSON.parse(await readFile(new URL('../CloudronManifest.json', import.meta.url), 'utf8'));
  assert.equal(manifest.httpPort, 8080);
  assert.equal(manifest.healthCheckPath, '/health');
  assert.deepEqual(manifest.addons.oidc, { loginRedirectUri: '/auth/oidc/callback' });
  assert.deepEqual(manifest.addons.postgresql, {});
  assert.deepEqual(manifest.addons.localstorage, {});
});

test('direct fixtures require a startup flag and a marker, and ignore request viewer overrides', async t => {
  const store = await BoardStore.open();
  t.after(() => store.close());
  const scope = { org: 'org-alpha', project: 'project-beta' };
  const id = 'owner-id';
  await store.ensureFixture(scope, id);
  const other = { org: 'org-other', project: scope.project };
  const otherViewer = await store.createOrganization(other.org, 'owner');
  await store.createProject(other, otherViewer, otherViewer);
  const options = { store, fixtureViewer: id };
  const locked = await createApp({ ...options, fixtures: false });
  const marked = await createApp({ ...options, fixtures: true });
  t.after(async () => { await locked.close(); await marked.close(); });
  const endpoint = '/orgs/org-alpha/projects/project-beta/boards/source';
  const override = {
    headers: { 'x-viewer': otherViewer, cookie: 'viewer=' + otherViewer },
    query: { viewer: otherViewer },
  };
  assert.equal((await locked.inject({
    method: 'PUT', url: endpoint, payload: { fixture: true, board: fixture() }, ...override,
  })).statusCode, 403);
  assert.equal((await marked.inject({
    method: 'PUT', url: endpoint, payload: { board: fixture() }, ...override,
  })).statusCode, 403);
  assert.equal((await marked.inject({
    method: 'PUT', url: endpoint, payload: { fixture: true, board: fixture(), viewer: otherViewer }, ...override,
  })).statusCode, 200);
  assert.equal((await marked.inject({ url: endpoint, ...override })).statusCode, 200);
  assert.equal((await marked.inject({
    url: endpoint.replace('org-alpha', 'org-other'), ...override,
  })).statusCode, 404);
});
