import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { createHmac, randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { readFileSync } from 'node:fs';
import { createInterface } from 'node:readline';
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

const examples = JSON.parse(readFileSync(new URL('../../schemas/fixtures/work-board-contact.json', import.meta.url), 'utf8')) as {
  entryPoints: { punctuatedLabel: string; symbolLabel: string; actorCollision: string; registeredHandle: string;
    budgetWords: number; budgetCandidates: number };
  contact: Array<[string, boolean]>;
  lineMask: Array<[string, string]>;
  budget: Array<{ mode: 'erasedLegacy' | 'erasedModern'; unit: string; repeat: number; operations: number;
    bytes: number; expected: string; operationsLeft: number; bytesLeft: number; checked: number }>;
  modes: Array<['key' | 'legacyKey' | 'known' | 'knownProse' | 'importLegacy' | 'legacyLabel' | 'erasedLegacy' | 'erasedModern',
    string, string[], boolean]>;
};

test('portable Work Board contact matcher has Python and TypeScript parity', async () => {
  const { contactCandidates, contactKeyName, erasureBudget, hasHandle, normalizeContact, scanErasedCandidates, unsafeText } =
    await import('../src/board-contact.ts');
  for (const [value, unsafe] of examples.contact) assert.equal(unsafeText(value), unsafe, value);
  for (const [value, expected] of examples.lineMask) {
    assert.equal(normalizeContact(value, 'contact', true), expected, JSON.stringify(value));
  }
  for (const [mode, input, labels, expected] of examples.modes) {
    let actual;
    if (mode === 'known' || mode === 'knownProse' || mode === 'importLegacy') {
      actual = hasHandle(input, new Set(labels), mode);
    } else if (mode === 'key' || mode === 'legacyKey') {
      actual = contactKeyName(input, mode);
    } else {
      const membership = new Set(labels.map(label => normalizeContact(label, mode)));
      const candidates = mode === 'legacyLabel' ? [input] : contactCandidates(input, mode);
      actual = false;
      for (const candidate of candidates) {
        if (membership.has(normalizeContact(candidate, mode))) {
          actual = true;
          break;
        }
      }
    }
    assert.equal(actual, expected, JSON.stringify([mode, input]));
  }
  for (const example of examples.budget) {
    const work = { operations: example.operations, bytes: example.bytes };
    const checked = new Set<string>();
    const result = scanErasedCandidates(example.unit.repeat(example.repeat), [example.mode], candidate => {
      assert.equal(checked.has(candidate), false);
      checked.add(candidate);
      return false;
    }, work);
    assert.deepEqual([result, work.operations, work.bytes, checked.size],
      [example.expected, example.operationsLeft, example.bytesLeft, example.checked], JSON.stringify(example));
  }
  assert.equal(erasureBudget.perValue, examples.entryPoints.budgetCandidates);
  const long = Array.from({ length: examples.entryPoints.budgetWords }, (_, index) => 'clean' + index).join(' ');
  const scan = contactCandidates(long, 'erasedLegacy');
  for (let count = 0; count <= erasureBudget.perValue; count++) assert.equal(scan.next().done, false);
  assert.equal(unsafeText('akm_' + 'x'.repeat(43)), true);
  const python = spawnSync('python3', ['-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_board_contact.py', '-q'],
    { cwd: new URL('../../', import.meta.url), encoding: 'utf8', timeout: 15_000 });
  assert.equal(python.status, 0, python.stderr || python.error?.message);
});

const scope = { org: 'fixture-org', project: 'fixture-project' };
const actor = { provider: 'oidc', instance: 'fixture-provider', subject: 'fixture-owner' } as const;
const origin = 'https://board.example.test';
const name = examples.entryPoints.registeredHandle;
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
  return { config, app, store, engine, source, api, html, bearer, cookie, viewer, grant, question, clean, register, seedBoard };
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
  for (const scenario of ['slugs', 'legacy', 'modern'] as const) {
    test(backend + ': schema cleanup ' + scenario, { timeout: 45_000 }, async t => {
      const f = await setup(t, backend);
      const source = randomUUID();
      const api = f.api.replace(f.source, source);
      const origin = await f.app.listen({ host: '127.0.0.1', port: 0 });
      const driver = spawn('python3', [new URL('./cli-fixture.py', import.meta.url).pathname, '--schema-cleanup'],
        { stdio: ['pipe', 'pipe', 'pipe'] });
      let diagnostics = '';
      driver.stderr.setEncoding('utf8').on('data', chunk => { diagnostics += chunk; });
      const closed = once(driver, 'close');
      t.after(() => { if (driver.exitCode === null) driver.kill(); });
      const lines = createInterface({ input: driver.stdout })[Symbol.asyncIterator]();
      const label = scenario === 'slugs' ? examples.entryPoints.actorCollision : examples.entryPoints.symbolLabel;
      const spelling = scenario === 'modern' ? '［！］' : label;
      const safeLines = examples.contact.filter(([input, unsafe]) => !unsafe && input.startsWith('Before'))
        .map(([input]) => input);
      driver.stdin.write(JSON.stringify({ ...scope, source, person: f.viewer.id, token: f.grant.token, origin,
        label, spelling, safeLines, scenario: scenario === 'slugs' ? 'slugs' : 'symbols' }) + '\n');
      const phase = async (expected: string) => {
        const reply = (await lines.next()).value;
        if (reply === undefined) await closed;
        assert.equal(reply, expected, diagnostics);
      };
      await phase('published');
      if (scenario === 'slugs') {
        const published = await f.app.inject({ url: api, headers: f.bearer });
        assert.equal(published.statusCode, 200);
        assert.deepEqual(published.json().board.ext['x-fixture'].adapter_lines, safeLines);
      }
      const stored = () => f.engine.transaction(false, async db =>
        (await db.get('SELECT board FROM mirror_sources WHERE org = ? AND project = ? AND source = ?',
          scope.org, scope.project, source))?.board);
      const before = await stored();
      const erased = await f.store.createPerson(scope.org, f.viewer.id, label);
      await f.store.deletePerson(scope.org, f.viewer.id, erased);
      const deleted = await f.engine.transaction(false, db =>
        db.get('SELECT name, deleted FROM persons WHERE org = ? AND id = ?', scope.org, erased));
      assert.equal(deleted?.name, null);
      assert.ok(deleted?.deleted);
      const after = await stored();
      if (scenario !== 'slugs') {
        await f.engine.transaction(true, async db => {
          const digests = await db.all('SELECT digest FROM erased_labels WHERE org = ? AND person = ?', scope.org, erased);
          assert.equal(digests.length, 2);
          for (const { digest } of digests) {
            if (scenario === 'legacy' || !String(digest).startsWith('v2:')) {
              await db.run('DELETE FROM erased_labels WHERE org = ? AND digest = ?', scope.org, digest);
            }
          }
          if (scenario === 'legacy') {
            const key = String((await db.get('SELECT key FROM erasure_key WHERE id = 1'))?.key);
            const digest = createHmac('sha256', key)
              .update(JSON.stringify([scope.org, label.normalize('NFC').toLowerCase()])).digest('hex');
            await db.run('INSERT INTO erased_labels VALUES (?, ?, ?)', scope.org, digest, erased);
          }
        });
        const replaceFixture = (board: unknown) => f.engine.transaction(true, db =>
          db.run('UPDATE mirror_sources SET board = ? WHERE org = ? AND project = ? AND source = ?',
            String(board), scope.org, scope.project, source));
        await replaceFixture(before);
        const read = await f.app.inject({ url: api, headers: f.bearer });
        assert.equal(read.statusCode, 200);
        assert.match(read.body, /Keep the clean question/);
        await replaceFixture(after);
        driver.stdin.write('continue\n');
        await phase('re-uploaded');
        const push = await f.app.inject({ url: api, headers: f.bearer });
        assert.equal(push.statusCode, 200);
        assert.equal(push.json().board.items.work.title, 'Changed title');
        const storedAfterPush = await stored();
        assert.deepEqual([String(after), push.body, String(storedAfterPush), read.body].map(body => body.includes(spelling)),
          [false, false, false, false], 'erased punctuation label survived deletion, real re-upload, storage, or stale read');
      }
      driver.stdin.write('continue\n');
      await phase('owner cleaned');
      if (scenario === 'slugs') {
        driver.stdin.write('continue\n');
        await phase('unsupported pending');
      }
      driver.stdin.end();
      assert.equal((await closed)[0], 0);
    });
  }

  for (const label of [examples.entryPoints.punctuatedLabel, examples.entryPoints.actorCollision]) {
    test(backend + ': owner cleanup preserves routing and erases ' + label, { timeout: 45_000 }, async t => {
      const f = await setup(t, backend);
      const source = randomUUID();
      const api = f.api.replace(f.source, source);
      const origin = await f.app.listen({ host: '127.0.0.1', port: 0 });
      const driver = spawn('python3', [new URL('./cli-fixture.py', import.meta.url).pathname, '--owner-projection'],
        { stdio: ['pipe', 'pipe', 'inherit'] });
      const closed = once(driver, 'close');
      t.after(() => { if (driver.exitCode === null) driver.kill(); });
      const lines = createInterface({ input: driver.stdout })[Symbol.asyncIterator]();
      driver.stdin.write(JSON.stringify({ ...scope, source, person: f.viewer.id, token: f.grant.token, origin, label }) + '\n');
      assert.equal((await lines.next()).value, 'published');
      const erased = await f.store.createPerson(scope.org, f.viewer.id, label);
      await f.store.deletePerson(scope.org, f.viewer.id, erased);
      const read = async (revision: number) => {
        const reply = await f.app.inject({ url: api, headers: f.bearer });
        assert.equal(reply.statusCode, 200);
        assert.equal(reply.json().revision, revision);
        const questions = reply.json().board.items.work.questions;
        assert.deepEqual(questions.map((question: { id: string }) => question.id), ['clean']);
        assert.match(questions[0].text, /Fixture Juno\./);
      };
      if (label === examples.entryPoints.punctuatedLabel) await read(2);
      driver.stdin.write('continue\n');
      assert.equal((await lines.next()).value, 're-uploaded');
      if (label === examples.entryPoints.punctuatedLabel) await read(3);
      driver.stdin.write('continue\n');
      assert.equal((await lines.next()).value, 'owner cleaned');
      const target = { ...scope, source };
      const card = await f.store.mirrorEvents.questionCard(target, f.viewer.id, 'work', 'clean');
      assert.equal((await f.store.mirrorEvents.submit(target, f.viewer.id, 'work', 'clean', 'Proceed', null, false,
        undefined, card.version)).sequence, 1);
      driver.stdin.end('continue\n');
      assert.equal((await lines.next()).value, 'clean routed');
      assert.equal((await closed)[0], 0);
      const [proof] = await f.store.mirrorEvents.read(target, f.grant.token, 0, 2, 1);
      assert.equal(proof?.status, 'delivered');
      if (label === examples.entryPoints.actorCollision) await read(3);

      const board = fixture('kit');
      const scopedKey = 'Note (' + label + ') before proceeding';
      board.ext = { 'x-fixture': { [scopedKey]: 'Erased fixture value', title: 'Clean extension' } };
      const reuploaded = await f.app.inject({ method: 'PUT', url: f.api, headers: f.bearer,
        payload: { board, machine: 'Fixture machine', revision: 1, routingVersion: 2,
          receiptVersion: 1, sourcePerson: f.viewer.id } });
      assert.equal(reuploaded.statusCode, 200);
      const visible = await f.app.inject({ url: f.api, headers: f.bearer });
      assert.deepEqual(visible.json().board.ext['x-fixture'], { title: 'Clean extension' });
    });
  }

  test(backend + ': CLI title-only reupload cannot restore an erased question or machine label', { timeout: 45_000 }, async t => {
    const f = await setup(t, backend);
    // Let the real CLI create its own first snapshot and save its push fingerprint.
    const source = randomUUID();
    const api = f.api.replace(f.source, source);
    const origin = await f.app.listen({ host: '127.0.0.1', port: 0 });
    const driver = spawn('python3', [new URL('./cli-fixture.py', import.meta.url).pathname, '--erasure-resync'],
      { stdio: ['pipe', 'pipe', 'inherit'] });
    const closed = once(driver, 'close');
    t.after(() => { if (driver.exitCode === null) driver.kill(); });
    const lines = createInterface({ input: driver.stdout })[Symbol.asyncIterator]();
    driver.stdin.write(JSON.stringify({ ...scope, source, person: f.viewer.id, token: f.grant.token, origin }) + '\n');
    assert.equal((await lines.next()).value, 'uploaded');
    const erased = await f.store.createPerson(scope.org, f.viewer.id, 'Erased fixture contact');
    await f.engine.transaction(true, async db => {
      const key = String((await db.get('SELECT key FROM erasure_key'))?.key);
      const digest = createHmac('sha256', key).update(JSON.stringify([scope.org, name])).digest('hex');
      await db.run('INSERT INTO erased_labels VALUES (?, ?, ?)', scope.org, digest, erased);
      await db.run('UPDATE persons SET deleted = 1, name = NULL WHERE org = ? AND id = ?', scope.org, erased);
      const row = await db.get('SELECT board FROM mirror_sources WHERE org = ? AND project = ? AND source = ?',
        scope.org, scope.project, source);
      const board = JSON.parse(String(row?.board));
      board.items.work.questions = board.items.work.questions.filter((q: { id: string }) => q.id !== 'historic');
      await db.run('UPDATE mirror_sources SET board = ?, machine = ? WHERE org = ? AND project = ? AND source = ?',
        JSON.stringify(board).replaceAll(name, 'withheld'), 'Withheld', scope.org, scope.project, source);
    });
    async function read(revision: number, title: string) {
      const response = await f.app.inject({ url: api, headers: f.bearer });
      assert.equal(response.statusCode, 200);
      assert.equal(response.json().revision, revision);
      assert.equal(response.json().board.items.work.title, title);
      assert.match(response.body, /Keep the clean question/);
      assert.deepEqual([JSON.stringify(response.json().board).includes(name), response.json().machine.includes(name)],
        [false, false], 'erased question and machine label must remain withheld');
    }
    driver.stdin.write('continue\n');
    assert.equal((await lines.next()).value, 'unchanged');
    await read(1, 'Initial title');
    driver.stdin.write('continue\n');
    assert.equal((await lines.next()).value, 'changed');
    await read(2, 'Changed title');
    driver.stdin.write('continue\n');
    assert.equal((await lines.next()).value, 'changed again');
    await read(3, 'Changed again');
    driver.stdin.write('continue\n');
    assert.equal((await lines.next()).value, 'machine changed');
    await read(4, 'Changed again');
    assert.equal((await f.app.inject({ url: api, headers: f.bearer })).json().machine, 'Clean changed machine');
    driver.stdin.end('continue\n');
    assert.equal((await lines.next()).value, 'owner cleaned');
    assert.equal((await closed)[0], 0);
  });

  test(backend + ': both write orders protect compatibility spellings, and exhaustion preserves stored clean fields', async t => {
    const f = await setup(t, backend);
    const erasedLabel = 'Ｆｉｘｔｕｒｅ．Ｐｅｒｓｏｎ';
    const erased = await f.store.createPerson(scope.org, f.viewer.id, erasedLabel);
    const imported = fixture('kit');
    const historic = { ...f.question, text: 'Ask (' + erasedLabel + '), then continue.' };
    const board = fixture('kit');
    const item = (board.items as Record<string, typeof board>)['deliverable-beta'];
    item.questions = [historic, f.clean];
    board.ext = { 'x-fixture': { [erasedLabel]: 'Private extension value', title: 'Clean extension' } };
    const send = (revision: number, candidate = board) => f.app.inject({ method: 'PUT', url: f.api, headers: f.bearer,
      payload: { board: candidate, machine: 'Machine for (' + erasedLabel + ').', revision, routingVersion: 2,
        receiptVersion: 1, sourcePerson: f.viewer.id } });
    const get = () => f.app.inject({ url: f.api, headers: f.bearer });
    assert.equal((await send(1)).json().revision, 2);
    assert.match((await get()).body, /Ｆｉｘｔｕｒｅ/);
    imported.ext = { 'x-fixture': { [erasedLabel]: 'Private extension value', title: 'Clean extension' } };
    await f.store.importBoard(scope, f.viewer.id, 'prior-source', imported);
    await f.store.deletePerson(scope.org, f.viewer.id, erased);
    const persisted = await f.engine.transaction(false, db => db.get(
      'SELECT board, machine FROM mirror_sources WHERE org = ? AND project = ? AND source = ?', scope.org, scope.project, f.source));
    assert.doesNotMatch(JSON.stringify(persisted), /Ｆｉｘｔｕｒｅ|Private extension value/);
    assert.match(await f.store.exportBoard(scope, f.viewer.id, 'prior-source'), /Clean extension/);
    await assert.rejects(f.store.importBoard(scope, f.viewer.id, 'new-source', imported), /unsafe_board/);
    historic.text = 'Ask (Fixture.Person), then continue.';
    item.title = 'New title';
    const reupload = await send(2);
    assert.equal(reupload.statusCode, 200);
    const visible = await get();
    assert.match(visible.body, /New title.*|Keep the clean question/);
    assert.doesNotMatch(visible.body, /Fixture\.Person|Ｆｉｘｔｕｒｅ|Private extension value/);
    assert.match(visible.body, /Keep the clean question/);
    assert.equal(visible.json().revision, 3);

    const longClean = Array.from({ length: examples.entryPoints.budgetWords }, (_, index) => 'clean' + index).join(' ');
    const longBoard = structuredClone(board);
    ((longBoard.items as Record<string, typeof board>)['deliverable-beta']).questions = [f.clean, { ...historic, text: longClean }];
    const exhausted = await send(3, longBoard);
    assert.equal(exhausted.json().error, 'erasure_check_incomplete');
    assert.equal((await get()).json().revision, 3);
    // A long clean row saved before the tombstone remains intact in storage.
    await f.engine.transaction(true, db => db.run('UPDATE mirror_sources SET board = ? WHERE org = ? AND project = ? AND source = ?',
      JSON.stringify(longBoard), scope.org, scope.project, f.source));
    assert.match((await get()).body, /Keep the clean question/);
    assert.doesNotMatch((await get()).body, /clean109/);
    const after = await f.engine.transaction(false, db => db.get(
      'SELECT board FROM mirror_sources WHERE org = ? AND project = ? AND source = ?', scope.org, scope.project, f.source));
    assert.match(String(after?.board), /clean109/);
  });

  test(backend + ': erasure matches whole and multiword labels without rebinding a separate typed identity', async t => {
    const f = await setup(t, backend);
    const label = 'Fixture shared label';
    const shared = await f.store.createPerson(scope.org, f.viewer.id, label);
    const separate = await f.store.createPerson(scope.org, f.viewer.id, label);
    await f.store.deletePerson(scope.org, f.viewer.id, shared);
    const budget = Array.from({ length: 95 }, (_, index) => 'historic' + index).join(' ');
    const long = await f.store.createPerson(scope.org, f.viewer.id, budget);
    await f.store.deletePerson(scope.org, f.viewer.id, long);
    const fixed = await f.store.createPerson(scope.org, f.viewer.id, 'title');
    await f.store.deletePerson(scope.org, f.viewer.id, fixed);
    const state = fixture('kit');
    const item = (state.items as Record<string, typeof state>)['deliverable-beta'];
    item.owner = label;
    item.owner_identity = { kind: 'person', id: separate, name: label };
    item.questions = [{ ...f.question, text: budget }, { ...f.clean, text: 'Ask (' + label + '), then continue.' },
      { ...f.clean, id: 'q-3', global_id: 'similar-question', text: 'Ask Fixture shared labeling?' }];
    state.ext = { 'x-fixture': { title: 'Erase this extension entry', kept: 'Keep this example' } };
    const response = await f.app.inject({ method: 'PUT', url: f.api, headers: f.bearer, payload: {
      revision: 1, machine: 'Clean fixture machine', board: state, routingVersion: 2, receiptVersion: 1, sourcePerson: f.viewer.id,
    } });
    assert.equal(response.statusCode, 200);
    const published = (await f.app.inject({ url: f.api, headers: f.bearer })).json().board;
    const projected = published.items['deliverable-beta'];
    assert.equal(projected.title, item.title);
    assert.equal(projected.owner_identity.id, separate);
    assert.equal(projected.owner_identity.name, 'deleted person');
    assert.deepEqual(projected.questions.map((q: { id: string }) => q.id), ['q-3']);
    assert.deepEqual(published.ext, { 'x-fixture': { kept: 'Keep this example' } });

    const otherOwner = await f.store.createOrganization('other-org', 'Owner');
    const other = { org: 'other-org', project: scope.project };
    await f.store.createProject(other, otherOwner, otherOwner);
    const grant = await f.store.mirrorGrants.issue(other.org, otherOwner, 'Fixture grant', [other.project]);
    const source = { ...other, source: randomUUID() };
    const clean = fixture('kit');
    ((clean.items as Record<string, typeof clean>)['deliverable-beta']).title = label;
    await f.store.mirrors.push(source, grant.token, { revision: 0, board: clean, machine: label });
    const separateMirror = await f.store.mirrors.read(source, { token: grant.token });
    assert.equal(separateMirror.machine, label);
    assert.match(JSON.stringify(separateMirror.board), /Fixture shared label/);
  });

  test(backend + ': upgrade guards legacy fullwidth fingerprints and sweeps unsafe source keys and placements', async t => {
    const f = await setup(t, backend);
    const fullwidth = 'ｓａｍｐｌｅ．ｐｅｒｓｏｎ';
    const punctuated = examples.entryPoints.punctuatedLabel;
    const retired = await f.store.createPerson(scope.org, f.viewer.id, 'Retired fixture');
    const board = fixture('kit');
    const items = board.items as Record<string, typeof board>;
    items['deliverable-beta'].activity = [
      { at: '2026-01-02T03:04:05Z', agent: null, text: 'Contact (' + fullwidth + ').' },
      { at: '2026-01-02T03:04:06Z', agent: null, text: 'Contact (' + punctuated + ') before proceeding.' },
    ];
    items['legacy-source'] = { ...items['deliverable-beta'], deliverable: 'legacy-source', global_id: 'retired-record',
      title: 'Contact (' + fullwidth + ').', owner_wait: null, questions: [] };
    await f.store.importBoard(scope, f.viewer.id, 'clean-source', board);
    await f.store.importBoard(scope, f.viewer.id, 'legacy-source', board);
    await f.engine.transaction(true, async db => {
      const key = String((await db.get('SELECT key FROM erasure_key'))?.key);
      for (const label of [fullwidth, 'legacy-source', punctuated]) {
        const digest = createHmac('sha256', key).update(JSON.stringify([scope.org, label.normalize('NFC').toLowerCase()])).digest('hex');
        await db.run('INSERT INTO erased_labels VALUES (?, ?, ?)', scope.org, digest, retired);
      }
      await db.run('UPDATE persons SET deleted = 1, name = NULL WHERE org = ? AND id = ?', scope.org, retired);
      await db.run('DELETE FROM migrations WHERE version = 9');
      await db.script('DROP TABLE erasure_sweep');
    });
    const inspect = (store: BoardStore) => store.exportBoard(scope, f.viewer.id, 'clean-source');
    assert.doesNotMatch(await inspect(f.store), /ｓａｍｐｌｅ|legacy-source|retired-record/);
    assert.ok(!(await inspect(f.store)).includes(punctuated));
    await assert.rejects(f.store.exportBoard(scope, f.viewer.id, 'legacy-source'), /not_found/);
    const upgraded = await BoardStore.open(f.config);
    try {
      assert.equal(await inspect(upgraded), await inspect(f.store));
      assert.match(await inspect(upgraded), /Ready to review/);
      const sources = await f.engine.transaction(false, db => db.all('SELECT source, shape FROM board_sources WHERE org = ?', scope.org));
      assert.equal(sources.length, 1);
      assert.equal(sources[0].source, 'clean-source');
      assert.doesNotMatch(String(sources[0].shape), /legacy-source|retired-record/);
      const records = await f.engine.transaction(false, db => db.all('SELECT key, payload FROM board_records WHERE org = ?', scope.org));
      assert.doesNotMatch(JSON.stringify(records), /legacy-source|retired-record|ｓａｍｐｌｅ/);
      assert.ok(!JSON.stringify(records).includes(punctuated));
      assert.ok(records.some(row => String(row.key).includes('question-id')));
    } finally {
      await upgraded.close();
    }
  });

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
