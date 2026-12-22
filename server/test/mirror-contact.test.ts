import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { test, type TestContext } from 'node:test';
import { createApp } from '../src/app.ts';
import { createAuth } from '../src/auth.ts';
import { object } from '../src/contract.ts';
import { BoardStore } from '../src/database.ts';
import { questionDisplayVersion } from '../src/mirror-events.ts';
import type { Provider } from '../src/providers.ts';
import { openEngine } from '../src/sql.ts';
import { fixture } from './fixture.ts';
import { backends, testDatabase } from './storage.ts';

const examples: Array<[string, boolean]> = JSON.parse(readFileSync(
  new URL('../../schemas/fixtures/work-board-contact.json', import.meta.url), 'utf8'));

test('portable Work Board contact tokenizer matches the CLI fixture contract', async () => {
  const { unsafeText } = await import('../src/board-contact.ts');
  for (const [value, unsafe] of examples) assert.equal(unsafeText(value), unsafe, value);
  const known = new Set(['sample.person', 'café']);
  for (const value of ['Please contact sample.person.', '(sample.person)', 'cafe\u0301.']) {
    assert.equal(unsafeText(value, known), true, value);
  }
  assert.equal(unsafeText('sample.personality', known), false);
});

const scope = { org: 'fixture-org', project: 'fixture-project' };
const actor = { provider: 'oidc', instance: 'fixture-provider', subject: 'fixture-owner' } as const;
const origin = 'https://board.example.test';
const name = 'sample.person';
const synthetic = 'partner@example.test';

async function setup(t: TestContext, backend: typeof backends[number]) {
  const config = await testDatabase(t, backend, backend === 'sqlite' ? await tempDatabase(t) : undefined);
  const store = await BoardStore.open(config);
  const engine = openEngine(config);
  t.after(() => engine.close());
  t.after(() => store.close());
  const session = await store.auth.signIn(scope, actor, actor, null, Date.now());
  assert.ok(session);
  const viewer = await store.auth.session(session, Date.now());
  assert.ok(viewer);
  const grant = await store.mirrorGrants.issue(scope.org, viewer.id, 'Fixture grant', [scope.project], true);
  const source = randomUUID();
  const api = `/orgs/${scope.org}/projects/${scope.project}/mirrors/${source}`;
  const html = `/mirrors/${scope.project}/${source}`;
  const bearer = { authorization: 'Bearer ' + grant.token };
  const cookie = { cookie: '__Host-agent-kit-session=' + session };
  const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
    scope, origin: new URL(origin), firstProvider: actor.provider, firstSubject: actor.subject, trustProxy: [],
  }, [{ name: actor.provider, instance: actor.instance } as Provider]) });
  t.after(() => app.close());
  const board = fixture('kit');
  assert.ok(object(board.items));
  const item = board.items['deliverable-beta'];
  assert.ok(object(item) && Array.isArray(item.questions) && object(item.questions[0]));
  const question = item.questions[0];
  question.answer = null;
  question.requester_identity = { kind: 'person', id: viewer.id };
  const clean = { ...question, id: 'q-2', global_id: 'clean-question', text: 'Keep the clean question?' };
  item.questions.push(clean);
  const push = await app.inject({ method: 'PUT', url: api, headers: bearer,
    payload: { board, machine: 'Fixture machine', revision: 0, routingVersion: 2, receiptVersion: 1, sourcePerson: viewer.id } });
  assert.equal(push.statusCode, 200);
  const register = (handle: string, person = viewer.id) => store.addAccount(scope.org, viewer.id, person,
    { type: 'fixture', instance: 'fixture-provider', handle, verified: false });
  const seedBoard = () => engine.transaction(true, db =>
    db.run('UPDATE mirror_sources SET board = ? WHERE org = ? AND project = ? AND source = ?',
      JSON.stringify(board), scope.org, scope.project, source));
  return { app, store, engine, source, api, html, bearer, cookie, viewer, grant, question, clean, register, seedBoard };
}

async function tempDatabase(t: TestContext) {
  const { mkdtemp, rm } = await import('node:fs/promises');
  const { tmpdir } = await import('node:os');
  const { join } = await import('node:path');
  const directory = await mkdtemp(join(tmpdir(), 'work-board-contact-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  return join(directory, 'fixture.sqlite');
}

for (const backend of backends) {
  test(backend + ': historic mirror JSON and HTML withhold contact-bearing questions', async t => {
    const f = await setup(t, backend);
    f.question.text = 'Contact ' + name + '.';
    f.question.linked_accounts = [{ type: 'fixture', handle: synthetic }];
    await f.seedBoard();
    await f.register(name);
    const json = await f.app.inject({ url: f.api, headers: f.bearer });
    const html = await f.app.inject({ url: f.html, headers: f.cookie });
    assert.equal(json.statusCode, 200);
    assert.equal(html.statusCode, 200);
    assert.deepEqual([json.body, html.body].map(body => [body.includes(name), body.includes(synthetic)]),
      [[false, false], [false, false]]);
    for (const body of [json.body, html.body]) assert.match(body, /Keep the clean question/);
    const card = await f.app.inject({ url: f.html + '/questions/deliverable-beta/q-1', headers: f.cookie });
    assert.equal(card.statusCode, 409);
    assert.doesNotMatch(card.body, /sample\.person|partner@example/);
  });

  test(backend + ': requester inbox store and page withhold historic contacts with a later registered handle', async t => {
    const f = await setup(t, backend);
    await f.engine.transaction(true, async db => {
      for (const [id, text, feedback] of [
        ['clean', 'Keep the clean reply', null],
        ['unsafe', 'Contact ' + name + '.', JSON.stringify({ comment: 'Synthetic note', pins: [], email: synthetic })],
        ['bare-handle', 'Reach (' + name + ') for help.', null],
      ]) {
        await db.run(`
          INSERT INTO mirror_question_inputs
            (org, project, source, id, deliverable, question, question_version,
             requester_person, actor, text, note, other, feedback, decision_sequence, created_at)
          VALUES (?, ?, ?, ?, 'deliverable-beta', 'q-1', 'fixture-version', ?, ?, ?, NULL, 0, ?, NULL, '2026-01-03T00:00:00Z')
        `, scope.org, scope.project, f.source, id, f.viewer.id, f.viewer.id, text, feedback);
      }
    });
    await f.register(name);
    const inbox = await f.store.mirrorEvents.inbox(scope.org, f.viewer.id);
    const page = await f.app.inject({ url: '/mirrors/feedback', headers: f.cookie });
    assert.equal(page.statusCode, 200);
    assert.deepEqual([JSON.stringify(inbox), page.body].map(body => [body.includes(name), body.includes(synthetic)]),
      [[false, false], [false, false]]);
    assert.deepEqual(inbox.entries.map(entry => entry.text), ['Keep the clean reply']);
    assert.match(page.body, /Keep the clean reply/);
  });

  test(backend + ': a registry handle matching a fixed field key keeps the mirror record visible', async t => {
    const f = await setup(t, backend);
    await f.register('title');
    const before = await f.app.inject({ url: f.api, headers: f.bearer });
    assert.equal(before.statusCode, 200);
    assert.match(before.body, /Review the fixture/);
    assert.match(before.body, /Keep the clean question/);
  });

  test(backend + ': matching handle in a dynamic key withholds its record', async t => {
    const f = await setup(t, backend);
    await f.register('title');
    f.question.ext = { 'x-fixture': { title: 'A dynamic key' } };
    await f.seedBoard();
    const after = await f.app.inject({ url: f.api, headers: f.bearer });
    assert.doesNotMatch(after.body, /A dynamic key/);
    assert.match(after.body, /Keep the clean question/);
  });

  test(backend + ': historic grant and peer labels withhold registered handles', async t => {
    const f = await setup(t, backend);
    const peer = randomUUID();
    const board = fixture('kit');
    const changed = (board.items as Record<string, { title: string }>)['deliverable-beta'];
    changed.title = 'Peer fixture';
    const result = await f.app.inject({ method: 'PUT', url: f.api.replace(f.source, peer), headers: f.bearer,
      payload: { board, revision: 0, machine: 'Different fixture machine' } });
    assert.equal(result.statusCode, 200);
    await f.engine.transaction(true, async db => {
      await db.run('UPDATE mirror_sources SET machine = ? WHERE org = ? AND project = ? AND source = ?',
        'Peer ' + name + '.', scope.org, scope.project, peer);
      await db.run('UPDATE mirror_grants SET label = ? WHERE org = ? AND id = ?',
        'Grant ' + name + '.', scope.org, f.grant.id);
    });
    await f.register(name);
    const responses = await Promise.all([
      f.app.inject({ url: f.html, headers: f.cookie }),
      f.app.inject({ url: '/mirrors', headers: f.cookie }),
      f.store.mirrorGrants.list(scope.org, f.viewer.id),
    ]);
    const rendered = [responses[0].body, responses[1].body, JSON.stringify(responses[2])];
    for (const body of rendered) {
      assert.doesNotMatch(body, /sample\.person/);
      assert.match(body, /Name withheld/);
    }
    assert.match(responses[0].body, /Conflicts/);
  });

  test(backend + ': reserved approval cards refuse remote Decisions', async t => {
    const f = await setup(t, backend);
    f.question.approval_subject = { kind: 'deploy' };
    await f.seedBoard();
    const card = await f.app.inject({ url: f.html + '/questions/deliverable-beta/q-1', headers: f.cookie });
    assert.equal(card.statusCode, 200);
    assert.doesNotMatch(card.body, /Send Decision/);
    await assert.rejects(f.store.mirrorEvents.submit({ ...scope, source: f.source }, f.viewer.id,
      'deliverable-beta', 'q-1', 'Approve', null, true, undefined, questionDisplayVersion(f.question)), /local_approval_required/);
  });

  test(backend + ': both answer POST error forms withhold submitted contact details', async t => {
    const f = await setup(t, backend);
    await f.register(name);
    for (const path of [f.html + '/questions/deliverable-beta/q-1/answer', f.html + '/answer']) {
      const result = await f.app.inject({ method: 'POST', url: path,
        headers: { ...f.cookie, origin, 'content-type': 'application/x-www-form-urlencoded' },
        payload: new URLSearchParams({ csrf: f.viewer.csrf, deliverable: 'deliverable-beta', question: 'q-1',
          questionVersion: 'stale', selection: 'write-in', other: 'Contact ' + name + '.', comment: synthetic }).toString(),
      });
      assert.equal(result.statusCode, 409);
      assert.doesNotMatch(result.body, /sample\.person|partner@example/);
      assert.match(result.body, /Contact details were withheld/);
    }
  });

  test(backend + ': withheld pending Decisions are never returned by fresh authorization', async t => {
    const f = await setup(t, backend);
    const answer = await f.store.mirrorEvents.submit({ ...scope, source: f.source }, f.viewer.id,
      'deliverable-beta', 'q-1', 'Contact ' + name + '.', null, true, undefined, questionDisplayVersion(f.question));
    await f.register(name);
    const pending = await f.app.inject({ url: f.api + '/events?after=0&routingVersion=2&receiptVersion=1', headers: f.bearer });
    const authorize = await f.app.inject({ method: 'POST', url: f.api + '/events/' + answer.sequence + '/authorize',
      headers: f.bearer, payload: { receiptVersion: 1 } });
    assert.equal(pending.statusCode, 200);
    assert.equal(pending.json().events[0].status, 'review_required');
    assert.doesNotMatch(pending.body, /sample\.person|deliverable-beta/);
    assert.deepEqual(authorize.json(), { authorized: false });
  });

  test(backend + ': unrelated account erasure cannot expose historical mirror, inbox or retry content', async t => {
    const f = await setup(t, backend);
    const source = { ...scope, source: f.source };
    const contact = await f.store.createPerson(scope.org, f.viewer.id, 'Unrelated contact');
    const suffix = '/events?receiptVersion=1&routingVersion=2&after=';
    const events = (after: number) => f.app.inject({ url: f.api + suffix + after, headers: f.bearer });
    const authorize = (sequence: number) => f.app.inject({ method: 'POST', url: f.api + '/events/' + sequence + '/authorize',
      headers: f.bearer, payload: { receiptVersion: 1 } });
    const ack = (sequence: number, claim: unknown) => f.app.inject({ method: 'PUT', url: f.api + '/events/' + sequence,
      headers: f.bearer, payload: { receiptVersion: 1, claim } });
    const hazardous = 'Contact (' + name + ').';
    await f.store.mirrorEvents.submit(source, f.viewer.id, 'deliverable-beta', 'q-1', hazardous, null, true,
      { comment: hazardous }, questionDisplayVersion(f.question));
    const initial = (await events(0)).json().events[0];
    assert.equal(initial.text, hazardous);
    assert.equal((await ack(1, { kind: 'local', reference: initial.reference, binding: initial.binding,
      receipt: 'a'.repeat(64), outcome: 'unconfirmed' })).statusCode, 200);
    await f.store.mirrorEvents.resend(source, f.viewer.id, 1);
    await f.store.mirrorEvents.submit(source, f.viewer.id, 'deliverable-beta', 'q-2', 'Keep the clean reply', null, true,
      undefined, questionDisplayVersion(f.clean));
    f.question.text = hazardous;
    await f.seedBoard();
    await f.engine.transaction(true, async db => {
      await db.run('UPDATE mirror_sources SET machine = ? WHERE org = ? AND source = ?', hazardous, scope.org, f.source);
      await db.run('UPDATE mirror_grants SET label = ? WHERE org = ? AND id = ?', hazardous, scope.org, f.grant.id);
    });
    await f.register(name, contact);
    async function visible() {
      const responses = await Promise.all([
        f.app.inject({ url: f.api, headers: f.bearer }),
        f.app.inject({ url: f.html, headers: f.cookie }),
        f.app.inject({ url: '/mirrors', headers: f.cookie }),
        f.app.inject({ url: '/mirrors/feedback', headers: f.cookie }),
      ]);
      for (const response of responses) {
        assert.equal(response.statusCode, 200);
        assert.doesNotMatch(response.body, /sample\.person/);
      }
      assert.match(responses[0].body, /Keep the clean question/);
      assert.match(responses[3].body, /Keep the clean reply/);
      const inbox = await f.store.mirrorEvents.inbox(scope.org, f.viewer.id);
      assert.doesNotMatch(JSON.stringify(inbox), /sample\.person/);
      assert.ok(inbox.entries.some(entry => entry.text === 'Keep the clean reply'));
      const [retry] = (await events(1)).json().events;
      assert.deepEqual(Object.keys(retry).sort(), ['org', 'project', 'reconcileOnly', 'reference', 'sequence', 'source', 'status']);
      assert.equal(retry.status, 'review_required');
      assert.deepEqual((await authorize(2)).json(), { authorized: false });
      return retry;
    }
    const before = await visible();
    await f.store.deletePerson(scope.org, f.viewer.id, contact);
    assert.deepEqual(await f.store.listAccounts(scope.org, f.viewer.id, contact), []);
    const after = await visible();
    assert.deepEqual(after, before);
    await assert.rejects(f.store.mirrorEvents.resend(source, f.viewer.id, 1), /question_closed|unsafe_board/);
    assert.notEqual((await ack(3, { kind: 'server', reference: after.reference, status: 'review_required' })).statusCode, 200);
    assert.equal((await ack(2, { kind: 'server', reference: after.reference, status: 'review_required' })).statusCode, 200);
    const [neighbor] = (await events(2)).json().events;
    assert.equal(neighbor.sequence, 3);
    assert.equal(neighbor.text, 'Keep the clean reply');
    assert.equal((await authorize(3)).json().authorized, true);
  });
}
