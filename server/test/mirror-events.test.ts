import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { test } from 'node:test';
import { createApp } from '../src/app.ts';
import type { JsonObject } from '../src/contract.ts';
import { questionDisplayVersion } from '../src/mirror-events.ts';
import { createAuth } from '../src/auth.ts';
import type { Provider } from '../src/providers.ts';
import { fixture } from './fixture.ts';
import { backends, openTestStore } from './storage.ts';

const scope = { org: 'org-alpha', project: 'project-beta' };
const actor = { provider: 'oidc', instance: 'fixture-provider', subject: 'fixture-owner' } as const;

for (const backend of backends) {
  test(backend + ': answer scope, cursor, acknowledgement, resend, and stream revocation',
    { timeout: 15_000 }, async t => {
      const store = await openTestStore(t, backend);
      const session = await store.auth.signIn(scope, actor, actor, null, Date.now());
      assert.ok(session);
      const viewer = await store.auth.session(session, Date.now());
      assert.ok(viewer);
      const owner = viewer.id;
      const writer = await store.mirrorGrants.issue(scope.org, owner, 'writer', [scope.project], true);
      const reader = await store.mirrorGrants.issue(scope.org, owner, 'reader', [scope.project]);
      const other = await store.mirrorGrants.issue(scope.org, owner, 'other', [scope.project], true);
      const source = { ...scope, source: randomUUID() };
      const board = fixture('kit');
      const items = board.items as Record<string, { questions: JsonObject[] }>;
      const question = items['deliverable-beta'].questions[0];
      question.answer = null;
      await store.mirrors.push(source, writer.token, { board, machine: 'fixture', revision: 0, routingVersion: 2, receiptVersion: 1, sourcePerson: owner });
      await assert.rejects(store.mirrorEvents.read(source, reader.token, 0, 2, 1), /invalid_token/);
      await assert.rejects(store.mirrorEvents.read(source, other.token, 0, 2, 1), /forbidden/);
      const origin = 'https://board.example.test';
      const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
        scope, origin: new URL(origin), firstProvider: actor.provider, firstSubject: actor.subject, trustProxy: [],
      }, [{ name: actor.provider, instance: actor.instance } as Provider]) });
      t.after(() => app.close());
      const address = await app.listen({ host: '127.0.0.1', port: 0 });
      const stop = new AbortController();
      t.after(() => stop.abort());
      const opened = await fetch(address + '/mirror-events/stream', {
        method: 'POST', headers: { 'content-type': 'application/json', 'last-event-id': '0' },
        body: JSON.stringify({ subscriptions: [{ ...source, after: 0, token: writer.token, routingVersion: 2, receiptVersion: 1 }] }),
        signal: stop.signal,
      });
      assert.equal(opened.status, 200);
      const stream = opened.body!.getReader();
      assert.match(Buffer.from((await stream.read()).value!).toString(), /ready/);

      const submit = () => store.mirrorEvents.submit(source, owner, 'deliverable-beta', 'q-1', 'A fixture answer', '', true, undefined, questionDisplayVersion(question));
      assert.equal((await submit()).sequence, 1);
      assert.match(Buffer.from((await stream.read()).value!).toString(), /event: wake/);
      await assert.rejects(submit(), /answer_pending/);
      const events = await store.mirrorEvents.read(source, writer.token, 0, 2, 1);
      assert.deepEqual(events.map(event => event.sequence), [1]);
      assert.equal(events[0].status, 'pending');
      await assert.rejects(store.mirrorEvents.read(source, writer.token, 1, 2, 1), /invalid_cursor/);
      const path = `/orgs/${source.org}/projects/${source.project}/mirrors/${source.source}/events`;
      const headers = { authorization: 'Bearer ' + writer.token };
      const offer = (await app.inject({ url: path + '?after=0&routingVersion=2&receiptVersion=1', headers })).json().events[0];
      const put = (sequence: number, claim: unknown) =>
        app.inject({ method: 'PUT', url: path + '/' + sequence, headers, payload: { receiptVersion: 1, claim } });
      assert.equal((await app.inject({ method: 'PUT', url: path + '/1', headers,
        payload: { status: 'delivered', routingVersion: 2 } })).statusCode, 400);
      const claim = { kind: 'local', reference: offer.reference, binding: offer.binding, receipt: 'b'.repeat(64),
        outcome: 'unconfirmed' };
      assert.equal((await put(1, { ...claim, binding: 'e'.repeat(64) })).statusCode, 400);
      const first = await put(1, claim);
      assert.equal(first.statusCode, 200);
      assert.equal(first.json().status, 'uncertain');
      assert.deepEqual((await put(1, claim)).json(), first.json());
      assert.equal((await put(1, { ...claim, outcome: 'accepted' })).statusCode, 400);
      const peer = { ...source, source: randomUUID() };
      await store.mirrors.push(peer, writer.token, { board, machine: 'Peer fixture', revision: 0,
        routingVersion: 2, receiptVersion: 1, sourcePerson: owner });
      const unrelated = await store.mirrorEvents.submit(peer, owner, 'deliverable-beta', 'q-1', 'A peer response',
        '', true, undefined, questionDisplayVersion(question));
      assert.equal(unrelated.sequence, 2);
      await store.mirrorEvents.resend(source, owner, 1);
      await store.mirrorEvents.resend(source, owner, 1);
      const resumed = await store.mirrorEvents.read(source, writer.token, 1, 2, 1);
      assert.equal(resumed.length, 1);
      assert.equal('retryOf' in resumed[0] && resumed[0].retryOf, 1);
      const last = resumed[0];
      assert.ok('binding' in last);
      assert.equal(last.sequence, 3);
      const delivered = await put(3, { ...claim, reference: last.reference, binding: last.binding, outcome: 'accepted' });
      assert.equal(delivered.json().status, 'delivered');
      assert.equal((await store.mirrorEvents.read(source, writer.token, 0, 2, 1))[0].status, 'uncertain');
      assert.equal((await store.mirrorEvents.read(source, writer.token, 1, 2, 1))[0].status, 'delivered');
      assert.equal((await app.inject({ url: path + '?after=0&routingVersion=2', headers })).statusCode, 400);

      const revoked = await app.inject({
        method: 'DELETE', url: '/mirror-grants/' + writer.id, headers: {
          origin, cookie: '__Host-agent-kit-session=' + session, 'x-csrf-token': viewer.csrf,
        },
      });
      assert.equal(revoked.statusCode, 204);
      while (!(await stream.read()).done) { /* A previously queued frame may arrive before the close. */ }
      await assert.rejects(store.mirrorEvents.read(source, writer.token, 0, 2, 1), /invalid_token/);
    });
}
