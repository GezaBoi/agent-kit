import assert from 'node:assert/strict';
import { createHash, randomUUID } from 'node:crypto';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { test } from 'node:test';
import { createApp } from '../src/app.ts';
import { object } from '../src/contract.ts';
import { createAuth } from '../src/auth.ts';
import type { Provider } from '../src/providers.ts';
import { fixture } from './fixture.ts';
import { backends, openTestStore } from './storage.ts';

const origin = new URL('https://board.example.test');
const dedicated = new URL('https://viewer.preview.test');
const actor = { provider: 'oidc', instance: 'fixture-provider', subject: 'fixture-owner' } as const;
const scope = { org: 'org-alpha', project: 'project-beta' };

for (const backend of backends) {
  for (const mode of ['static', 'interactive'] as const) {
    test(backend + ': ' + mode + ' preview requires a scoped launch and revocable session', { timeout: 90_000 }, async t => {
      const store = await openTestStore(t, backend);
      const token = await store.auth.signIn(scope, actor, actor, null, Date.now());
      assert.ok(token);
      const person = await store.auth.session(token, Date.now());
      assert.ok(person);
      const viewer = mode === 'interactive' ? dedicated : origin;
      const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
        scope, origin, firstProvider: actor.provider, firstSubject: actor.subject, trustProxy: [],
        mockupOrigin: mode === 'interactive' ? viewer : undefined,
      }, [{ name: actor.provider, instance: actor.instance } as Provider]) });
      t.after(() => app.close());
      const grant = await store.mirrorGrants.issue(scope.org, person.id, 'machine-alpha', [scope.project], true);
      const source = randomUUID();
      const bearer = { authorization: 'Bearer ' + grant.token };
      const api = `/orgs/${scope.org}/projects/${scope.project}/mirrors/${source}`;
      const supported = await app.inject({ url: api + '/mockup-mode', headers: bearer });
      assert.deepEqual(supported.json(), { mode });

      const bundle = Buffer.from(JSON.stringify({ mode, screens: { main: 'index.html' }, files: [
        { kind: 'file', path: 'index.html', data: Buffer.from(
          '<style>html, body, main { height: 100%; margin: 0 }</style><main>Review</main><script>window.fixtureReady = true;' +
          'document.querySelector("main").dataset.fixture = "ready"</script>')
          .toString('base64') },
      ] }));
      const digest = createHash('sha256').update(bundle).digest('hex');
      const staged = await app.inject({ method: 'PUT', url: api + '/bundles/' + mode + '/' + digest,
        headers: { ...bearer, 'content-type': 'application/vnd.agent-kit.mockup+json' }, payload: bundle });
      assert.equal(staged.statusCode, 201, staged.body);
      const { hash } = staged.json();
      const board = fixture('kit');
      assert.ok(object(board.items));
      const item = board.items['deliverable-beta'];
      assert.ok(object(item) && Array.isArray(item.questions) && object(item.questions[0]));
      item.questions[0].requester_identity = { kind: 'person', id: person.id };
      item.questions[0].answer = null;
      item.questions[0].choices = ['CSV', 'JSON'];
      item.questions[0].choice_details = [{ requires_note: true }, {}];
      const pushed = await app.inject({ method: 'PUT', url: api, headers: bearer, payload: {
        revision: 0, board, machine: 'machine-alpha', routingVersion: 2, receiptVersion: 1, sourcePerson: person.id,
        attachments: [{ deliverable: 'deliverable-beta', question: 'q-1', hash, input_hash: digest, manifest_hash: 'a'.repeat(64) }],
      } });
      assert.equal(pushed.statusCode, 200, pushed.body);

      const wrapper = `/mirrors/${scope.project}/${source}/preview/${hash}`;
      if (backend === 'sqlite' && process.env.AGENT_KIT_VIEWER_BROWSER) {
        const fixtureServer = await app.listen({ host: '127.0.0.1', port: 0 });
        const browser = spawn(process.execPath, [process.env.AGENT_KIT_VIEWER_BROWSER], { stdio: ['pipe', 'inherit', 'inherit'] });
        t.after(() => { if (browser.exitCode === null) browser.kill(); });
        const result = once(browser, 'exit');
        browser.stdin.end(JSON.stringify({ fixtureServer, dashboard: origin.origin, viewer: viewer.origin, wrapper, token, mode }));
        assert.deepEqual(await result, [0, null]);
        const feedback = (await store.mirrorEvents.inbox(scope.org, person.id)).entries;
        assert.equal(feedback.length, 4);
        assert.deepEqual(await store.mirrorEvents.read({ ...scope, source }, grant.token, 0, 2, 1), []);
        for (const viewport of [390, 1280]) {
          assert.ok(feedback.some(entry => entry.intent === 'input' &&
            entry.feedback?.comment === 'Keep my private draft at ' + viewport));
          const entry = feedback.find(row => row.feedback?.comment === 'Align the heading at ' + viewport);
          assert.ok(entry?.intent === 'input' && entry.feedback);
          assert.equal(entry.feedback.comment, 'Align the heading at ' + viewport);
          assert.equal(entry.feedback.pins.length, 2);
          const [pin, moved] = entry.feedback.pins;
          assert.equal(pin.attachment_hash, hash);
          assert.equal(pin.kind, 'html');
          if (pin.kind !== 'html') assert.fail('Expected an HTML pin');
          assert.equal(pin.screen, 'main');
          assert.ok(Math.abs(pin.x - 0.5) < 0.01 && Math.abs(pin.y - 0.5) < 0.01);
          assert.match(pin.element_path ?? '', /main/);
          assert.ok(Math.abs(moved.x - 0.65) < 0.01 && Math.abs(moved.y - 0.55) < 0.01);
          assert.equal(moved.attachment_hash, hash);
        }
      }
      const member = { cookie: '__Host-agent-kit-session=' + token, host: origin.host };
      const signedOut = await app.inject({ url: wrapper });
      assert.equal(signedOut.statusCode, 303);
      assert.equal(new URL(String(signedOut.headers.location), origin).searchParams.get('returnTo'), wrapper);
      assert.equal((await app.inject({ url: wrapper, headers: { ...member, 'sec-fetch-site': 'cross-site' } })).statusCode, 404);
      const page = await app.inject({ url: wrapper, headers: member });
      assert.equal(page.statusCode, 200, page.body);
      assert.equal(page.headers['referrer-policy'], 'same-origin');
      const launch = page.body.match(/launch:"([\w-]{43})"/)?.[1];
      assert.ok(launch);
      const viewerHeaders = { host: viewer.host, origin: viewer.origin };
      const shell = await app.inject({ url: '/mockup-viewer/shell', headers: viewerHeaders });
      assert.equal(shell.statusCode, 200, shell.body);
      assert.match(shell.body, /sandbox="allow-scripts"/);
      if (mode === 'interactive') {
        assert.equal((await app.inject({ url: wrapper, headers: { ...member, host: viewer.host } })).statusCode, 404);
        assert.equal((await app.inject({ url: '/mockup-viewer/shell', headers: member })).statusCode, 404);
      }

      const redeem = (headers: { host: string; origin: string }) => app.inject({
        method: 'POST', url: '/mockup-viewer/redeem', headers, payload: { launch },
      });
      assert.equal((await redeem({ ...viewerHeaders, origin: 'https://other.example.test' })).statusCode, 404);
      const opened = await redeem(viewerHeaders);
      assert.equal(opened.statusCode, 200, opened.body);
      assert.equal((await redeem(viewerHeaders)).statusCode, 404);
      const { interactive, screens } = opened.json();
      assert.equal(interactive, mode === 'interactive');
      const preview = await app.inject({ url: screens.main, headers: viewerHeaders });
      assert.equal(preview.statusCode, 200, preview.body);
      assert.equal(preview.headers['referrer-policy'], 'no-referrer');
      assert.match(String(preview.headers['content-security-policy']), /sandbox allow-scripts;.*connect-src 'none'/);
      assert.doesNotMatch(String(preview.headers['content-security-policy']), /allow-same-origin/);
      assert.match(preview.body, /<main>Review<\/main>/);
      assert.equal(preview.body.includes('window.fixtureReady'), interactive);
      assert.equal((await app.inject({ url: screens.main.replace('index.html', 'other.html'), headers: viewerHeaders })).statusCode, 404);
      await store.auth.revoke(person.session);
      assert.equal((await app.inject({ url: screens.main, headers: viewerHeaders })).statusCode, 404);
    });
  }
}
