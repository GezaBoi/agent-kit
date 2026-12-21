import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { test } from 'node:test';
import type { FastifyInstance } from 'fastify';
import { createApp } from '../src/app.ts';
import { createAuth } from '../src/auth.ts';
import { digest, inviteLifetime, sessionIdle, sessionLifetime } from '../src/auth-store.ts';
import type { LoginConfig } from '../src/config.ts';
import { BoardStore } from '../src/database.ts';
import { githubProvider, oidcProvider } from '../src/providers.ts';
import { fixture } from './fixture.ts';
import { startMock } from './mock-provider.ts';

const origin = 'https://board.example.test';
const scope = { org: 'org-alpha', project: 'project-beta' };
const boardURL = '/orgs/org-alpha/projects/project-beta/boards/machine-alpha';
const cookies = (value: string | string[] | undefined) => Array.isArray(value) ? value : [value ?? ''];
const client = { id: 'fixture-client', secret: 'fixture-client-secret' };

async function authorize(app: FastifyInstance, provider: string, subject: string, invite?: string,
  failure?: 'pkce' | 'nonce' | 'signature', returnTo?: string) {
  const query = returnTo ? '?' + new URLSearchParams({ returnTo }) : '';
  const start = await app.inject({
    method: invite ? 'POST' : 'GET', url: '/auth/' + provider + '/start' + query,
    headers: { origin }, ...(invite ? { payload: { invite } } : {}),
  });
  assert.equal(start.statusCode, 303, start.body);
  const auth = new URL(String(start.headers.location));
  assert.equal(auth.searchParams.get('code_challenge_method'), 'S256');
  auth.searchParams.set('mock_subject', subject);
  if (failure === 'pkce') auth.searchParams.set('code_challenge', digest('non-matching test verifier'));
  if (failure === 'nonce') auth.searchParams.set('mock_wrong_nonce', '1');
  if (failure === 'signature') auth.searchParams.set('mock_wrong_signature', '1');
  const server = await fetch(auth, { redirect: 'manual' });
  assert.equal(server.status, 302);
  const browser = new URL(String(server.headers.get('location')));
  const cookie = cookies(start.headers['set-cookie'])[0].split(';')[0];
  return { browser, cookie };
}

async function callback(app: FastifyInstance, flow: Awaited<ReturnType<typeof authorize>>) {
  return app.inject({ url: flow.browser.pathname + flow.browser.search, headers: { cookie: flow.cookie } });
}

function sessionCookie(headers: { 'set-cookie'?: string | string[] }) {
  const issued = cookies(headers['set-cookie']).find(cookie => cookie.startsWith('__Host-agent-kit-session='));
  assert.ok(issued);
  assert.match(issued, /; Path=\/; Secure; HttpOnly; SameSite=Lax;/);
  return issued.split(';')[0];
}

test('OIDC and GitHub verify provider identity, enroll closed, and protect sessions and imports', async t => {
  const temp = await mkdtemp(join(tmpdir(), 'work-board-auth-test-'));
  t.after(() => rm(temp, { recursive: true, force: true }));
  const dbPath = join(temp, 'db.sqlite');
  const store = await BoardStore.open({ sqlite: dbPath });
  const mock = await startMock();
  t.after(async () => { await mock.close(); await store.close(); });
  const oidc = await oidcProvider(new URL(mock.origin), client, true);
  const github = githubProvider(client, {
    authorize: mock.origin + '/github/authorize',
    exchange: mock.origin + '/github/token',
    profile: mock.origin + '/github/user',
  });
  const login: LoginConfig = {
    origin: new URL(origin), scope, firstProvider: 'oidc', firstSubject: 'fixture-owner', trustProxy: [],
  };
  let now = Date.now();
  const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, login, [oidc, github], () => now) });
  t.after(() => app.close());
  const unknown = await authorize(app, 'github', '23456');
  assert.equal((await callback(app, unknown)).statusCode, 403);
  const changedState = await authorize(app, 'oidc', 'fixture-owner');
  changedState.browser.searchParams.set('state', 'a'.repeat(43));
  assert.equal((await callback(app, changedState)).statusCode, 403);
  assert.equal((await callback(app, await authorize(app, 'oidc', 'fixture-owner', undefined, 'pkce'))).statusCode, 403);
  const firstOwner = await authorize(app, 'oidc', 'fixture-owner');
  const signedIn = await callback(app, firstOwner);
  assert.equal(signedIn.statusCode, 303, signedIn.body);
  assert.equal(signedIn.headers.location, '/mirrors');
  assert.equal((await callback(app, firstOwner)).statusCode, 403);
  const ownerCookie = sessionCookie(signedIn.headers);
  const owner = (await app.inject({ url: '/session', headers: { cookie: ownerCookie } })).json();
  assert.ok(owner.person);
  const forged = ownerCookie.replace(/=.*/, '=' + 'a'.repeat(43));
  assert.equal((await app.inject({
    url: '/session?viewer=' + owner.person, headers: { cookie: forged, 'x-viewer': owner.person },
  })).statusCode, 401);
  assert.equal((await app.inject({ url: boardURL, headers: { 'x-viewer': owner.person } })).statusCode, 401);
  const headers = { origin, cookie: ownerCookie, 'x-csrf-token': owner.csrf };
  const upload = { method: 'PUT' as const, url: boardURL, payload: { board: fixture() } };
  assert.equal((await app.inject({ ...upload, headers: { ...headers, origin: 'https://other.example.test' } })).statusCode, 403);
  assert.equal((await app.inject({ ...upload, headers: { origin, cookie: ownerCookie } })).statusCode, 403);
  assert.equal((await app.inject({ ...upload, headers })).statusCode, 200);
  const inviteResponse = await app.inject({ method: 'POST', url: '/invites', headers, payload: { name: 'member' } });
  assert.equal(inviteResponse.statusCode, 201);
  const invitation = inviteResponse.json();
  const inspect = new DatabaseSync(dbPath, { readOnly: true });
  t.after(() => inspect.close());
  assert.equal(inspect.prepare('SELECT digest FROM auth_invites').get()?.digest, digest(invitation.invite));
  assert.equal(inspect.prepare('SELECT digest FROM auth_sessions').get()?.digest, digest(ownerCookie.split('=')[1]));
  const memberLogin = await callback(app, await authorize(app, 'github', '23456', invitation.invite));
  assert.equal(memberLogin.statusCode, 303, memberLogin.body);
  const memberCookie = sessionCookie(memberLogin.headers);
  const member = (await app.inject({ url: '/session', headers: { cookie: memberCookie } })).json();
  assert.equal(member.person, invitation.person);
  assert.equal((await callback(app, await authorize(app, 'github', '45678', invitation.invite))).statusCode, 403);
  assert.equal((await app.inject({
    ...upload, headers: { ...headers, cookie: memberCookie, 'x-csrf-token': member.csrf },
  })).statusCode, 403);
  assert.equal((await app.inject({ url: boardURL, headers: { cookie: memberCookie } })).statusCode, 200);
  const roleChange = { method: 'PUT' as const, url: '/members/' + member.person + '/role', payload: { role: 'admin' } };
  const memberHeaders = { ...headers, cookie: memberCookie, 'x-csrf-token': member.csrf };
  assert.equal((await app.inject({ ...roleChange, headers: memberHeaders })).statusCode, 403);
  assert.equal((await app.inject({ ...roleChange, headers })).statusCode, 204);
  assert.equal((await app.inject({ ...upload, headers: memberHeaders })).statusCode, 200);
  const roleEvent = inspect.prepare(`
    SELECT happened_at, previous_role, resulting_role FROM auth_events WHERE action = 'role_changed'
  `).get();
  assert.ok(Number(roleEvent?.happened_at) > 0);
  assert.equal(roleEvent?.previous_role, 'member');
  assert.equal(roleEvent?.resulting_role, 'admin');
  const expired = (await app.inject({
    method: 'POST', url: '/invites', headers, payload: { name: 'expired member' },
  })).json();
  now += inviteLifetime + 1;
  assert.equal((await callback(app, await authorize(app, 'github', '92345', expired.invite))).statusCode, 403);
  assert.equal((await app.inject({ url: '/session', headers: { cookie: ownerCookie } })).statusCode, 401);
  const questionPath = '/mirrors/project-beta/machine-alpha/questions/deliverable-beta/q-1';
  const expiredCard = await app.inject({ url: questionPath, headers: { cookie: ownerCookie } });
  assert.equal(expiredCard.statusCode, 303);
  const resume = new URL(String(expiredCard.headers.location), origin);
  assert.equal(resume.searchParams.get('returnTo'), questionPath);
  const signInScreen = await app.inject({ url: resume.pathname + resume.search });
  assert.match(signInScreen.body, /returnTo=%2Fmirrors%2Fproject-beta%2Fmachine-alpha%2Fquestions%2Fdeliverable-beta%2Fq-1/);
  const remote = await callback(app,
    await authorize(app, 'oidc', 'fixture-owner', undefined, undefined, '//example.test/mirrors'));
  assert.equal(remote.headers.location, '/mirrors');
  const newOwner = await callback(app,
    await authorize(app, 'oidc', 'fixture-owner', undefined, undefined, questionPath));
  assert.equal(newOwner.headers.location, questionPath);
  const fresh = sessionCookie(newOwner.headers);
  const data = (await app.inject({ url: '/session', headers: { cookie: fresh } })).json();
  assert.equal((await app.inject({
    method: 'POST', url: '/logout', headers: { origin, cookie: fresh, 'x-csrf-token': data.csrf },
  })).statusCode, 204);
  assert.equal((await app.inject({ url: '/session', headers: { cookie: fresh } })).statusCode, 401);
  assert.ok(Number(inspect.prepare("SELECT count(*) AS total FROM auth_events WHERE action IN ('login', 'login_failed', 'invite_issued', 'invite_redeemed')").get()?.total) > 5);
});

test('session has an absolute lifetime even when kept active', async t => {
  const store = await BoardStore.open();
  t.after(() => store.close());
  const first = { provider: 'oidc', instance: 'https://oidc.example.test', subject: 'fixture-owner' } as const;
  const start = Date.now();
  const ticket = await store.auth.signIn(scope, first, first, null, start);
  assert.ok(ticket);
  for (let time = start; time < start + sessionLifetime; time += sessionIdle / 2) {
    assert.ok(await store.auth.session(ticket, time));
  }
  assert.equal(await store.auth.session(ticket, start + sessionLifetime), undefined);
});

test('login and invite redemption initiation are rate-limited', async t => {
  const store = await BoardStore.open();
  t.after(() => store.close());
  const github = githubProvider(client);
  const login: LoginConfig = {
    origin: new URL(origin), scope, firstProvider: 'github', firstSubject: '12345', trustProxy: [],
  };
  const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, login, [github]) });
  t.after(() => app.close());
  for (let i = 0; i < 10; i += 1) {
    assert.equal((await app.inject({ url: '/auth/github/start' })).statusCode, 303);
    assert.equal((await app.inject({
      method: 'POST', url: '/auth/github/start', headers: { origin }, payload: { invite: 'a'.repeat(43) },
    })).statusCode, 303);
  }
  assert.equal((await app.inject({ url: '/auth/github/start' })).statusCode, 429);
  assert.equal((await app.inject({
    method: 'POST', url: '/auth/github/start', headers: { origin }, payload: { invite: 'a'.repeat(43) },
  })).statusCode, 429);
});

test('unverified accounts need an invite for that same person before login', async t => {
  const store = await BoardStore.open();
  t.after(() => store.close());
  const first = { provider: 'oidc', instance: 'https://oidc.example.test', subject: 'fixture-owner' } as const;
  const subject = { provider: 'github', instance: 'https://github.com', subject: '23456' } as const;
  const now = Date.now();
  const ticket = await store.auth.signIn(scope, first, first, null, now);
  assert.ok(ticket);
  const admin = await store.auth.session(ticket, now);
  assert.ok(admin);
  const target = await store.createPerson(scope.org, admin.id, 'member');
  await store.addAccount(scope.org, admin.id, target, {
    type: 'github', instance: subject.instance, handle: subject.subject, verified: false,
  });
  assert.equal(await store.auth.signIn(scope, subject, first, null, now), undefined);
  const mismatched = await store.auth.issueInvite(scope, admin.id, { name: 'other member' }, now);
  assert.ok(mismatched);
  assert.equal(await store.auth.signIn(scope, subject, first, digest(mismatched.invite), now), undefined);
  const accepted = await store.auth.issueInvite(scope, admin.id, { id: target }, now);
  assert.ok(accepted);
  const session = await store.auth.signIn(scope, subject, first, digest(accepted.invite), now);
  assert.ok(session);
  assert.equal((await store.auth.session(session, now))?.id, target);
  await store.deletePerson(scope.org, admin.id, target);
  assert.equal(await store.auth.session(session, now), undefined);
});

test('OIDC rejects incorrect nonce and signature before any owner can sign in', async t => {
  const store = await BoardStore.open();
  const mock = await startMock();
  t.after(async () => { await mock.close(); await store.close(); });
  const provider = await oidcProvider(new URL(mock.origin), client, true);
  const login: LoginConfig = {
    origin: new URL(origin), scope, firstProvider: 'oidc', firstSubject: 'fixture-owner', trustProxy: [],
  };
  const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, login, [provider]) });
  t.after(() => app.close());
  for (const failure of ['nonce', 'signature'] as const) {
    const flow = await authorize(app, 'oidc', 'fixture-owner', undefined, failure);
    assert.equal((await callback(app, flow)).statusCode, 403);
  }
  assert.equal((await callback(app, await authorize(app, 'oidc', 'fixture-owner'))).statusCode, 303);
});
