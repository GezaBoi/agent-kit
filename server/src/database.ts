import { authMigration, enrollmentMigration, erasureSweepMigration, initialMigration, mirrorAnswersMigration,
  mirrorAssetsMigration, mirrorMigration, mirrorReceiptMigration, mirrorRoutingMigration } from './migrations.ts';
import { randomBytes, randomUUID } from 'node:crypto';
import { boardHasHandle } from './hygiene.ts';
import { MirrorEvents } from './mirror-events.ts';
import { MirrorAssets } from './mirror-assets.ts';
import { Mirrors } from './mirrors.ts';
import { canonicalizeRedirects } from './erasure.ts';
import { MirrorGrants } from './mirror-grants.ts';
import { StoreError } from './store-error.ts';
import { AuthStore } from './auth-store.ts';
import { openEngine } from './sql.ts';
import type { DatabaseConfig, Engine, Sql } from './sql.ts';
import { BoardConflict, compose, decompose, mergeShapes } from './board.ts';
import { isBoard, normalize, object, projectErased, unsafeField } from './contract.ts';
import { normalizeContact } from './board-contact.ts';
import { erasureText, labelDigest } from './erasure-text.ts';
import type { ErasureText } from './erasure-text.ts';
import type { JsonObject } from './contract.ts';
import { maskErased } from './erasure.ts';
import { recipientPerson, resolveIdentity } from './identity.ts';
import type { GlobalId, IdentityRef } from './board.generated.ts';

export interface Scope { org: string; project: string }
export type OrgRole = 'owner' | 'admin' | 'member';
export interface Account { type: string; instance: string; handle: string; verified: boolean }
export interface Person {
  id: GlobalId;
  name: string | null;
  redirect: GlobalId | null;
  deleted: number;
}

export { StoreError } from './store-error.ts';

const access = `
  SELECT projects.org, projects.id, projects.owner, member.person, member.role
  FROM projects
  JOIN project_members AS assignment ON assignment.org = projects.org AND assignment.project = projects.id
  JOIN org_members AS member ON member.org = projects.org AND member.person = assignment.person
  JOIN persons AS viewer ON viewer.org = member.org AND viewer.id = member.person
  WHERE projects.org = ? AND projects.id = ? AND member.person = ?
    AND viewer.deleted = 0 AND viewer.redirect IS NULL
`;

export class BoardStore {
  #engine: Engine;
  readonly auth: AuthStore;
  readonly mirrorGrants: MirrorGrants;
  readonly mirrors: Mirrors;
  readonly mirrorAssets: MirrorAssets;
  readonly mirrorEvents: MirrorEvents;
  #erasureKey: string;

  private constructor(engine: Engine, key: string) {
    this.#engine = engine;
    this.auth = new AuthStore(engine);
    this.mirrorGrants = new MirrorGrants(engine);
    this.#erasureKey = key;
    this.mirrorEvents = new MirrorEvents(engine);
    this.mirrors = new Mirrors(engine,
      (db, scope, person) => this.#project(db, scope, person),
      (db, org, board, text, repair) => this.#mirrorRegistryPolicy(db, org, board, text, repair),
      (db, org, board, text) => this.#mask(db, org, board, text),
      (db, scope) => this.mirrorEvents.withdraw(db, scope));
    this.mirrorAssets = new MirrorAssets(engine, (db, scope, person) => this.#project(db, scope, person),
      (db, scope, hash) => this.mirrors.visibleEvidence(db, scope, hash));
  }

  static async open(config: DatabaseConfig = { sqlite: ':memory:' }): Promise<BoardStore> {
    const engine = openEngine(config);
    try {
      const key = await engine.transaction(true, async db => {
        await db.script('CREATE TABLE IF NOT EXISTS migrations (version INTEGER PRIMARY KEY)');
        if (!await db.get('SELECT version FROM migrations WHERE version = 1')) {
          await db.script(initialMigration);
          await db.run('INSERT INTO migrations VALUES (1)');
        }
        if (!await db.get('SELECT version FROM migrations WHERE version = 2')) {
          await db.script(authMigration);
          await db.run('INSERT INTO migrations VALUES (2)');
        }
        if (!await db.get('SELECT version FROM migrations WHERE version = 3')) {
          await db.script(enrollmentMigration);
          await db.run('INSERT INTO migrations VALUES (3)');
        }
        if (!await db.get('SELECT version FROM migrations WHERE version = 4')) {
          await db.script(mirrorMigration);
          await db.run('INSERT INTO migrations VALUES (4)');
        }
        if (!await db.get('SELECT version FROM migrations WHERE version = 5')) {
          await db.script(mirrorAnswersMigration);
          await db.run('INSERT INTO migrations VALUES (5)');
        }
        if (!await db.get('SELECT version FROM migrations WHERE version = 6')) {
          await db.script(mirrorAssetsMigration);
          await db.run('INSERT INTO migrations VALUES (6)');
        }
        if (!await db.get('SELECT version FROM migrations WHERE version = 7')) {
          await db.script(mirrorRoutingMigration);
          await db.run('INSERT INTO migrations VALUES (7)');
        }
        if (!await db.get('SELECT version FROM migrations WHERE version = 8')) {
          await db.script(mirrorReceiptMigration);
          const events = await db.all('SELECT org, project, sequence FROM mirror_answer_events');
          for (const event of events) {
            await db.run('UPDATE mirror_answer_events SET reference = ? WHERE org = ? AND project = ? AND sequence = ?',
              randomBytes(16).toString('hex'), event.org, event.project, event.sequence);
          }
          await db.run('INSERT INTO migrations VALUES (8)');
        }
        if (!await db.get('SELECT version FROM migrations WHERE version = 9')) {
          await db.script(erasureSweepMigration);
          await db.run('INSERT INTO migrations VALUES (9)');
        }
        await db.run('INSERT INTO erasure_key VALUES (1, ?) ON CONFLICT DO NOTHING', randomBytes(32).toString('hex'));
        return String((await db.get('SELECT key FROM erasure_key'))?.key);
      });
      const store = new BoardStore(engine, key);
      await store.#resumeErasureSweep();
      return store;
    } catch (error) {
      await engine.close();
      throw error;
    }
  }

  close() {
    return this.#engine.close();
  }

  // Local fixture setup. These operations are never exposed via HTTP.
  createOrganization(org: string, ownerName: string, owner: GlobalId = randomUUID()): Promise<GlobalId> {
    return this.#engine.transaction(true, async db => {
      await db.run('INSERT INTO orgs VALUES (?)', org);
      await db.run('INSERT INTO persons (org, id, name) VALUES (?, ?, ?)', org, owner, ownerName);
      await db.run("INSERT INTO org_members VALUES (?, ?, 'owner')", org, owner);
      return owner;
    });
  }

  ensureFixture(scope: Scope, owner: GlobalId) {
    return this.#engine.transaction(true, async db => {
      if (await db.get('SELECT id FROM orgs WHERE id = ?', scope.org)) return;
      await db.run('INSERT INTO orgs VALUES (?)', scope.org);
      await db.run("INSERT INTO persons (org, id, name) VALUES (?, ?, 'owner')", scope.org, owner);
      await db.run("INSERT INTO org_members VALUES (?, ?, 'owner')", scope.org, owner);
      await db.run('INSERT INTO projects VALUES (?, ?, ?)', scope.org, scope.project, owner);
      await db.run('INSERT INTO project_members VALUES (?, ?, ?)', scope.org, scope.project, owner);
    });
  }

  async #role(db: Sql, org: string, viewer: GlobalId): Promise<OrgRole> {
    const member = await db.get(`
      SELECT role FROM org_members JOIN persons ON persons.org = org_members.org AND persons.id = person
      WHERE org_members.org = ? AND person = ? AND deleted = 0 AND redirect IS NULL
    `, org, viewer);
    if (!member) throw new StoreError('not_found');
    return member.role as OrgRole;
  }

  async #admin(db: Sql, org: string, viewer: GlobalId) {
    if (await this.#role(db, org, viewer) === 'member') throw new StoreError('forbidden');
  }

  createPerson(org: string, viewer: GlobalId, name: string, id: GlobalId = randomUUID()): Promise<GlobalId> {
    return this.#engine.transaction(true, async db => {
      await this.#admin(db, org, viewer);
      await db.run('INSERT INTO persons (org, id, name) VALUES (?, ?, ?)', org, id, name);
      return id;
    });
  }

  setOrgMember(org: string, viewer: GlobalId, person: GlobalId, role: OrgRole) {
    return this.#engine.transaction(true, async db => {
      await this.#admin(db, org, viewer);
      await this.#active(db, org, person);
      const old = await db.get('SELECT role FROM org_members WHERE org = ? AND person = ?', org, person);
      await db.run(`
        INSERT INTO org_members VALUES (?, ?, ?) ON CONFLICT (org, person) DO UPDATE SET role = excluded.role
      `, org, person, role);
      if (old?.role !== role) {
        await db.run(`
          INSERT INTO auth_events (org, person, action, target, happened_at, previous_role, resulting_role)
          VALUES (?, ?, 'role_changed', ?, ?, ?, ?)
        `, org, viewer, person, Date.now(), old?.role ?? null, role);
      }
    });
  }

  createProject(scope: Scope, viewer: GlobalId, owner: GlobalId) {
    return this.#engine.transaction(true, async db => {
      await this.#admin(db, scope.org, viewer);
      await this.#role(db, scope.org, owner);
      await db.run('INSERT INTO projects VALUES (?, ?, ?)', scope.org, scope.project, owner);
      await db.run('INSERT INTO project_members VALUES (?, ?, ?)', scope.org, scope.project, owner);
    });
  }

  setProjectMember(scope: Scope, viewer: GlobalId, person: GlobalId, enabled: boolean) {
    return this.#engine.transaction(true, async db => {
      await this.#admin(db, scope.org, viewer);
      if (enabled) {
        await this.#role(db, scope.org, person);
        await db.run('INSERT INTO project_members VALUES (?, ?, ?) ON CONFLICT DO NOTHING', scope.org, scope.project, person);
      } else {
        await db.run('DELETE FROM project_members WHERE org = ? AND project = ? AND person = ?', scope.org, scope.project, person);
      }
    });
  }

  setProjectOwner(scope: Scope, viewer: GlobalId, owner: GlobalId) {
    return this.#engine.transaction(true, async db => {
      await this.#admin(db, scope.org, viewer);
      await this.#project(db, scope, owner);
      await db.run('UPDATE projects SET owner = ? WHERE org = ? AND id = ?', owner, scope.org, scope.project);
    });
  }

  async #project(db: Sql, scope: Scope, viewer: GlobalId) {
    const row = await db.get(access, scope.org, scope.project, viewer);
    if (!row) throw new StoreError('not_found');
    return row;
  }

  async #person(db: Sql, org: string, id: GlobalId): Promise<Person | undefined> {
    return await db.get('SELECT id, name, redirect, deleted FROM persons WHERE org = ? AND id = ?', org, id) as Person | undefined;
  }

  async #active(db: Sql, org: string, id: GlobalId) {
    const person = await this.#person(db, org, id);
    if (!person || person.redirect || person.deleted) throw new StoreError('inactive_person');
    return person;
  }

  async #canonical(db: Sql, org: string, id: GlobalId): Promise<Person | undefined> {
    const person = await this.#person(db, org, id);
    return person?.redirect ? await this.#person(db, org, person.redirect) : person;
  }

  async #legacy(db: Sql, org: string, label: string): Promise<Person | undefined> {
    const rows = await db.all(`
      SELECT id, name AS label FROM persons WHERE org = ? AND name IS NOT NULL
      UNION SELECT person, label FROM aliases WHERE org = ?
      UNION SELECT person, handle FROM accounts WHERE org = ? AND verified = 1
      UNION SELECT person, NULL FROM erased_labels WHERE org = ? AND digest = ?
    `, org, org, org, org, this.#labelDigest(org, label));
    const folded = normalizeContact(label, 'legacyLabel');
    const canonical = new Map<string, Person>();
    for (const row of rows) {
      if (row.label !== null && normalizeContact(String(row.label), 'legacyLabel') !== folded) continue;
      const person = await this.#canonical(db, org, String(row.id));
      if (person) canonical.set(person.id, person);
    }
    return canonical.size === 1 ? canonical.values().next().value : undefined;
  }

  async #resolve(db: Sql, scope: Scope, viewer: GlobalId, reference: IdentityRef | string) {
    const { owner } = await this.#project(db, scope, viewer);
    return resolveIdentity(reference, {
      person: id => this.#canonical(db, scope.org, id),
      legacy: label => this.#legacy(db, scope.org, label),
      owner: async () => typeof owner === 'string' ? this.#canonical(db, scope.org, owner) : undefined,
    });
  }

  resolve(scope: Scope, viewer: GlobalId, reference: IdentityRef | string) {
    return this.#engine.transaction(false, db => this.#resolve(db, scope, viewer, reference));
  }

  waitingOnViewer(scope: Scope, viewer: GlobalId, reference: IdentityRef | string): Promise<boolean> {
    return this.#engine.transaction(false, async db =>
      recipientPerson(await this.#resolve(db, scope, viewer, reference)) === (await this.#canonical(db, scope.org, viewer))?.id);
  }

  addAlias(org: string, viewer: GlobalId, person: GlobalId, label: string) {
    return this.#engine.transaction(true, async db => {
      await this.#admin(db, org, viewer);
      await this.#active(db, org, person);
      await db.run('INSERT INTO aliases VALUES (?, ?, ?)', org, person, label);
    });
  }

  addAccount(org: string, viewer: GlobalId, person: GlobalId, account: Account) {
    return this.#engine.transaction(true, async db => {
      await this.#admin(db, org, viewer);
      await this.#active(db, org, person);
      if (!account.type || !account.instance || !account.handle.trim()) throw new StoreError('invalid_account');
      if (await boardHasHandle(db, org, account.handle)) throw new StoreError('unsafe_board');
      await db.run('INSERT INTO accounts VALUES (?, ?, ?, ?, ?, ?)', org, person, account.type, account.instance, account.handle, Number(account.verified));
    });
  }

  listAccounts(org: string, viewer: GlobalId, person: GlobalId): Promise<Account[]> {
    return this.#engine.transaction(false, async db => {
      await this.#admin(db, org, viewer);
      const accounts = await db.all('SELECT type, instance, handle, verified FROM accounts WHERE org = ? AND person = ?', org, person);
      return accounts.map(row => ({
        type: String(row.type), instance: String(row.instance), handle: String(row.handle), verified: row.verified === 1,
      }));
    });
  }

  mergePerson(org: string, viewer: GlobalId, retired: GlobalId, survivor: GlobalId) {
    return this.#engine.transaction(true, async db => {
      await this.#admin(db, org, viewer);
      if (retired === survivor) throw new StoreError('invalid_merge');
      const target = await this.#active(db, org, survivor);
      const old = await this.#person(db, org, retired);
      if (old?.redirect === target.id) return;
      await this.#active(db, org, retired);
      const membership = await db.all('SELECT person, role FROM org_members WHERE org = ? AND person IN (?, ?)', org, retired, survivor);
      if (membership.some(row => row.role !== membership[0].role)) throw new StoreError('role_conflict');
      await db.run('INSERT INTO org_members SELECT org, ?, role FROM org_members WHERE org = ? AND person = ? ON CONFLICT DO NOTHING', survivor, org, retired);
      await db.run(`
        INSERT INTO project_members SELECT org, project, ? FROM project_members WHERE org = ? AND person = ? ON CONFLICT DO NOTHING
      `, survivor, org, retired);
      await db.run('UPDATE projects SET owner = ? WHERE org = ? AND owner = ?', survivor, org, retired);
      await db.run('DELETE FROM project_members WHERE org = ? AND person = ?', org, retired);
      await db.run('DELETE FROM org_members WHERE org = ? AND person = ?', org, retired);
      await db.run('DELETE FROM auth_sessions WHERE org = ? AND person = ?', org, retired);
      await db.run('DELETE FROM auth_invites WHERE org = ? AND (person = ? OR issuer = ?)', org, retired, retired);
      await db.run('UPDATE auth_enrollments SET person = ? WHERE org = ? AND person = ?', survivor, org, retired);
      await db.run('UPDATE accounts SET person = ? WHERE org = ? AND person = ?', survivor, org, retired);
      if (old?.name) await db.run('INSERT INTO aliases VALUES (?, ?, ?) ON CONFLICT DO NOTHING', org, retired, old.name);
      await db.run('UPDATE persons SET redirect = ?, name = NULL WHERE org = ? AND (id = ? OR redirect = ?)', survivor, org, retired, retired);
      await this.mirrorEvents.erase(db, org, retired);
      await this.mirrors.scrub(db, org);
      await db.run("INSERT INTO registry_events VALUES (?, ?, 'merge', ?, ?)", org, viewer, retired, survivor);
    });
  }

  deletePerson(org: string, viewer: GlobalId, id: GlobalId) {
    return this.#engine.transaction(true, async db => {
      await this.#admin(db, org, viewer);
      const person = await this.#canonical(db, org, id);
      if (!person) throw new StoreError('not_found');
      if (person.deleted) return;
      await db.run('UPDATE projects SET owner = NULL WHERE org = ? AND owner = ?', org, person.id);
      await db.run('DELETE FROM project_members WHERE org = ? AND person = ?', org, person.id);
      await db.run('DELETE FROM org_members WHERE org = ? AND person = ?', org, person.id);
      const names = (await db.all(`
        SELECT label FROM aliases JOIN persons USING (org) WHERE aliases.person = id AND org = ?
          AND (id = ? OR redirect = ?)
        UNION SELECT handle FROM accounts WHERE org = ? AND person = ?
      `, org, person.id, person.id, org, person.id)).map(row => String(row.label));
      if (person.name) names.push(person.name);
      for (const name of names) {
        await db.run('INSERT INTO erased_labels VALUES (?, ?, ?) ON CONFLICT DO NOTHING', org, this.#labelDigest(org, name), person.id);
        await db.run('INSERT INTO erased_labels VALUES (?, ?, ?) ON CONFLICT DO NOTHING',
          org, labelDigest(this.#erasureKey, org, name, true), person.id);
      }
      await db.run('DELETE FROM auth_sessions WHERE org = ? AND person = ?', org, person.id);
      await db.run('DELETE FROM auth_invites WHERE org = ? AND (person = ? OR issuer = ?)', org, person.id, person.id);
      await db.run('DELETE FROM auth_enrollments WHERE org = ? AND person = ?', org, person.id);
      await db.run('DELETE FROM accounts WHERE org = ? AND person = ?', org, person.id);
      await db.run(`
        DELETE FROM aliases WHERE org = ? AND person IN (SELECT id FROM persons WHERE org = ? AND (id = ? OR redirect = ?))
      `, org, org, person.id, person.id);
      await db.run('UPDATE persons SET name = NULL, deleted = 1 WHERE org = ? AND id = ?', org, person.id);
      await this.#scrubBoards(db, org);
      await this.mirrorEvents.erase(db, org, person.id);
      await this.#scrubMirrors(db, org);
      await db.run("INSERT INTO registry_events VALUES (?, ?, 'delete', ?, NULL)", org, viewer, person.id);
    });
  }

  async #resumeErasureSweep() {
    // Each committed org is removed from the queue in its scrub transaction.
    while (await this.#engine.transaction(true, async db => {
      const row = await db.get('SELECT org FROM erasure_sweep ORDER BY org LIMIT 1');
      if (!row) return false;
      const org = String(row.org);
      await this.#scrubBoards(db, org);
      await this.#scrubMirrors(db, org);
      await db.run('DELETE FROM erasure_sweep WHERE org = ?', org);
      return true;
    })) {
      // Start the next org in a fresh transaction.
    }
  }

  async #scrubMirrors(db: Sql, org: string) {
    const hidden = await this.mirrors.scrub(db, org);
    await this.mirrorEvents.scrubErased(db, org, hidden);
    await this.mirrorGrants.scrubErased(db, org);
  }

  #labelDigest(org: string, label: string) {
    return labelDigest(this.#erasureKey, org, label);
  }

  async #mask(db: Sql, org: string, board: JsonObject, text: ErasureText): Promise<JsonObject> {
    const ids = new Set((await db.all(`
      SELECT original.id FROM persons AS original
      JOIN persons AS canonical ON canonical.org = original.org AND canonical.id = coalesce(original.redirect, original.id)
      WHERE original.org = ? AND canonical.deleted = 1
    `, org)).map(row => String(row.id)));
    return maskErased(board, {
      id: id => ids.has(id),
      label: label => text.match(label) === 'match',
    }) as JsonObject;
  }

  async #mirrorRegistryPolicy(db: Sql, org: string, board: JsonObject, text: ErasureText, repair = false) {
    const redirects = new Map((await db.all(`
      SELECT old.id, active.id AS target, active.name, active.deleted FROM persons AS old
      JOIN persons AS active ON active.org = old.org AND active.id = old.redirect WHERE old.org = ?
    `, org)).map(row => [String(row.id), {
      id: String(row.target), name: row.deleted ? null : String(row.name),
    }]));
    const canonical = canonicalizeRedirects(board, redirects) as JsonObject;
    const masked = await this.#mask(db, org, canonical, text);
    const projection = projectErased(masked, text, 'StoredBoard', repair);
    return { board: projection.value as JsonObject, canonical, incomplete: projection.incomplete,
      withheld: projection.matches > 0 || normalize(masked) !== normalize(canonical) };
  }

  async #scrubBoards(db: Sql, org: string) {
    const projects = await db.all('SELECT DISTINCT project FROM board_sources WHERE org = ?', org);
    for (const { project } of projects) {
      const records = await db.all('SELECT key, payload FROM board_records WHERE org = ? AND project = ?', org, project);
      const byId = new Map(records.map(row => [String(row.key), JSON.parse(String(row.payload))]));
      const sources = await db.all('SELECT source, shape FROM board_sources WHERE org = ? AND project = ?', org, project);
      const placements = new Set<string>();
      const projectedRecords = new Map<string, string>();
      for (const row of sources) {
        const source = String(row.source);
        const text = await erasureText(db, org, this.#erasureKey);
        const board = compose(String(row.shape), byId);
        const masked = await this.#mask(db, org, board, text);
        const projected = projectErased(masked, text, 'StoredBoard', true);
        const sourceMatch = text.match(source);
        if (sourceMatch === 'match' || !isBoard(projected.value)) {
          await db.run('DELETE FROM board_sources WHERE org = ? AND project = ? AND source = ?', org, project, source);
          continue;
        }
        const next = decompose(projected.value, source);
        for (const entry of next.records.values()) {
          placements.add(entry.key);
          projectedRecords.set(entry.key, entry.payload);
        }
        if (row.shape !== next.shape) await db.run('UPDATE board_sources SET shape = ? WHERE org = ? AND project = ? AND source = ?',
          next.shape, org, project, source);
      }
      for (const [key, payload] of projectedRecords) {
        await db.run(`INSERT INTO board_records VALUES (?, ?, ?, ?)
          ON CONFLICT (org, project, key) DO UPDATE SET payload = excluded.payload WHERE board_records.payload <> excluded.payload`,
        org, project, key, payload);
      }
      for (const { key } of records) {
        if (!placements.has(String(key))) await db.run('DELETE FROM board_records WHERE org = ? AND project = ? AND key = ?', org, project, key);
      }
    }
  }

  importBoard(scope: Scope, viewer: GlobalId, source: string, input: unknown, adminOnly = false): Promise<{ added: number }> {
    return this.#engine.transaction(true, async db => {
      const { role } = await this.#project(db, scope, viewer);
      if (adminOnly && role === 'member') throw new StoreError('forbidden');
      const handles = new Set((await db.all('SELECT handle FROM accounts WHERE org = ?', scope.org)).map(row => String(row.handle)));
      if (unsafeField(input, handles) || unsafeField(source, handles)) throw new StoreError('unsafe_board');
      if (!source.trim() || source.length > 200 || !isBoard(input)) throw new StoreError('invalid_board');
      const text = await erasureText(db, scope.org, this.#erasureKey);
      const masked = await this.#mask(db, scope.org, input, text);
      const projection = projectErased(masked, text);
      if (text.match(source) !== 'clear' || projection.removedKey || projection.incomplete) throw new StoreError('unsafe_board');
      const board = projection.value;
      if (!isBoard(board)) throw new StoreError('invalid_erasure');
      const { shape, records } = decompose(board, source);
      const allowed = [scope.org, scope.project, viewer, scope.org, scope.project] as const;
      const readRecord = `
        WITH authorized AS (${access})
        SELECT payload FROM board_records WHERE org = ? AND project = ? AND key = ? AND EXISTS (SELECT 1 FROM authorized)
      `;
      const readSource = `
        WITH authorized AS (${access})
        SELECT shape FROM board_sources WHERE org = ? AND project = ? AND source = ? AND EXISTS (SELECT 1 FROM authorized)
      `;
      const existing = await db.get(readSource, ...allowed, source);
      const merged = existing && existing.shape !== shape ? mergeShapes(String(existing.shape), shape) : shape;
      const conflicts: string[] = [];
      let added = 0;
      for (const { key, payload } of records.values()) {
        const previous = await db.get(readRecord, ...allowed, key);
        if (!previous) {
          await db.run('INSERT INTO board_records VALUES (?, ?, ?, ?)', scope.org, scope.project, key, payload);
          added += 1;
        } else if (previous.payload !== payload) {
          conflicts.push(key);
        }
      }
      if (conflicts.length) throw new BoardConflict(conflicts.filter(key => text.match(key) === 'clear'));
      if (existing?.shape !== merged) {
        await db.run(`
          INSERT INTO board_sources VALUES (?, ?, ?, ?)
          ON CONFLICT (org, project, source) DO UPDATE SET shape = excluded.shape
        `, scope.org, scope.project, source, merged);
      }
      return { added };
    });
  }

  exportBoard(scope: Scope, viewer: GlobalId, source: string): Promise<string> {
    return this.#engine.transaction(false, async db => {
      const allowed = [scope.org, scope.project, viewer, scope.org, scope.project] as const;
      const row = await db.get(`
        WITH authorized AS (${access})
        SELECT shape FROM board_sources WHERE org = ? AND project = ? AND source = ? AND EXISTS (SELECT 1 FROM authorized)
      `, ...allowed, source);
      if (!row) throw new StoreError('not_found');
      const records = await db.all(`
        WITH authorized AS (${access})
        SELECT key, payload FROM board_records WHERE org = ? AND project = ? AND EXISTS (SELECT 1 FROM authorized)
      `, ...allowed);
      const board = compose(String(row.shape), new Map(records.map(row => [String(row.key), JSON.parse(String(row.payload))])));
      const text = await erasureText(db, scope.org, this.#erasureKey);
      if (text.match(source) !== 'clear') throw new StoreError('not_found');
      const masked = await this.#mask(db, scope.org, board, text);
      const projection = projectErased(masked, text);
      if (!isBoard(projection.value)) throw new StoreError('invalid_board');
      return normalize(projection.value);
    });
  }

}
