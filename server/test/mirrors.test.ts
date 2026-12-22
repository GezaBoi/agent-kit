import assert from 'node:assert/strict';
import { createHash, randomUUID } from 'node:crypto';
import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { test } from 'node:test';
import { createApp } from '../src/app.ts';
import { createAuth } from '../src/auth.ts';
import type { JsonObject } from '../src/contract.ts';
import { mirrorBodyLimit, mirrorRecordLimit } from '../src/mirrors.ts';
import type { Provider } from '../src/providers.ts';
import { fixture } from './fixture.ts';
import { backends, openTestStore } from './storage.ts';

const scope = { org: 'org-alpha', project: 'project-beta' };
const origin = 'https://board.example.test';
const actor = { provider: 'oidc', instance: 'fixture-provider', subject: 'fixture-owner' } as const;
const provider = { name: actor.provider, instance: actor.instance } as Provider;
const url = (source: string) => '/orgs/org-alpha/projects/project-beta/mirrors/' + source;
const fixtureItem = (board: JsonObject) => (board.items as Record<string, JsonObject>)['deliverable-beta'];
const evidence = process.env.AGENT_KIT_MIRROR_UI_EVIDENCE;

for (const backend of backends) {
  test(backend + ': owner grants and mirrors enforce scope, source ownership, revisions, and retirement', async t => {
    const store = await openTestStore(t, backend);
    const now = Date.now();
    const session = await store.auth.signIn(scope, actor, actor, null, now);
    assert.ok(session);
    const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
      scope, origin: new URL(origin), firstProvider: actor.provider, firstSubject: actor.subject, trustProxy: [],
    }, [provider]) });
    t.after(() => app.close());
    const identity = await store.auth.session(session, now);
    assert.ok(identity);
    const owner = identity.id;
    const cookie = '__Host-agent-kit-session=' + session;
    const formHeaders = { cookie, origin, 'content-type': 'application/x-www-form-urlencoded' };

    await store.createProject({ ...scope, project: 'project-gamma' }, owner, owner);
    const rejected = await app.inject({
      method: 'POST', url: '/mirror-grants', headers: { cookie, origin },
      payload: { label: 'machine-alpha', projects: [scope.project] },
    });
    assert.equal(rejected.statusCode, 403);
    const issue = await app.inject({
      method: 'POST', url: '/mirrors/tokens', headers: formHeaders,
      payload: new URLSearchParams({ csrf: identity.csrf, label: 'machine-alpha',
        ['project_' + scope.project]: '1' }).toString(),
    });
    assert.equal(issue.statusCode, 201);
    const token = issue.body.match(/<code id="machine-token">(akm_[A-Za-z0-9_-]{43})<\/code>/)?.[1];
    assert.ok(token);
    assert.match(issue.body, /<button type="button" id="copy-token" hidden>Copy<\/button>/);
    const script = issue.body.match(/<script>([\s\S]+)<\/script>/)?.[1];
    assert.ok(script);
    assert.ok(!script.includes(token));
    const hash = createHash('sha256').update(script).digest('base64');
    assert.ok(String(issue.headers['content-security-policy']).includes(`script-src 'sha256-${hash}'`));
    assert.equal(issue.headers['cache-control'], 'no-store');
    const grants = await store.mirrorGrants.list(scope.org, owner);
    assert.equal(grants.grants.length, 1);
    const grant = grants.grants[0];
    const other = await store.mirrorGrants.issue(scope.org, owner, 'machine-beta', [scope.project, 'project-gamma']);

    const source = randomUUID();
    const peer = randomUUID();
    const staleSource = randomUUID();
    const board = fixture('kit');
    fixtureItem(board).next = 'Use /opt/fixture/python@3.14/bin/python with @fixture/package@1.2.3.\n' +
      'The Claude adapter adds this line:\n+@AGENTS.md\n';
    const headers = { authorization: 'Bearer ' + token };
    const push = (id: string, revision: number, boardInput: JsonObject = board, credential = token, machine = 'machine-alpha') =>
      app.inject({ method: 'PUT', url: url(id), headers: { authorization: 'Bearer ' + credential },
        payload: { revision, machine, board: boardInput } });
    const read = (id: string) => app.inject({ url: url(id), headers });

    assert.equal((await read(source)).statusCode, 404);
    assert.equal((await app.inject({ url: url(source).replace('project-beta', 'project-gamma'), headers })).statusCode, 401);
    assert.equal((await app.inject({ url: url(source).replace('org-alpha', 'org-other'), headers })).statusCode, 401);
    const initial = await push(source, 0);
    assert.equal(initial.statusCode, 200);
    assert.equal(initial.json().revision, 1);
    assert.deepEqual((await read(source)).json().board, board);
    assert.equal((await push(source, 1)).json().revision, 1);
    for (const contact of ['partner@example.test', '@fixture-partner', '@AGENTS.md.extra', '+1 (202) 555-0142']) {
      const attempt = structuredClone(board);
      fixtureItem(attempt).title = 'Contact ' + contact;
      const response = await push(source, 1, attempt);
      assert.equal(response.statusCode, 400);
      assert.equal(response.json().error, 'unsafe_board');
      assert.ok(!response.body.includes(contact));
      assert.equal((await read(source)).json().revision, 1);
    }
    assert.equal((await push(source, 1, board, other.token)).statusCode, 403);
    assert.equal((await push(source, 0)).statusCode, 409);

    const edited = structuredClone(board);
    fixtureItem(edited).title = 'Revised <fixture>';
    const competing = structuredClone(board);
    fixtureItem(competing).title = 'Another revision';
    const writes = await Promise.all([push(source, 1, edited), push(source, 1, competing)]);
    assert.deepEqual(writes.map(write => write.statusCode).sort(), [200, 409]);
    const current = (await read(source)).json();
    assert.equal(current.revision, 2);
    assert.equal((await push(peer, 0, board, other.token, 'machine-beta')).statusCode, 200);
    assert.deepEqual((await read(source)).json().conflicts, ['item-id']);

    const html = await app.inject({ url: '/mirrors/' + scope.project + '/' + source, headers: { cookie } });
    assert.equal(html.statusCode, 200);
    assert.match(html.body, /Read-only mirror/);
    assert.match(html.body, /Conflicts/);
    assert.ok(!html.body.includes(token));
    const currentTitle = writes[0].statusCode === 200 ? 'Revised &lt;fixture&gt;' : 'Another revision';
    assert.ok(html.body.includes(`Deliverable &quot;${currentTitle}&quot;: machine-alpha and machine-beta differ.`));

    const stale = await store.mirrorGrants.issue(scope.org, owner, 'machine-gamma', [scope.project]);
    const oldNow = Date.now;
    try {
      Date.now = () => now - 40 * 24 * 60 * 60 * 1000;
      const old = await push(staleSource, 0, { ...fixture('orchestrator'), items: {} }, stale.token, 'machine-gamma');
      assert.equal(old.statusCode, 200);
    } finally {
      Date.now = oldNow;
    }
    const list = (await app.inject({ url: '/mirrors', headers: { cookie } })).body;
    assert.ok(!list.includes(token));
    assert.match(list, /<strong>Stale: not updated for 40 days\.<\/strong>/);
    const stalePage = await app.inject({ url: '/mirrors/' + scope.project + '/' + staleSource, headers: { cookie } });
    assert.match(stalePage.body, /<strong>Stale: not updated for 40 days\.<\/strong>/);
    const alphaGrant = list.match(/<strong>machine-alpha<\/strong>[\s\S]+?<\/details>/)?.[0];
    assert.ok(alphaGrant);
    assert.ok(alphaGrant.includes('project-beta from machine-alpha will stop updating.'));
    assert.ok(!alphaGrant.includes('machine-beta'));
    if (evidence && backend === 'sqlite') {
      const fixtureDir = join(evidence, 'pages');
      await mkdir(fixtureDir, { recursive: true });
      const scrub = (body: string) => body.replaceAll('/mirrors.css', './mirrors.css')
        .replaceAll(identity.csrf, 'fixture-csrf').replaceAll(token, 'example-token-for-the-preview');
      const confirmation = (summary: string) => list.replace(`<details><summary>${summary}`, `<details open><summary>${summary}`);
      await Promise.all([
        writeFile(join(fixtureDir, 'mirrors.css'), (await app.inject({ url: '/mirrors.css' })).body),
        writeFile(join(fixtureDir, 'mirrors.html'), scrub(list)),
        writeFile(join(fixtureDir, 'token-created.html'), scrub(issue.body)),
        writeFile(join(fixtureDir, 'revoke.html'), scrub(confirmation('Revoke token'))),
        writeFile(join(fixtureDir, 'remove.html'), scrub(confirmation('Remove mirror'))),
        writeFile(join(fixtureDir, 'board.html'), scrub(html.body)),
      ]);
    }

    const noItems = { ...board, items: {} };
    assert.equal((await push(source, 2, noItems)).json().revision, 3);
    assert.deepEqual((await read(source)).json().board.items, {});
    assert.deepEqual((await read(peer)).json().conflicts, []);
    const usingOtherGrant = await app.inject({
      method: 'DELETE', url: url(source), headers: { authorization: 'Bearer ' + other.token }, payload: { revision: 3 },
    });
    assert.equal(usingOtherGrant.statusCode, 403);
    const remove = await app.inject({
      method: 'POST', url: '/mirrors/' + scope.project + '/' + source + '/remove', headers: formHeaders,
      payload: new URLSearchParams({ csrf: identity.csrf, revision: '3' }).toString(),
    });
    assert.equal(remove.statusCode, 303);
    assert.equal((await read(source)).statusCode, 404);
    assert.equal((await push(source, 0)).statusCode, 410);

    const revoke = await app.inject({
      method: 'POST', url: '/mirrors/tokens/' + grant.id + '/revoke', headers: formHeaders,
      payload: new URLSearchParams({ csrf: identity.csrf }).toString(),
    });
    assert.equal(revoke.statusCode, 303);
    assert.equal((await read(peer)).statusCode, 401);
    assert.equal((await push(randomUUID(), 0)).statusCode, 401);
  });

  test(backend + ': mirror writes enforce erasure, redirects, body and record limits', async t => {
    const store = await openTestStore(t, backend);
    const owner = await store.createOrganization(scope.org, 'owner');
    await store.createProject(scope, owner, owner);
    const retired = await store.createPerson(scope.org, owner, 'partner', 'partner-id');
    const survivor = await store.createPerson(scope.org, owner, 'member', 'member-id');
    const grant = await store.mirrorGrants.issue(scope.org, owner, 'machine-alpha', [scope.project]);
    const source = { ...scope, source: randomUUID() };
    const board = fixture('kit');
    const item = fixtureItem(board);
    item.owner = 'partner';
    item.owner_identity = { kind: 'person', id: retired, name: 'partner' };
    const send = (revision: number, candidate = board) =>
      store.mirrors.push(source, grant.token, { machine: 'machine-alpha', revision, board: candidate });
    const read = () => store.mirrors.read(source, { token: grant.token });

    assert.equal((await send(0)).revision, 1);
    await store.mergePerson(scope.org, owner, retired, survivor);
    assert.deepEqual(fixtureItem((await read()).board).owner_identity, { kind: 'person', id: survivor, name: 'member' });
    assert.equal((await send(1)).revision, 1);
    await store.deletePerson(scope.org, owner, survivor);
    assert.equal(fixtureItem((await read()).board).owner, 'deleted person');
    assert.equal((await send(1)).revision, 1);
    assert.deepEqual(fixtureItem((await read()).board).owner_identity, { kind: 'person', id: survivor });

    const large = { ...board, items: Object.fromEntries(Array.from({ length: mirrorRecordLimit + 1 }, (_, index) =>
      ['record-' + index, { ...item, deliverable: 'record-' + index, global_id: 'record-' + index,
        owner_wait: null, questions: [] }])) };
    await assert.rejects(send(1, large), /mirror_record_limit/);
    assert.equal((await read()).revision, 1);

    const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
      scope, origin: new URL(origin), firstProvider: actor.provider, firstSubject: actor.subject, trustProxy: [],
    }, [provider]) });
    t.after(() => app.close());
    const oversized = await app.inject({ method: 'PUT', url: url(source.source),
      headers: { authorization: 'Bearer ' + grant.token, 'content-type': 'application/json' },
      payload: JSON.stringify({ board: 'x'.repeat(mirrorBodyLimit) }),
    });
    assert.equal(oversized.statusCode, 413);
    assert.equal(oversized.json().error, 'mirror_body_limit');
  });
}
