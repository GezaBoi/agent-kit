import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import type { LightMyRequestResponse } from 'fastify';
import { createApp } from '../src/app.ts';
import { createAuth } from '../src/auth.ts';
import { digest } from '../src/auth-store.ts';
import { object } from '../src/contract.ts';
import { BoardStore } from '../src/database.ts';
import { questionDisplayVersion, questionRevision, questionVersion } from '../src/mirror-events.ts';
import { authMigration, enrollmentMigration, initialMigration, mirrorAnswersMigration, mirrorAssetsMigration,
  mirrorMigration } from '../src/migrations.ts';
import type { Provider } from '../src/providers.ts';
import { openEngine } from '../src/sql.ts';
import { fixture } from './fixture.ts';
import { backends, openTestStore, testDatabase } from './storage.ts';

test('only current published context contributes to the displayed question revision', () => {
  const question = {
    id: 'q-1', asked_by: 'fixture-agent', asked_at: '2026-01-02T03:04:05Z',
    text: 'Ready to review?', choices: ['Yes', 'No'],
  };
  const published = { ...question, context: {
    questionRevision: questionRevision(question), contextRevision: 1, summary: 'Review the current scope',
  } };
  assert.equal(questionRevision(published), questionRevision(question));
  assert.equal(questionVersion(published), questionVersion(question));
  assert.notEqual(questionDisplayVersion(published), questionDisplayVersion(question));
  assert.notEqual(questionDisplayVersion({ ...published, context: { ...published.context, contextRevision: 2 } }),
    questionDisplayVersion(published));
  const revised = { ...question, text: 'Review the revised scope?' };
  assert.equal(questionDisplayVersion({ ...revised, context: published.context }), questionDisplayVersion(revised));
});

for (const backend of backends) {
  test(backend + ': historic mirror and inbox responses hide outside contacts on public routes', async t => {
    const directory = await mkdtemp(join(tmpdir(), 'mirror-contact-'));
    t.after(() => rm(directory, { recursive: true, force: true }));
    const config = await testDatabase(t, backend, join(directory, 'store.sqlite'));
    const store = await BoardStore.open(config);
    t.after(() => store.close());
    const scope = { org: 'fixture-org', project: 'fixture-project', source: randomUUID() };
    const peer = { ...scope, source: randomUUID() };
    const origin = 'https://board.example.test';
    const actor = { provider: 'oidc', instance: origin, subject: 'fixture-owner' } as const;
    const session = await store.auth.signIn(scope, actor, actor, null, Date.now());
    assert.ok(session);
    const viewer = await store.auth.session(session, Date.now());
    assert.ok(viewer);
    const owner = viewer.id;
    const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
      scope, origin: new URL(origin), firstProvider: actor.provider, firstSubject: actor.subject, trustProxy: [],
    }, [{ name: actor.provider, instance: actor.instance } as Provider]) });
    t.after(() => app.close());
    const browser = { cookie: '__Host-agent-kit-session=' + session };
    const grant = await store.mirrorGrants.issue(scope.org, owner, 'Fixture', [scope.project], true);
    const headers = { authorization: 'Bearer ' + grant.token };
    const board = fixture('kit');
    assert.ok(object(board.items));
    const item = board.items['deliverable-beta'];
    assert.ok(object(item) && Array.isArray(item.questions) && object(item.questions[0]));
    const question = { ...item.questions[0], id: String(item.questions[0].id), text: 'Clean fixture question', answer: null,
      requester_identity: { kind: 'person', id: owner }, intent: 'input' };
    item.questions = [question];
    const snapshot = { board, machine: 'Clean fixture machine', routingVersion: 2, sourcePerson: owner, revision: 0 };
    await store.mirrors.push(scope, grant.token, snapshot);
    const contact = { email: 'partner@example.test', phone: '+1 (202) 555-0142', handle: 'fixtureOutsideContact' };
    item.title = 'Peer conflict';
    await store.mirrors.push(peer, grant.token, { ...snapshot, machine: contact.handle });
    await store.addAccount(scope.org, owner, owner, {
      type: 'chat', instance: 'fixture', handle: contact.handle, verified: false,
    });
    const engine = openEngine(config);
    t.after(() => engine.close());
    const urls = {
      api: `/orgs/${scope.org}/projects/${scope.project}/mirrors/`,
      page: `/mirrors/${scope.project}/`,
      inbox: '/mirrors/feedback',
    };
    const dbKeys = [scope.org, scope.project, scope.source];
    await engine.transaction(true, async db => {
      for (const [id, text, note, feedback] of [
        ['fixture-clean', 'Clean feedback response', null, { comment: 'Clean fixture comment', pins: [] }],
        ['fixture-text', contact.email, null, null],
        ['fixture-note', 'Keep private', contact.phone, null],
        ['fixture-feedback', 'Keep this private too', null, { comment: contact.handle, pins: [] }],
      ] as const) {
        await db.run(`INSERT INTO mirror_question_inputs
          (org, project, source, id, deliverable, question, question_version, actor, requester_person,
           text, note, feedback, other, created_at)
          VALUES (?, ?, ?, ?, 'deliverable-beta', ?, ?, ?, ?, ?, ?, ?, 0, ?)`,
        ...dbKeys, id, question.id, questionDisplayVersion(question), owner, owner,
        text, note, feedback && JSON.stringify(feedback), '2026-01-02T03:04:05.000Z');
      }
      await db.run(`INSERT INTO mirror_answer_events
        (org, project, source, sequence, deliverable, question, question_version, actor, requester_person,
         text, note, other, created_at, updated_at, status)
        VALUES (?, ?, ?, 1, 'deliverable-beta', ?, ?, ?, ?, 'Historic Decision', ?, 0, ?, ?, 'delivered')`,
      ...dbKeys, question.id, questionVersion(question), owner, owner, contact.handle,
      '2026-01-02T03:04:05.000Z', '2026-01-02T03:04:05.000Z');
    });
    const inbox = await app.inject({ url: urls.inbox, headers: browser });
    const listing = await app.inject({ url: '/mirrors', headers: browser });
    const clean = await app.inject({ url: urls.api + scope.source, headers });
    for (const [response, expected] of [[inbox, 'Clean feedback response'], [listing, 'Clean fixture machine'],
      [clean, 'Clean fixture question']] as const) {
      assert.equal(response.statusCode, 200);
      assert.ok(response.body.includes(expected));
      for (const privateText of Object.values(contact)) assert.ok(!response.body.includes(privateText));
    }
    assert.ok(clean.json().conflicts.length > 0);
    assert.ok(!inbox.body.includes('Historic Decision'));

    // Historic contents were written before the current validators or registry entry.
    question.text = 'Contact ' + contact.email;
    const oldBoard = JSON.stringify(board);
    await engine.transaction(true, db => db.run(
      'UPDATE mirror_sources SET board = ? WHERE org = ? AND project = ? AND source = ?', oldBoard, ...dbKeys));
    for (const [url, access] of [[urls.api + scope.source, headers], [urls.page + scope.source, browser],
      [urls.page + scope.source + '/questions/deliverable-beta/' + question.id, browser]] as const) {
      const response = await app.inject({ url, headers: access });
      assert.equal(response.statusCode, 400);
      assert.ok(!response.body.includes(contact.email));
    }
    const stored = await engine.transaction(false, db => db.get(
      'SELECT board FROM mirror_sources WHERE org = ? AND project = ? AND source = ?', ...dbKeys));
    assert.equal(stored?.board, oldBoard);
  });

  test(backend + ': pre-routing responses with pending delivery require human review', async t => {
    const directory = await mkdtemp(join(tmpdir(), 'mirror-routing-'));
    t.after(() => rm(directory, { recursive: true, force: true }));
    const config = await testDatabase(t, backend, join(directory, 'store.sqlite'));
    const legacy = openEngine(config);
    try {
      await legacy.transaction(true, async db => {
        await db.script('CREATE TABLE migrations (version INTEGER PRIMARY KEY);');
        const scripts = [initialMigration, authMigration, enrollmentMigration, mirrorMigration,
          mirrorAnswersMigration, mirrorAssetsMigration];
        for (const [index, migration] of scripts.entries()) {
          await db.script(migration);
          await db.run('INSERT INTO migrations VALUES (?)', index + 1);
        }
        await db.run("INSERT INTO orgs VALUES ('fixture')");
        await db.run("INSERT INTO persons (org, id, name) VALUES ('fixture', 'owner', 'Owner')");
        await db.run("INSERT INTO org_members VALUES ('fixture', 'owner', 'owner')");
        await db.run("INSERT INTO projects VALUES ('fixture', 'project', 'owner')");
        await db.run(`INSERT INTO mirror_grants (org, id, issuer, label, digest, revoked)
          VALUES ('fixture', 'grant', 'owner', 'Fixture', 'fixture-digest', 0)`);
        await db.run("INSERT INTO mirror_grant_projects VALUES ('fixture', 'grant', 'project', 1)");
        await db.run(`INSERT INTO mirror_sources VALUES
          ('fixture', 'project', 'source', 'grant', 1, 'Fixture', '2000-01-01', '{}')`);
        for (const [sequence, status] of [[1, 'pending'], [2, 'uncertain'], [3, 'delivered']] as const) {
          await db.run(`
            INSERT INTO mirror_answer_events
              (org, project, sequence, source, deliverable, question, question_version,
               actor, text, other, created_at, status, updated_at, feedback)
            VALUES ('fixture', 'project', ?, 'source', 'item', 'question', 'v1',
              'owner', 'Decision', 0, '2000-01-01', ?, '2000-01-01', ?)
          `, sequence, status, JSON.stringify({ comment: 'Private discussion', pins: [] }));
        }
        for (let sequence = 4; sequence < 110; sequence += 1) {
          await db.run(`
            INSERT INTO mirror_answer_events
              (org, project, sequence, source, deliverable, question, question_version,
               actor, text, other, created_at, status, updated_at)
            VALUES ('fixture', 'project', ?, 'source', 'item', ?, 'v1',
              'owner', 'Unrelated answer', 0, '2000-01-01', 'delivered', '2000-01-01')
          `, sequence, 'unrelated-' + sequence);
        }
      });
    } finally {
      await legacy.close();
    }
    const store = await BoardStore.open(config);
    t.after(() => store.close());
    const scope = { org: 'fixture', project: 'project', source: 'source' };
    const review = await store.mirrorEvents.status(scope, 'owner');
    assert.deepEqual(review.statuses.filter(row => row.question === 'question').map(row => row.status),
      ['delivered', 'review_required', 'review_required']);
    await assert.rejects(store.mirrorEvents.resend(scope, 'owner', 1), /answer_not_retryable/);
    assert.deepEqual((await store.mirrorEvents.inbox(scope.org, 'owner')).entries, []);
  });

  test(backend + ': Decisions on a member source require its holder consent and Input stays private', async t => {
    const store = await openTestStore(t, backend);
    const scope = { org: 'routing-org', project: 'routing-project', source: randomUUID() };
    const owner = await store.createOrganization(scope.org, 'Project owner');
    await store.createProject(scope, owner, owner);
    const member = await store.createPerson(scope.org, owner, 'Requester');
    const other = await store.createPerson(scope.org, owner, 'Third member');
    for (const person of [member, other]) {
      await store.setOrgMember(scope.org, owner, person, 'member');
      await store.setProjectMember(scope, owner, person, true);
    }
    const grant = await store.mirrorGrants.issue(scope.org, owner, 'fixture', [scope.project], true);
    const board = fixture('kit');
    assert.ok(object(board.items));
    const item = board.items['deliverable-beta'];
    assert.ok(object(item) && Array.isArray(item.questions));
    const original = item.questions[0];
    assert.ok(object(original));
    const identity = (id: string) => ({ kind: 'person', id });
    const base = { ...original, asked_by: 'member-agent', answer: null, requester_identity: identity(member) };
    const decision = { ...base, id: 'q-1', intent: 'decision', decision_recipient_identity: identity(owner),
      decision_authority: 'project_owner' };
    const input = { ...base, id: 'q-2', global_id: 'input-id', intent: 'input' };
    const ownDecision = { ...decision, id: 'q-3', global_id: 'holder-id', decision_recipient_identity: identity(member),
      decision_authority: 'source_holder' };
    const raceDecision = { ...decision, id: 'q-4', global_id: 'race-id' };
    item.questions = [decision, input, ownDecision, raceDecision];
    const snapshot = { board, machine: 'fixture', routingVersion: 2, sourcePerson: member };
    const published = await store.mirrors.push(scope, grant.token, { ...snapshot, revision: 0 });
    await assert.rejects(store.mirrors.push(scope, grant.token,
      { ...snapshot, revision: published.revision, sourcePerson: other }), /forbidden/);
    assert.deepEqual(await store.mirrorEvents.decisionAuthority(scope, grant.token),
      { projectOwner: owner, sourceHolder: member });
    const submitDecision = (person: string, comment?: string) =>
      store.mirrorEvents.submit(scope, person, 'deliverable-beta', decision.id, 'Use the focused change', '', true,
        comment ? { comment } : undefined, questionDisplayVersion(decision));
    const consent = (person: string, action: string) =>
      store.mirrorEvents.consent(scope, person, 'deliverable-beta', decision.id, questionDisplayVersion(decision), action);
    const read = () => store.mirrorEvents.read(scope, grant.token, 0, 2);

    await assert.rejects(submitDecision(owner), /forbidden/);
    await assert.rejects(consent(other, 'approve'), /forbidden/);
    const card = await store.mirrorEvents.questionCard(scope, member, 'deliverable-beta', decision.id);
    assert.deepEqual(card.consent, { approved: false, name: 'Project owner', machine: 'fixture' });
    const origin = 'https://board.example.test';
    const actor = { provider: 'oidc', instance: origin, subject: 'fixture-owner' } as const;
    const now = Date.now();
    const ownerSession = await store.auth.signIn(scope, actor, actor, null, now, owner);
    assert.ok(ownerSession);
    const ownerView = await store.auth.session(ownerSession, now);
    assert.ok(ownerView);
    const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
      scope, origin: new URL(origin), firstProvider: actor.provider, firstSubject: actor.subject, trustProxy: [],
    }, [{ name: actor.provider, instance: actor.instance } as Provider]) });
    t.after(() => app.close());
    const headersFor = async (id: string, subject: string) => {
      const invite = await store.auth.issueInvite(scope, owner, { id }, now);
      assert.ok(invite);
      const session = await store.auth.signIn(scope, { ...actor, subject }, actor, digest(invite.invite), now);
      assert.ok(session);
      const viewer = await store.auth.session(session, now);
      assert.ok(viewer);
      return { cookie: '__Host-agent-kit-session=' + session, csrf: viewer.csrf };
    };
    const holder = await headersFor(member, 'fixture-login-amber');
    const third = await headersFor(other, 'fixture-login-green');
    const cardPath = `/mirrors/${scope.project}/${scope.source}/questions/deliverable-beta/${decision.id}`;
    const response = await app.inject({ url: cardPath, headers: { cookie: holder.cookie } });
    assert.equal(response.statusCode, 200);
    assert.match(response.body, /Send to Project owner\?/);
    const authorHeaders = { cookie: '__Host-agent-kit-session=' + ownerSession, origin,
      'content-type': 'application/x-www-form-urlencoded' };
    const refused = await app.inject({
      method: 'POST', url: cardPath + '/answer', headers: authorHeaders,
      payload: new URLSearchParams({ csrf: ownerView.csrf, questionVersion: questionDisplayVersion(decision),
        send: 'response', selection: 'write-in', other: 'Keep my Decision draft', comment: 'Keep my Input draft' }).toString(),
    });
    assert.equal(refused.statusCode, 403, refused.body);
    assert.match(refused.body, /Keep my Decision draft/);
    assert.match(refused.body, /Keep my Input draft/);
    assert.match(refused.body, /Send feedback only/);
    const approve = (auth: typeof holder) => app.inject({
      method: 'POST', url: cardPath + '/decision-consent',
      headers: { cookie: auth.cookie, origin, 'content-type': 'application/x-www-form-urlencoded' },
      payload: new URLSearchParams({ csrf: auth.csrf, questionVersion: questionDisplayVersion(decision), action: 'approve' }).toString(),
    });
    assert.equal((await approve(third)).statusCode, 403);
    const approval = await approve(holder);
    assert.equal(approval.statusCode, 303);
    assert.equal(approval.headers.location, cardPath);
    let revision = published.revision;
    const approvalSubject = { kind: 'deploy', repository_key: 'a'.repeat(64), repository: 'alpha/beta',
      repository_id: 42, ref: 'refs/heads/main', sha: 'b'.repeat(40), target: 'production',
      plan_digest: 'c'.repeat(64) };
    const reserved = { ...decision, approval_subject: approvalSubject };
    item.questions = [reserved, input, ownDecision, raceDecision];
    revision = (await store.mirrors.push(scope, grant.token, { ...snapshot, revision })).revision;
    assert.equal((await store.mirrorEvents.questionCard(scope, owner, 'deliverable-beta', decision.id)).canDecide, false);
    await assert.rejects(submitDecision(owner), /local_approval_required/);
    const since = new Date().toISOString();
    const deadline = new Date(Date.now() + 600_000).toISOString();
    item.questions = [{ ...decision, outside_wait: {
      person: 'Outside partner', since, reason: 'Waiting for clarification', interval_seconds: 600, next_check_in_at: deadline,
    } }, input, ownDecision, raceDecision];
    revision = (await store.mirrors.push(scope, grant.token, { ...snapshot, revision })).revision;
    assert.equal((await store.mirrorEvents.questionCard(scope, owner, 'deliverable-beta', decision.id)).canDecide, false);
    await assert.rejects(submitDecision(owner), /answer_waiting_outside/);
    item.questions = [{ ...decision, agent_check: { state: 'checking', reference: ownDecision.id, since, deadline } },
      input, ownDecision, raceDecision];
    revision = (await store.mirrors.push(scope, grant.token, { ...snapshot, revision })).revision;
    assert.equal((await store.mirrorEvents.questionCard(scope, owner, 'deliverable-beta', decision.id)).canDecide, false);
    await assert.rejects(submitDecision(owner), /answer_checking/);
    item.questions = [decision, input, ownDecision, raceDecision];
    revision = (await store.mirrors.push(scope, grant.token, { ...snapshot, revision })).revision;
    await assert.rejects(submitDecision(other, 'Do not store this'), /forbidden/);
    await assert.rejects(submitDecision(member), /forbidden/);
    assert.deepEqual(await read(), []);
    assert.deepEqual((await store.mirrorEvents.inbox(scope.org, member)).entries, []);

    await store.addAccount(scope.org, owner, other, {
      type: 'chat', instance: 'fixture', handle: 'fixtureOutsideContact', verified: false,
    });
    for (const contact of ['partner@example.test', '@fixture-partner', '+1 (202) 555-0142', 'fixtureOutsideContact']) {
      for (const payload of [
        { send: 'response', selection: 'write-in', other: 'Contact ' + contact, comment: '' },
        { send: 'response', selection: 'write-in', other: 'Proceed', comment: 'Contact ' + contact },
      ]) {
        const rejected: LightMyRequestResponse = await app.inject({
          method: 'POST', url: cardPath + '/answer', headers: authorHeaders,
          payload: new URLSearchParams({ ...payload, csrf: ownerView.csrf,
            questionVersion: questionDisplayVersion(decision) }).toString(),
        });
        assert.equal(rejected.statusCode, 400);
        assert.ok(!rejected.body.includes(contact));
        assert.match(rejected.body, /Remove contact details/);
        assert.deepEqual(await read(), []);
        assert.deepEqual((await store.mirrorEvents.inbox(scope.org, member)).entries, []);
      }
    }

    const existing = await submitDecision(owner, 'Advisory context for the requester');
    assert.equal(existing.sequence, 1);
    assert.ok(existing.inputId);
    const events = await read();
    assert.equal(events.length, 1);
    assert.ok('intent' in events[0] && 'text' in events[0]);
    assert.equal(events[0].intent, 'decision');
    assert.equal(events[0].actor, owner);
    assert.equal(events[0].sourcePerson, member);
    assert.equal(events[0].text, 'Use the focused change');
    assert.equal('feedback' in events[0], false);
    assert.deepEqual(await store.mirrorEvents.authorizeDelivery(scope, grant.token, 1),
      { authorized: true, consentRevision: 1 });

    const inputResult = await store.mirrorEvents.submit(scope, owner, 'deliverable-beta', input.id,
      'Consider this option', null, true, { comment: 'Try a compact layout' }, questionDisplayVersion(input));
    assert.equal(inputResult.sequence, undefined);
    assert.ok(inputResult.inputId);
    assert.equal((await read()).length, 1);
    const inbox = (await store.mirrorEvents.inbox(scope.org, member)).entries;
    assert.deepEqual(inbox.map(entry => entry.intent).sort(), ['decision', 'input', 'input']);
    assert.ok(inbox.some(entry => entry.feedback?.comment === 'Advisory context for the requester'));
    assert.ok(inbox.some(entry => entry.text === 'Consider this option'));
    for (const person of [owner, other]) {
      assert.deepEqual((await store.mirrorEvents.inbox(scope.org, person)).entries, []);
    }

    await consent(member, 'withdraw');
    assert.deepEqual(await store.mirrorEvents.authorizeDelivery(scope, grant.token, 1), { authorized: false });
    await consent(member, 'approve');
    assert.deepEqual(await store.mirrorEvents.authorizeDelivery(scope, grant.token, 1), { authorized: false });
    assert.deepEqual(await read(), [{ sequence: 1, status: 'pending', deliverable: 'deliverable-beta',
      question: decision.id, questionVersion: questionVersion(decision), displayedVersion: questionDisplayVersion(decision),
      routingVersion: 2, intent: 'decision', actor: owner, authorityPerson: owner, sourcePerson: member,
      authorityKind: 'project_owner', consentRevision: 1, retryOf: undefined, reconcileOnly: true }]);
    // Paseo accepted the send before withdrawal, but the first acknowledgement was interrupted.
    await store.mirrorEvents.acknowledge(scope, grant.token, 1, 'delivered', 2);
    await store.mirrorEvents.acknowledge(scope, grant.token, 1, 'delivered', 2);
    assert.deepEqual(await read(), [{ sequence: 1, status: 'delivered' }]);
    await store.mirrorEvents.consent(scope, member, 'deliverable-beta', ownDecision.id,
      questionDisplayVersion(ownDecision), 'approve');
    const self = await store.mirrorEvents.submit(scope, member, 'deliverable-beta', ownDecision.id,
      'Use my own preference', null, true, undefined, questionDisplayVersion(ownDecision));
    assert.equal(self.sequence, 2);
    await store.mirrorEvents.consent(scope, member, 'deliverable-beta', raceDecision.id,
      questionDisplayVersion(raceDecision), 'approve');
    const race = await store.mirrorEvents.submit(scope, owner, 'deliverable-beta', raceDecision.id,
      'Use the server decision', null, true, { comment: 'Keep the illustration' }, questionDisplayVersion(raceDecision));
    assert.equal(race.sequence, 3);
    assert.ok(race.inputId);
    await store.mirrorEvents.acknowledge(scope, grant.token, 3, 'answered_locally', 2);
    item.questions = [decision, input, ownDecision, { ...raceDecision, answer: original.answer }];
    await store.mirrors.push(scope, grant.token, { ...snapshot, revision });
    const reopened = await app.inject({ url: cardPath.replace(/q-1$/u, 'q-4'), headers: authorHeaders });
    assert.equal(reopened.statusCode, 200);
    assert.match(reopened.body, /Decision · Skipped because a local answer already applies/);
    assert.match(reopened.body, /href="#recorded-answer"/);
    assert.match(reopened.body, /<h2>Recorded answer<\/h2><p>Ready<\/p>/);
    assert.match(reopened.body, /Feedback · Available in the requester’s inbox/);
    assert.ok((await store.mirrorEvents.inbox(scope.org, member)).entries
      .some(entry => entry.intent === 'input' && entry.feedback?.comment === 'Keep the illustration'));
    await store.setProjectMember(scope, owner, member, false);
    assert.deepEqual((await store.mirrorEvents.inbox(scope.org, member)).entries, []);
    assert.deepEqual(await store.mirrorEvents.authorizeDelivery(scope, grant.token, 2), { authorized: false });
  });
}
