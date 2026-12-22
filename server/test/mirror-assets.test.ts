import assert from 'node:assert/strict';
import { createHash, randomUUID } from 'node:crypto';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import sharp from 'sharp';
import { createApp } from '../src/app.ts';
import { object } from '../src/contract.ts';
import { BoardStore } from '../src/database.ts';
import { eraseMirrorAssets } from '../src/mirror-assets.ts';
import { questionDisplayVersion } from '../src/mirror-events.ts';
import { createAuth } from '../src/auth.ts';
import type { Provider } from '../src/providers.ts';
import { openEngine } from '../src/sql.ts';
import { fixture } from './fixture.ts';
import { backends, testDatabase } from './storage.ts';

const origin = new URL('https://board.example.test');
const actor = { provider: 'oidc', instance: 'fixture-provider', subject: 'fixture-owner' } as const;
const scope = { org: 'org-alpha', project: 'project-beta' };

for (const backend of backends) {
  test(backend + ': raster staging deduplicates and only published source references can be read', async t => {
    const directory = await mkdtemp(join(tmpdir(), 'mirror-evidence-'));
    t.after(() => rm(directory, { recursive: true, force: true }));
    const config = await testDatabase(t, backend, join(directory, 'fixture.sqlite'));
    const store = await BoardStore.open(config);
    const engine = openEngine(config);
    t.after(() => engine.close());
    t.after(() => store.close());
    const session = await store.auth.signIn(scope, actor, actor, null, Date.now());
    assert.ok(session);
    const viewer = await store.auth.session(session, Date.now());
    assert.ok(viewer);
    const outsider = await store.createPerson(scope.org, viewer.id, 'partner');
    await store.setOrgMember(scope.org, viewer.id, outsider, 'member');
    await store.createProject({ ...scope, project: 'project-other' }, viewer.id, outsider);
    const grant = await store.mirrorGrants.issue(scope.org, viewer.id, 'machine-alpha', [scope.project], true);
    const peer = await store.mirrorGrants.issue(scope.org, viewer.id, 'machine-beta', [scope.project]);
    const source = randomUUID();
    const scoped = { ...scope, source };
    const app = await createApp({ store, fixtures: false, auth: createAuth(store.auth, {
      scope, origin, firstProvider: actor.provider, firstSubject: actor.subject, trustProxy: [],
    }, [{ name: actor.provider, instance: actor.instance } as Provider]) });
    t.after(() => app.close());

    const upload = `/orgs/${scope.org}/projects/${scope.project}/mirrors/${source}`;
    const input = await sharp({ create: { width: 10, height: 10, channels: 3, background: '#456789' } }).png().toBuffer();
    const digest = createHash('sha256').update(input).digest('hex');
    const headers = { authorization: 'Bearer ' + grant.token };
    const member = { cookie: '__Host-agent-kit-session=' + session };
    const put = await app.inject({ method: 'PUT', url: upload + '/assets/' + digest,
      headers: { ...headers, 'content-type': 'image/png' }, payload: input });
    assert.equal(put.statusCode, 201);
    const hash = put.json().hash;
    const asset = `/mirrors/${scope.project}/${source}/assets/${hash}`;
    const lookup = await app.inject({ method: 'POST', url: upload + '/assets/lookup', headers, payload: { hashes: [digest] } });
    assert.deepEqual(lookup.json(), { [digest]: hash });
    assert.equal((await app.inject({ url: asset, headers: member })).statusCode, 404);
    const board = fixture('kit');
    assert.ok(object(board.items));
    const item = board.items['deliverable-beta'];
    assert.ok(object(item) && Array.isArray(item.questions) && object(item.questions[0]));
    const question = item.questions[0];
    question.requester_identity = { kind: 'person', id: viewer.id };
    const version = questionDisplayVersion(question, [hash + ':' + digest + ':' + 'a'.repeat(64)]);
    const attachments = [{ deliverable: 'deliverable-beta', question: 'q-1', hash, input_hash: digest, manifest_hash: 'a'.repeat(64) }];
    const push = (revision: number, refs: unknown, token = headers.authorization) => app.inject({
      method: 'PUT', url: upload, headers: { authorization: token },
      payload: { board, machine: 'machine-alpha', revision, attachments: refs, routingVersion: 2, receiptVersion: 1, sourcePerson: viewer.id },
    });
    assert.equal((await push(0, [{ ...attachments[0], question: 'missing' }])).statusCode, 400);
    assert.equal((await push(0, attachments, 'Bearer ' + peer.token)).statusCode, 400);
    assert.equal((await push(0, attachments)).json().revision, 1);
    assert.equal((await push(1, attachments)).json().revision, 1);
    const image = await app.inject({ url: asset, headers: member });
    assert.equal(image.statusCode, 200);
    assert.equal(image.headers['content-type'], 'image/webp');
    assert.equal(image.headers['x-content-type-options'], 'nosniff');
    assert.equal(image.headers['cache-control'], 'no-store');
    assert.equal(createHash('sha256').update(image.rawPayload).digest('hex'), hash);
    assert.equal((await app.inject({ url: asset })).statusCode, 404);
    await assert.rejects(store.mirrorAssets.read(scoped, outsider, hash), /not_found/);
    const comment = { comment: 'Increase the spacing', pins: [{ kind: 'raster', attachment_hash: hash, x: 0.3, y: 0.75 }] };
    await assert.rejects(store.mirrorEvents.submit(scoped, viewer.id, 'deliverable-beta', 'q-1', undefined, undefined, false,
      { ...comment, pins: [{ ...comment.pins[0], attachment_hash: 'a'.repeat(64) }] }, version), /invalid_mockup_feedback/);
    const feedback = await app.inject({
      method: 'POST', url: `/mirrors/${scope.project}/${source}/answer`,
      headers: { ...member, origin: origin.origin, 'content-type': 'application/x-www-form-urlencoded' },
      payload: new URLSearchParams({ csrf: viewer.csrf, deliverable: 'deliverable-beta', question: 'q-1',
        questionVersion: version, comment: comment.comment, asset: hash, x: '0.3', y: '0.75' }).toString(),
    });
    assert.equal(feedback.statusCode, 303);
    const [entry] = (await store.mirrorEvents.inbox(scope.org, viewer.id)).entries;
    assert.deepEqual(entry.feedback, comment);
    assert.deepEqual(await store.mirrorEvents.read(scoped, grant.token, 0, 2, 1), []);
    assert.equal((await push(1, [])).json().revision, 2);
    await assert.rejects(store.mirrorEvents.submit(scoped, viewer.id, 'deliverable-beta', 'q-1', undefined, undefined,
      false, { comment: 'Old tab without a pin' }, version), /question_changed/);
    assert.equal((await app.inject({ url: asset, headers: member })).statusCode, 404);
    assert.deepEqual(await store.mirrorAssets.lookup(scoped, grant.token, [digest]), {});
    await store.mirrorAssets.stage(scoped, grant.token, digest, input, 'image/png');
    assert.equal((await push(2, attachments)).json().revision, 3);
    const retired = await store.createPerson(scope.org, viewer.id, 'Previous asker label');
    const survivor = await store.createPerson(scope.org, viewer.id, 'Current asker label');
    question.asked_by_identity = { kind: 'person', id: retired, name: 'Previous asker label' };
    const clean = { ...question, id: 'q-2', global_id: 'clean-question', text: 'Keep this example?', answer: null };
    item.questions.push(clean);
    const shared = [...attachments, { ...attachments[0], question: 'q-2' }];
    assert.equal((await push(3, shared)).json().revision, 4);
    await store.mergePerson(scope.org, viewer.id, retired, survivor);
    const references = () => engine.transaction(false, db => db.all(
      'SELECT question FROM mirror_asset_refs WHERE org = ? AND project = ? AND source = ? ORDER BY question',
      scope.org, scope.project, source));
    assert.deepEqual((await references()).map(row => row.question), ['q-1', 'q-2']);
    await store.deletePerson(scope.org, viewer.id, outsider);
    assert.equal((await app.inject({ url: asset, headers: member })).statusCode, 200);
    assert.equal((await app.inject({ url: asset })).statusCode, 404);
    assert.deepEqual((await references()).map(row => row.question), ['q-2']);

    // An independently authorized erasure of the existing shared asset has
    // project-wide effect. The historical question alone did not authorize it.
    await engine.transaction(true, db => eraseMirrorAssets(db, scope, [hash], Date.now()));
    assert.equal((await app.inject({ url: asset, headers: member })).statusCode, 404);
    assert.deepEqual(await store.mirrorAssets.lookup(scoped, grant.token, [digest]), {});
    assert.deepEqual(await store.mirrorAssets.stage(scoped, grant.token, digest, input, 'image/png'), { hash });
    assert.equal((await push(4, shared)).json().revision, 4);
    assert.equal((await app.inject({ url: asset, headers: member })).statusCode, 404);
  });
}
