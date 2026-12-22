import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createInterface } from 'node:readline';
import { test } from 'node:test';
import { createApp } from '../src/app.ts';
import { createAuth } from '../src/auth.ts';
import { object } from '../src/contract.ts';
import type { BoardStore } from '../src/database.ts';
import { questionDisplayVersion } from '../src/mirror-events.ts';
import type { Provider } from '../src/providers.ts';
import { fixture } from './fixture.ts';
import { backends, openTestStore } from './storage.ts';

const actor = { provider: 'oidc', instance: 'fixture-provider', subject: 'fixture-owner' } as const;

async function start(store: BoardStore, project: string) {
  const scope = { org: 'org-alpha', project };
  const person = await store.createOrganization(scope.org, 'owner');
  await store.createProject(scope, person, person);
  const grant = await store.mirrorGrants.issue(scope.org, person, 'fixture CLI', [project], true);
  const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
    scope, origin: new URL('https://board.example.test'), firstProvider: actor.provider, firstSubject: actor.subject,
    trustProxy: [],
  }, [{ name: actor.provider, instance: actor.instance } as Provider]) });
  const origin = await app.listen({ host: '127.0.0.1', port: 0 });
  return { app, origin, scope, person, grant };
}

for (const backend of backends) {
  test(backend + ': CLI isolates server links, preserves a winning local answer and refuses stale or revoked pushes',
    { timeout: 60000 }, async t => {
      const firstStore = await openTestStore(t, backend);
      const secondStore = await openTestStore(t, backend);
      const first = await start(firstStore, 'project-alpha');
      const second = await start(secondStore, 'project-beta');
      t.after(async () => { await first.app.close(); await second.app.close(); });
      const driver = spawn('python3', [new URL('./cli-fixture.py', import.meta.url).pathname], {
        stdio: ['pipe', 'pipe', 'pipe'],
      });
      const exited = once(driver, 'exit');
      let failure = '';
      driver.stderr.setEncoding('utf8').on('data', chunk => { failure = (failure + chunk).slice(-2000); });
      t.after(() => { if (driver.exitCode === null) driver.kill(); });
      const lines = createInterface({ input: driver.stdout })[Symbol.asyncIterator]();
      const config = [first, second].map(({ origin, scope, grant }) => ({ origin, project: scope.project, token: grant.token }));
      driver.stdin.write(JSON.stringify([{ ...config[0], person: first.person }, config[1]]) + '\n');
      try {
        const { value } = await lines.next();
        assert.ok(value, failure);
        const { sources, attachment } = JSON.parse(value);
        const a = { ...first.scope, source: sources[first.scope.project] };
        const b = { ...second.scope, source: sources[second.scope.project] };
        const aRead = await firstStore.mirrors.read(a, { token: first.grant.token });
        const bRead = await secondStore.mirrors.read(b, { token: second.grant.token });
        assert.equal(aRead.revision, 2);
        assert.equal(bRead.revision, 1);
        const asset = await firstStore.mirrorAssets.read(a, first.person, attachment);
        assert.equal(asset.mime, 'application/vnd.agent-kit.mockup+json');
        assert.match(JSON.stringify(aRead.board), /Changed in first project/);
        assert.doesNotMatch(JSON.stringify(bRead.board), /Changed in first project/);
        driver.stdin.write('contact-privacy\n');
        assert.equal((await lines.next()).value, 'ok', failure);
        assert.deepEqual((await firstStore.mirrors.read(a, { token: first.grant.token })).board, aRead.board);
        await assert.rejects(firstStore.mirrors.read(a, { token: second.grant.token }), /invalid_token/);
        await assert.rejects(secondStore.mirrors.read(b, { token: first.grant.token }), /invalid_token/);
        const competingSnapshot = { board: fixture(), machine: 'machine-beta', revision: 1 };
        await assert.rejects(secondStore.mirrors.push(b, second.grant.token, competingSnapshot), /forbidden/);
        await secondStore.mirrors.push(b, second.grant.token, { ...competingSnapshot, routingVersion: 2 });
        driver.stdin.write('conflict\n');
        assert.equal((await lines.next()).value, 'ok', failure);

        assert.ok(object(aRead.board) && object(aRead.board.items) && object(aRead.board.items.work));
        const questions = aRead.board.items.work.questions;
        assert.ok(Array.isArray(questions));
        const question = questions.find(row => object(row) && row.id === 'race');
        assert.ok(object(question));
        const reply = await firstStore.mirrorEvents.submit(a, first.person, 'work', 'race', 'Server choice', null, false,
          { comment: 'Keep this advisory note' }, questionDisplayVersion(question));
        assert.ok(reply.sequence && reply.inputId);
        driver.stdin.write('answer-race\n');
        assert.equal((await lines.next()).value, 'ok', failure);
        const results = await firstStore.mirrorEvents.status(a, first.person);
        assert.equal(results.statuses.find(row => Number(row.sequence) === reply.sequence)?.status, 'answered_locally');
        const inbox = await firstStore.mirrorEvents.inbox(a.org, first.person);
        assert.equal(inbox.entries.find(entry => entry.id === reply.inputId)?.feedback?.comment, 'Keep this advisory note');

        let retrySequence: number | undefined;
        for (const [id, text, hashes] of [['layout', 'Proceed', [attachment]], ['unchanged', 'Yes', []]] as const) {
          const current = questions.find(row => object(row) && row.id === id);
          assert.ok(object(current));
          const submitted = await firstStore.mirrorEvents.submit(a, first.person, 'work', id, text, null, false, undefined,
            questionDisplayVersion(current, [...hashes]));
          if (id === 'unchanged') retrySequence = submitted.sequence;
        }
        driver.stdin.write('answer-evidence\n');
        assert.equal((await lines.next()).value, 'ok', failure);
        assert.ok(retrySequence);
        await firstStore.mirrorEvents.resend(a, first.person, retrySequence);
        driver.stdin.write('retry-evidence\n');
        assert.equal((await lines.next()).value, 'ok', failure);

        await firstStore.mirrorGrants.revoke(first.scope.org, first.person, first.grant.id);
        driver.stdin.end('revoked\n');
        assert.equal((await lines.next()).value, 'ok', failure);
        assert.equal((await exited)[0], 0, failure);
      } finally {
        driver.stdin.end();
      }
    });
}
