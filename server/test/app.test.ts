import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import { createApp } from '../src/app.ts';
import { listener } from '../src/config.ts';
import { BoardStore } from '../src/database.ts';
import { fixture } from './fixture.ts';

test('startup guards keep direct fixtures on loopback and packaged mode behind login', async () => {
  assert.equal(listener({}).host, '127.0.0.1');
  assert.throws(() => listener({ AGENT_KIT_HOST: '0.0.0.0' }), /invalid_local_exposure/);
  assert.throws(() => listener({ AGENT_KIT_PACKAGED: '1' }), /invalid_local_exposure/);
  assert.throws(() => listener({ AGENT_KIT_MODE: 'proxy' }), /auth_proxy_required/);
  assert.throws(() => listener({
    AGENT_KIT_MODE: 'cloudron', AGENT_KIT_AUTH_PROXY: '1',
  }), /cloudron_database_required/);
  const manifest = JSON.parse(await readFile(new URL('../CloudronManifest.json', import.meta.url), 'utf8'));
  assert.equal(manifest.httpPort, 8080);
  assert.equal(manifest.healthCheckPath, '/health');
  assert.deepEqual(manifest.addons.proxyAuth, { path: '/' });
  assert.deepEqual(manifest.addons.postgresql, {});
  assert.deepEqual(manifest.addons.localstorage, {});
});

test('packaged fixtures require a startup flag and a marker, and ignore request viewer overrides', async t => {
  const store = await BoardStore.open();
  t.after(() => store.close());
  const scope = { org: 'org-alpha', project: 'project-beta' };
  const id = 'owner-id';
  await store.ensureFixture(scope, id);
  const other = { org: 'org-other', project: scope.project };
  const otherViewer = await store.createOrganization(other.org, 'owner');
  await store.createProject(other, otherViewer, otherViewer);
  const options = { store, viewer: async () => ({ id }), canImport: async () => false };
  const locked = createApp({ ...options, fixtures: false });
  const marked = createApp({ ...options, fixtures: true });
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
