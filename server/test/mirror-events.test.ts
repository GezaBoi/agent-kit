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
      await store.mirrors.push(source, writer.token, { board, machine: 'fixture', revision: 0, routingVersion: 2, sourcePerson: owner });
      await assert.rejects(store.mirrorEvents.read(source, reader.token, 0, 2), /invalid_token/);
      await assert.rejects(store.mirrorEvents.read(source, other.token, 0, 2), /forbidden/);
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
        body: JSON.stringify({ subscriptions: [{ ...source, after: 0, token: writer.token, routingVersion: 2 }] }),
        signal: stop.signal,
      });
      assert.equal(opened.status, 200);
      const stream = opened.body!.getReader();
      assert.match(Buffer.from((await stream.read()).value!).toString(), /ready/);

      const submit = () => store.mirrorEvents.submit(source, owner, 'deliverable-beta', 'q-1', 'A fixture answer', '', true, undefined, questionDisplayVersion(question));
      assert.equal((await submit()).sequence, 1);
      assert.match(Buffer.from((await stream.read()).value!).toString(), /event: wake/);
      await assert.rejects(submit(), /answer_pending/);
      const events = await store.mirrorEvents.read(source, writer.token, 0, 2);
      assert.deepEqual(events.map(event => event.sequence), [1]);
      assert.equal(events[0].status, 'pending');
      assert.deepEqual(await store.mirrorEvents.read(source, writer.token, 1, 2), []);
      await store.mirrorEvents.acknowledge(source, writer.token, 1, 'uncertain', 2);
      await store.mirrorEvents.acknowledge(source, writer.token, 1, 'uncertain', 2);
      await store.mirrorEvents.resend(source, owner, 1);
      await store.mirrorEvents.resend(source, owner, 1);
      const resumed = await store.mirrorEvents.read(source, writer.token, 1, 2);
      assert.equal(resumed.length, 1);
      assert.equal('retryOf' in resumed[0] && resumed[0].retryOf, 1);
      await store.mirrorEvents.acknowledge(source, writer.token, 2, 'delivered', 2);
      assert.deepEqual(await store.mirrorEvents.read(source, writer.token, 0, 2),
        [{ sequence: 1, status: 'uncertain' }, { sequence: 2, status: 'delivered' }]);

      const revoked = await app.inject({
        method: 'DELETE', url: '/mirror-grants/' + writer.id, headers: {
          origin, cookie: '__Host-agent-kit-session=' + session, 'x-csrf-token': viewer.csrf,
        },
      });
      assert.equal(revoked.statusCode, 204);
      while (!(await stream.read()).done) { /* A previously queued frame may arrive before the close. */ }
      await assert.rejects(store.mirrorEvents.read(source, writer.token, 0, 2), /invalid_token/);
    });
}
