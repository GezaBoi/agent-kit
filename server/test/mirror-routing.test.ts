import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash, randomBytes, randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { readFileSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { test } from 'node:test';
import { createApp } from '../src/app.ts';
import { createAuth } from '../src/auth.ts';
import { digest } from '../src/auth-store.ts';
import { object } from '../src/contract.ts';
import { BoardStore } from '../src/database.ts';
import { questionDisplayVersion, questionRevision, questionVersion } from '../src/mirror-events.ts';
import { authMigration, enrollmentMigration, initialMigration, mirrorAnswersMigration, mirrorAssetsMigration,
  mirrorMigration, mirrorRoutingMigration } from '../src/migrations.ts';
import type { Provider } from '../src/providers.ts';
import { openEngine } from '../src/sql.ts';
import { fixture } from './fixture.ts';
import { backends, openTestStore, testDatabase } from './storage.ts';

const contactExamples = JSON.parse(readFileSync(new URL('../../schemas/fixtures/work-board-contact.json', import.meta.url), 'utf8'));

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
  test(backend + ': delayed publication admits a distinct Decision for a delegated holder and advances past it',
    { timeout: 50_000 }, async t => {
      const store = await openTestStore(t, backend);
      const scope = { org: 'org-alpha', project: 'fixture-project', source: randomUUID() };
      const identity = { provider: 'oidc', instance: 'fixture', subject: 'fixture-owner' } as const;
      const session = await store.auth.signIn(scope, identity, identity, null, Date.now());
      assert.ok(session);
      const viewer = await store.auth.session(session, Date.now());
      assert.ok(viewer);
      const holder = await store.createPerson(scope.org, viewer.id, 'Fixture delegated holder');
      await store.setOrgMember(scope.org, viewer.id, holder, 'member');
      await store.setProjectMember(scope, viewer.id, holder, true);
      const grant = await store.mirrorGrants.issue(scope.org, viewer.id, 'Fixture grant', [scope.project], true);
      const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
        scope, origin: new URL('https://board.example.test'), firstProvider: identity.provider,
        firstSubject: identity.subject, trustProxy: [],
      }, [{ name: identity.provider, instance: identity.instance } as Provider]) });
      t.after(() => app.close());
      const origin = await app.listen({ host: '127.0.0.1', port: 0 });
      const driver = spawn('python3', [new URL('./cli-fixture.py', import.meta.url).pathname, '--receipt-liveness'],
        { stdio: ['pipe', 'pipe', 'pipe'] });
      const closed = once(driver, 'close');
      let diagnostics = '';
      driver.stderr.setEncoding('utf8').on('data', chunk => { diagnostics = (diagnostics + chunk).slice(-2000); });
      t.after(() => { if (driver.exitCode === null) driver.kill(); });
      const lines = createInterface({ input: driver.stdout })[Symbol.asyncIterator]();
      const cleanupLabel = String(contactExamples.entryPoints.extensionLabel);
      driver.stdin.write(JSON.stringify({ ...scope, token: grant.token, person: holder, owner: viewer.id, origin, cleanupLabel }) + '\n');
      const published = await lines.next();
      if (published.done) assert.fail('CLI did not publish the fixture: ' + JSON.stringify(await closed) + ' ' + diagnostics);
      assert.equal(published.value, 'published');
      const read = (after: number) => store.mirrorEvents.read(scope, grant.token, after, 2, 1);
      let firstProof: unknown;
      for (const [sequence, question, text, expectedStatus, reason] of [
        [1, 'first', 'Proceed', 'blocked', 'recipient'],
        [2, 'first', 'Revise', 'blocked', 'policy'],
        [3, 'next', 'Proceed', 'delivered', undefined],
      ] as const) {
        const card = await store.mirrorEvents.questionCard(scope, holder, 'work', question);
        if (sequence !== 2) await store.mirrorEvents.consent(scope, holder, 'work', question, card.version, 'approve');
        assert.equal((await store.mirrorEvents.submit(scope, holder, 'work', question, text, null, false,
          undefined, card.version)).sequence, sequence);
        driver.stdin.write('continue\n');
        if (sequence === 1) {
          assert.equal((await lines.next()).value, 'ready for erasure');
          const erased = await store.createPerson(scope.org, viewer.id, cleanupLabel);
          await store.deletePerson(scope.org, viewer.id, erased);
          driver.stdin.write('continue\n');
        }
        assert.equal((await lines.next()).value, String(sequence), diagnostics);
        const [row] = await read(sequence - 1);
        assert.ok(row && 'proof' in row);
        assert.equal(row.status, expectedStatus);
        assert.equal(row.proof.claim.reason, reason);
        assert.equal(row.proof.sequence, sequence);
        if (sequence === 1) firstProof = row.proof;
        else {
          const [original] = await read(0);
          assert.ok(original && 'proof' in original);
          assert.deepEqual(original.proof, firstProof);
        }
      }
      driver.stdin.end();
      assert.equal((await closed)[0], 0, diagnostics);
      assert.deepEqual(await read(3), []);
    });

  test(backend + ': populated v7 source replays safe terminal proofs from a previous nonzero CLI cursor',
    { timeout: 45_000 }, async t => {
      const directory = await mkdtemp(join(tmpdir(), 'mirror-receipt-cutover-'));
      t.after(() => rm(directory, { recursive: true, force: true }));
      const config = await testDatabase(t, backend, join(directory, 'store.sqlite'));
      const scope = { org: 'org-alpha', project: 'fixture-project', source: randomUUID() };
      const person = 'fixture-owner';
      const peer = randomUUID();
      const token = 'akm_' + randomBytes(32).toString('base64url');
      const legacy = openEngine(config);
      try {
        await legacy.transaction(true, async db => {
          await db.script('CREATE TABLE migrations (version INTEGER PRIMARY KEY);');
          const migrations = [initialMigration, authMigration, enrollmentMigration, mirrorMigration,
            mirrorAnswersMigration, mirrorAssetsMigration, mirrorRoutingMigration];
          for (const [index, migration] of migrations.entries()) {
            await db.script(migration);
            await db.run('INSERT INTO migrations VALUES (?)', index + 1);
          }
          await db.run('INSERT INTO orgs VALUES (?)', scope.org);
          await db.run('INSERT INTO persons (org, id, name) VALUES (?, ?, ?)', scope.org, person, 'Fixture owner');
          await db.run("INSERT INTO org_members VALUES (?, ?, 'owner')", scope.org, person);
          await db.run('INSERT INTO projects VALUES (?, ?, ?)', scope.org, scope.project, person);
          await db.run("INSERT INTO mirror_grants (org, id, issuer, label, digest) VALUES (?, 'grant', ?, 'Fixture', ?)",
            scope.org, person, createHash('sha256').update(token).digest('hex'));
          await db.run("INSERT INTO mirror_grant_projects VALUES (?, 'grant', ?, 1)", scope.org, scope.project);
          for (const source of [scope.source, peer]) {
            await db.run(`INSERT INTO mirror_sources (org, project, source, grant_id, revision, machine, last_pushed,
              board, routing_version, source_person) VALUES (?, ?, ?, 'grant', 1, 'Fixture', '2000-01-01', ?, 2, ?)`,
            scope.org, scope.project, source, JSON.stringify(fixture('kit')), person);
          }
          for (const [sequence, status] of [[1, 'delivered'], [2, 'uncertain'], [3, 'delivered'], [4, 'withdrawn'],
            [5, 'pending'], [6, 'answered_locally']] as const) {
            await db.run(`INSERT INTO mirror_answer_events (org, project, sequence, source, deliverable, question,
              question_version, actor, text, other, created_at, status, updated_at, routing_version, displayed_version)
              VALUES (?, ?, ?, ?, 'work', ?, 'legacy', ?, 'Historic Decision body', 0, '2000-01-01', ?, '2000-01-01', 2, 'legacy')`,
            scope.org, scope.project, sequence, sequence === 3 ? peer : scope.source, 'historic-' + sequence, person, status);
          }
        });
      } finally {
        await legacy.close();
      }
      const store = await BoardStore.open(config);
      t.after(() => store.close());
      const provider = { name: 'oidc', instance: 'fixture' } as Provider;
      const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
        scope, origin: new URL('https://board.example.test'), firstProvider: 'oidc', firstSubject: 'fixture', trustProxy: [],
      }, [provider]) });
      t.after(() => app.close());
      const origin = await app.listen({ host: '127.0.0.1', port: 0 });
      const events = `/orgs/${scope.org}/projects/${scope.project}/mirrors/${scope.source}/events`;
      const headers = { authorization: 'Bearer ' + token };
      const incompatible = await app.inject({ url: events + '?after=2&routingVersion=2', headers });
      assert.equal(incompatible.json().error, 'answer_delivery_disabled');
      const driver = spawn('python3', [new URL('./cli-fixture.py', import.meta.url).pathname, '--receipt-cutover'],
        { stdio: ['pipe', 'pipe', 'pipe'] });
      t.after(() => { if (driver.exitCode === null) driver.kill(); });
      let output = '', failure = '';
      driver.stdout.setEncoding('utf8').on('data', chunk => { output += chunk; });
      driver.stderr.setEncoding('utf8').on('data', chunk => { failure = (failure + chunk).slice(-2000); });
      driver.stdin.end(JSON.stringify({ ...scope, token, person, origin }) + '\n');
      assert.equal((await once(driver, 'close'))[0], 0, failure);
      const expected = [[1, 'delivered'], [2, 'review_required'], [4, 'withdrawn'], [5, 'review_required'], [6, 'answered_locally']];
      assert.deepEqual(JSON.parse(output), expected);
      const read = async (after: number) => (await app.inject({ url: events + `?after=${after}&routingVersion=2&receiptVersion=1`, headers })).json().events;
      let cursor = 0;
      for (const [sequence, status] of expected) {
        const [row] = await read(cursor);
        assert.equal(row.sequence, sequence);
        assert.equal(row.status, status);
        assert.deepEqual(row.proof.claim, { kind: 'server', status, reference: row.reference });
        assert.doesNotMatch(JSON.stringify(row), /Historic Decision body|historic-/);
        cursor = Number(sequence);
      }
      assert.deepEqual(await read(cursor), []);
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
    const snapshot = { board, machine: 'fixture', routingVersion: 2, receiptVersion: 1, sourcePerson: member };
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
    const read = () => store.mirrorEvents.read(scope, grant.token, 0, 2, 1);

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

    const existing = await submitDecision(owner, 'Advisory context for the requester');
    assert.equal(existing.sequence, 1);
    assert.ok(existing.inputId);
    const events = await read();
    assert.equal(events.length, 1);
    assert.ok('intent' in events[0]);
    assert.equal(events[0].intent, 'decision');
    assert.equal(events[0].actor, owner);
    assert.equal(events[0].sourcePerson, member);
    assert.equal(events[0].text, 'Use the focused change');
    assert.equal('feedback' in events[0], false);
    const authorization = await store.mirrorEvents.authorizeDelivery(scope, grant.token, 1, 1);
    assert.ok(authorization.authorized && authorization.event);
    assert.equal(authorization.event.consentRevision, 1);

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
    assert.deepEqual(await store.mirrorEvents.authorizeDelivery(scope, grant.token, 1, 1), { authorized: false });
    await consent(member, 'approve');
    assert.deepEqual(await store.mirrorEvents.authorizeDelivery(scope, grant.token, 1, 1), { authorized: false });
    const [withdrawn] = await read();
    assert.equal(withdrawn.status, 'withdrawn');
    assert.ok('reconcileOnly' in withdrawn && withdrawn.reconcileOnly);
    // Paseo accepted the send before withdrawal, but the first acknowledgement was interrupted.
    const claim = { kind: 'local', reference: authorization.event.reference, binding: authorization.binding,
      receipt: 'a'.repeat(64), outcome: 'accepted' };
    const accepted = await store.mirrorEvents.acknowledge(scope, grant.token, 1, claim, 1);
    assert.equal(accepted.status, 'delivered');
    assert.deepEqual(await store.mirrorEvents.acknowledge(scope, grant.token, 1, claim, 1), accepted);
    assert.equal((await read())[0].status, 'delivered');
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
    const [earlier] = await store.mirrorEvents.read(scope, grant.token, 1, 2, 1);
    const earlierClaim = { kind: 'local', reference: earlier.reference, binding: 'binding' in earlier && earlier.binding,
      receipt: 'b'.repeat(64), outcome: 'not_sent', reason: 'policy' };
    await assert.rejects(store.mirrorEvents.acknowledge(scope, grant.token, 3, earlierClaim, 1), /not_found/);
    await store.mirrorEvents.acknowledge(scope, grant.token, 2, earlierClaim, 1);
    const [last] = await store.mirrorEvents.read(scope, grant.token, 2, 2, 1);
    await store.mirrorEvents.acknowledge(scope, grant.token, 3, { ...earlierClaim, reference: last.reference,
      binding: 'binding' in last && last.binding, reason: 'local_answer' }, 1);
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
    assert.deepEqual(await store.mirrorEvents.authorizeDelivery(scope, grant.token, 2, 1), { authorized: false });
  });
}
