import { mirrorProjection, organizationHandles, publicDisplayName } from './mirror-contact.ts';
import { BoardConflict, decompose } from './board.ts';
import { cleanupField, isBoard, normalize, object, projectErased, unsafeMirrorField } from './contract.ts';
import type { Json, JsonObject } from './contract.ts';
import type { Scope } from './database.ts';
import { collectMirrorAssets, replaceMirrorAssets } from './mirror-assets.ts';
import { erasureText } from './erasure-text.ts';
import type { ErasureText } from './erasure-text.ts';
import { authorizeGrant, requireMirrorOwner } from './mirror-grants.ts';
import { containsMirrorSecret } from './board-contact.ts';
import { activeProjectPerson, personId, routingVersion } from './mirror-routing.ts';
import type { Engine, Row, Sql } from './sql.ts';
import { StoreError } from './store-error.ts';

export const mirrorBodyLimit = 2 * 1024 * 1024;
export const mirrorRecordLimit = 5000;
const day = 24 * 60 * 60 * 1000;
const sourcePattern = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;

type MirrorScope = Scope & { source: string };
export type MirrorViewer = { token: string } | { person: string };
export type MirrorInput = {
  revision?: unknown; machine?: unknown; board?: unknown; attachments?: unknown;
  routingVersion?: unknown; receiptVersion?: unknown; sourcePerson?: unknown;
};
type BoardPolicy = (db: Sql, org: string, board: JsonObject, text: ErasureText, repair?: boolean) => Promise<{
  board: JsonObject;
  canonical: JsonObject;
  incomplete: boolean;
  withheld: boolean;
}>;

function withheldQuestions(original: JsonObject, projected: JsonObject) {
  const withheld = new Set<string>();
  if (!object(original.items) || !object(projected.items)) return withheld;
  for (const [deliverable, item] of Object.entries(original.items)) {
    if (!object(item) || !Array.isArray(item.questions)) continue;
    const current = projected.items[deliverable];
    const questions = new Map(object(current) && Array.isArray(current.questions)
      ? current.questions.filter(object).map(question => [question.id, normalize(question)]) : []);
    for (const question of item.questions.filter(object)) {
      if (questions.get(question.id) !== normalize(question)) withheld.add(JSON.stringify([deliverable, question.id]));
    }
  }
  return withheld;
}

function safeMachine(name: string, text: ErasureText) {
  return text.match(name) === 'clear' ? name : 'Name withheld';
}

export class RevisionConflict extends Error {
  readonly revision: number;

  constructor(revision: number) {
    super('mirror_revision_conflict');
    this.revision = revision;
  }
}

function keys(scope: MirrorScope) {
  if (!sourcePattern.test(scope.source)) throw new StoreError('not_found');
  return [scope.org, scope.project, scope.source] as const;
}

function checkRevision(expected: unknown, current: number) {
  if (typeof expected !== 'number' || !Number.isSafeInteger(expected) || expected < 0) {
    throw new StoreError('invalid_revision');
  }
  if (expected !== current) throw new RevisionConflict(current);
}

function sourceRow(db: Sql, scope: MirrorScope) {
  return db.get('SELECT * FROM mirror_sources WHERE org = ? AND project = ? AND source = ?', ...keys(scope));
}

function metadata(row: Row, now: number) {
  const lastPushed = String(row.last_pushed);
  const ageDays = Math.max(0, Math.floor((now - Date.parse(lastPushed)) / day));
  return {
    source: String(row.source),
    machine: String(row.machine),
    revision: Number(row.revision),
    lastPushed,
    stale: ageDays >= 30,
    ageDays,
  };
}

function recordLabel(board: JsonObject, path: (string | number)[]) {
  const kind = path.length === 2 ? (path[0] === 'goals' ? 'Goal' : 'Deliverable') :
    ({ owner_wait: 'Owner wait', outside_wait: 'Outside wait', answer: 'Answer' }[String(path.at(-1))] ?? 'Question');
  let title = 'Untitled';
  let record: Json | undefined = board;
  for (const part of path) {
    record = Array.isArray(record) ? record[Number(part)] : object(record) ? record[String(part)] : undefined;
    if (object(record)) {
      const label = record.title ?? record.text ?? record.reason;
      if (typeof label === 'string' && label.trim()) title = label;
    }
  }
  return { kind, title };
}

function checkDepth(input: unknown) {
  const pending: [unknown, number][] = [[input, 0]];
  while (pending.length) {
    const [value, depth] = pending.pop()!;
    if (depth > 64) throw new StoreError('mirror_depth_limit');
    if (value !== null && typeof value === 'object') {
      for (const child of Object.values(value)) pending.push([child, depth + 1]);
    }
  }
}

function changedLabels(original: Json, masked: Json | undefined, emit: (path: number[]) => void, path: number[] = []) {
  if (typeof original === 'string') {
    if (original !== masked) emit(path);
  } else if (Array.isArray(original) && Array.isArray(masked)) {
    original.forEach((value, index) => changedLabels(value, masked[index], emit, [...path, index]));
  } else if (object(original) && object(masked)) {
    Object.keys(original).sort().forEach((key, index) => changedLabels(original[key], masked[key], emit, [...path, index]));
  }
}

function validCleanup(board: JsonObject, positions: Iterable<number[]>) {
  const candidate = structuredClone(board);
  const keys = new WeakMap<JsonObject, string[]>();
  for (const position of positions) {
    let node: Json = candidate;
    for (const [offset, index] of position.entries()) {
      if (Array.isArray(node)) {
        if (offset === position.length - 1) node[index] = 'deleted person';
        else node = node[index];
      } else if (object(node)) {
        let ordered = keys.get(node);
        if (!ordered) {
          ordered = Object.keys(node).sort();
          keys.set(node, ordered);
        }
        const key: string = ordered[index];
        if (offset === position.length - 1) node[key] = 'deleted person';
        else node = node[key];
      } else {
        return false;
      }
    }
  }
  return isBoard(candidate);
}

export class Mirrors {
  readonly #engine: Engine;
  readonly #checkProject: (db: Sql, scope: Scope, person: string) => Promise<unknown>;
  readonly #registryPolicy: BoardPolicy;
  readonly #mask: (db: Sql, org: string, board: JsonObject, text: ErasureText) => Promise<JsonObject>;
  readonly #withdraw: (db: Sql, scope: MirrorScope) => Promise<void>;
  readonly #now: () => number;

  constructor(
    engine: Engine,
    checkProject: (db: Sql, scope: Scope, person: string) => Promise<unknown>,
    registryPolicy: BoardPolicy,
    mask: (db: Sql, org: string, board: JsonObject, text: ErasureText) => Promise<JsonObject>,
    withdraw: (db: Sql, scope: MirrorScope) => Promise<void>,
    now = () => Date.now(),
  ) {
    this.#engine = engine;
    this.#checkProject = checkProject;
    this.#registryPolicy = registryPolicy;
    this.#mask = mask;
    this.#withdraw = withdraw;
    this.#now = now;
  }

  push(scope: MirrorScope, token: string, input: MirrorInput) {
    return this.#engine.transaction(true, async db => {
      const grant = await authorizeGrant(db, scope, token);
      const old = await sourceRow(db, scope);
      if (old && old.grant_id !== grant) throw new StoreError('forbidden');
      if (old && old.board === null) throw new StoreError('mirror_retired');
      checkRevision(input.revision, Number(old?.revision ?? 0));
      const version = input.routingVersion ?? 1;
      const receipts = input.receiptVersion ?? 0;
      if ((receipts !== 0 && receipts !== 1) || (receipts === 1 && version !== routingVersion)) {
        throw new StoreError('invalid_routing');
      }
      if (old?.receipt_version === 1 && receipts !== 1) throw new StoreError('forbidden');
      const person = personId(input.sourcePerson) ?? null;
      if ((version !== 1 && version !== routingVersion) || (version === 1 && input.sourcePerson != null) ||
          (input.sourcePerson != null && !person)) throw new StoreError('invalid_routing');
      if (old?.routing_version === routingVersion && (version !== routingVersion || old.source_person !== person)) {
        throw new StoreError('forbidden');
      }
      if (person && !await activeProjectPerson(db, scope, person)) throw new StoreError('forbidden');
      let machine = typeof input.machine === 'string' ? input.machine.trim() : '';
      if (!machine || machine.length > 100 || /[\p{Cc}]/u.test(machine)) throw new StoreError('invalid_machine');

      checkDepth(input.board);
      if (!isBoard(input.board)) throw new StoreError('invalid_board');
      const handles = await organizationHandles(db, scope.org);
      if (unsafeMirrorField(input.board, handles) || unsafeMirrorField(machine, handles) ||
          containsMirrorSecret(machine) || containsMirrorSecret(JSON.stringify(input.board))) {
        throw new StoreError('unsafe_board');
      }
      const original = input.board;
      const text = await erasureText(db, scope.org);
      try {
        if (decompose(original, scope.source).records.size > mirrorRecordLimit) throw new StoreError('mirror_record_limit');
      } catch (error) {
        if (error instanceof BoardConflict) throw new BoardConflict(error.keys.filter(key => text.match(key) === 'clear'));
        throw error;
      }
      const machineMatch = text.match(machine);
      const projection = await this.#registryPolicy(db, scope.org, original, text);
      const { board } = projection;
      if (projection.incomplete || machineMatch === 'incomplete') throw new StoreError('erasure_check_incomplete');
      if (!isBoard(board)) throw new StoreError('invalid_erasure');
      if (machineMatch === 'match') machine = 'Name withheld';
      const withheld = projection.withheld ? withheldQuestions(projection.canonical, board) : new Set<string>();
      const records = decompose(board, scope.source).records.size;
      if (records > mirrorRecordLimit) throw new StoreError('mirror_record_limit');

      const payload = normalize(board);
      const now = this.#now();
      const lastPushed = new Date(now).toISOString();
      const scopeKeys = keys(scope);
      const identical = old && old.board === payload && old.machine === machine &&
        old.routing_version === version && old.source_person === person && old.receipt_version === receipts;
      if (identical && !await replaceMirrorAssets(db, scope, grant, original, input.attachments, now, withheld, receipts === 1)) {
        await db.run('UPDATE mirror_sources SET last_pushed = ? WHERE org = ? AND project = ? AND source = ?',
          lastPushed, ...scopeKeys);
        return { revision: Number(old.revision), lastPushed, records, ...(version === routingVersion ? { routingVersion } : {}),
          ...(receipts === 1 ? { receiptVersion: 1 } : {}), erasureRevision: text.revision };
      }
      const revision = Number(old?.revision ?? 0) + 1;
      await db.run(`
        INSERT INTO mirror_sources (org, project, source, grant_id, revision, machine, last_pushed, board,
          routing_version, source_person, receipt_version)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (org, project, source) DO UPDATE SET revision = excluded.revision,
          machine = excluded.machine, last_pushed = excluded.last_pushed, board = excluded.board,
          routing_version = excluded.routing_version, source_person = excluded.source_person,
          receipt_version = excluded.receipt_version
      `, ...scopeKeys, grant, revision, machine, lastPushed, payload, version, person, receipts);
      if (!identical) await replaceMirrorAssets(db, scope, grant, original, input.attachments, now, withheld, receipts === 1);
      await db.run('INSERT INTO mirror_history VALUES (?, ?, ?, ?, ?, ?, ?)',
        ...scopeKeys, revision, 'pushed', records, lastPushed);
      return { revision, lastPushed, records, ...(version === routingVersion ? { routingVersion } : {}),
        ...(receipts === 1 ? { receiptVersion: 1 } : {}), erasureRevision: text.revision };
    });
  }

  listOrganization(org: string, person: string) {
    return this.#engine.transaction(false, async db => {
      const rows = await db.all(`
        SELECT s.project, s.source, s.revision, s.machine, s.last_pushed, assignment.person AS assignment, m.role
        FROM mirror_sources AS s
        JOIN org_members AS m ON m.org = s.org AND m.person = ?
        JOIN persons AS p ON p.org = m.org AND p.id = m.person
        LEFT JOIN project_members AS assignment ON assignment.org = s.org AND assignment.project = s.project
          AND assignment.person = m.person
        WHERE s.org = ? AND s.board IS NOT NULL AND p.deleted = 0 AND p.redirect IS NULL
          AND (assignment.person IS NOT NULL OR m.role = 'owner')
        ORDER BY s.project, s.machine, s.source
      `, person, org);
      const handles = await organizationHandles(db, org);
      const text = await erasureText(db, org);
      return rows.map(row => ({
        ...metadata(row, this.#now()), machine: safeMachine(publicDisplayName(String(row.machine), handles), text), project: String(row.project),
        canRead: row.assignment !== null, canRemove: row.role === 'owner',
      }));
    });
  }

  erasureStatus(scope: MirrorScope, token: string) {
    return this.#engine.transaction(false, async db => {
      const grant = await authorizeGrant(db, scope, token);
      const source = await sourceRow(db, scope);
      if (!source || source.board === null) throw new StoreError('not_found');
      if (source.grant_id !== grant) throw new StoreError('forbidden');
      const count = await db.get('SELECT count(*) AS revision FROM erased_labels WHERE org = ?', scope.org);
      return { erasureRevision: Number(count?.revision ?? 0) };
    });
  }

  cleanupPlan(scope: MirrorScope, token: string, input: JsonObject, contentRevision: string) {
    return this.#engine.transaction(false, async db => {
      const grant = await authorizeGrant(db, scope, token);
      const source = await sourceRow(db, scope);
      if (!source || source.board === null) throw new StoreError('not_found');
      if (source.grant_id !== grant) throw new StoreError('forbidden');
      const { version, nonce, generation, machine, board, evidence } = input;
      checkRevision(input.revision, Number(source.revision));
      const hex = (value: Json | undefined, length: number) => typeof value === 'string' &&
        value.length === length && /^[a-f0-9]+$/u.test(value);
      if (Object.keys(input).length !== 7 || version !== 1 || !hex(nonce, 32) ||
          !hex(generation, 64) || typeof machine !== 'string' ||
          !machine || machine.length > 100 || !object(evidence) || Object.keys(evidence).length !== 2 ||
          !Array.isArray(evidence.current) || !Array.isArray(evidence.published) ||
          evidence.current.length > 500 || evidence.published.length > 500) throw new StoreError('invalid_cleanup_request');
      for (const [entries, published] of [[evidence.current, false], [evidence.published, true]] as const) {
        for (const ref of entries) {
          if (!object(ref) || typeof ref.deliverable !== 'string' || typeof ref.question !== 'string' ||
              !hex(ref.input_hash, 64) || !hex(ref.manifest_hash, 64) ||
              (published && !hex(ref.hash, 64)) || Object.keys(ref).length !== (published ? 5 : 4)) {
            throw new StoreError('invalid_cleanup_request');
          }
        }
      }
      checkDepth(board);
      if (!isBoard(board) || containsMirrorSecret(JSON.stringify(input))) throw new StoreError('invalid_cleanup_request');
      const text = await erasureText(db, scope.org);
      const machineMatch = text.match(machine);
      const positions = new Map<string, number[]>();
      const order = new WeakMap<JsonObject, string[]>();
      let unsupported = false;
      const collect = (path: number[]) => {
        const field = cleanupField(board, path, order);
        if (field === 'unsupported') unsupported = true;
        if (positions.size <= 4096 && field === 'display') positions.set(JSON.stringify(path), path);
      };
      const projection = projectErased(board, text, 'StoredBoard', true, collect);
      const typed = await this.#mask(db, scope.org, board, text);
      changedLabels(board, typed, collect);
      if (projection.incomplete || machineMatch === 'incomplete') throw new StoreError('erasure_check_incomplete');
      if (unsupported || projection.removedKey || positions.size > 4096 ||
          !validCleanup(board, positions.values())) throw new StoreError('unsupported_cleanup_plan');
      return { version, nonce, generation, ...scope, contentRevision, erasureRevision: text.revision,
        positions: [...positions.values()], machine: machineMatch === 'match' };
    });
  }

  read(scope: MirrorScope, viewer: MirrorViewer) {
    return this.#engine.transaction(false, async db => {
      if ('token' in viewer) await authorizeGrant(db, scope, viewer.token);
      else await this.#checkProject(db, scope, viewer.person);
      const row = await sourceRow(db, scope);
      if (!row || row.board === null) throw new StoreError('not_found');
      const handles = await organizationHandles(db, scope.org);
      const text = await erasureText(db, scope.org);
      const original = JSON.parse(String(row.board)) as JsonObject;
      const erased = await this.#registryPolicy(db, scope.org, original, text);
      if (!isBoard(erased.board)) throw new StoreError('not_found');
      const { board, withheld } = mirrorProjection(erased.board, handles);
      const hidden = erased.withheld || erased.incomplete ? withheldQuestions(erased.canonical, erased.board) : new Set<string>();
      const machine = safeMachine(publicDisplayName(String(row.machine), handles), text);
      const { records, placements } = decompose(board, scope.source);
      const disagreements = new Map<string, Set<string>>();
      function compare(key: string, payload: string, source: string) {
        if (key.startsWith('["global",') && records.has(key) && records.get(key)!.payload !== payload) {
          const sources = disagreements.get(key) ?? new Set<string>();
          sources.add(source);
          disagreements.set(key, sources);
        }
      }
      const imports = await db.all('SELECT key, payload FROM board_records WHERE org = ? AND project = ?', scope.org, scope.project);
      for (const imported of imports) {
        const key = String(imported.key);
        if (records.has(key) && text.match(key) === 'clear') compare(key, String(imported.payload), 'Imported Work Board');
      }
      const peers = await db.all(`
        SELECT source, machine, board FROM mirror_sources WHERE org = ? AND project = ? AND source <> ? AND board IS NOT NULL
      `, ...keys(scope));
      for (const peer of peers) {
        const erasedPeer = await this.#registryPolicy(db, scope.org, JSON.parse(String(peer.board)), text);
        if (!isBoard(erasedPeer.board)) continue;
        const projection = mirrorProjection(erasedPeer.board, handles);
        const contributions = decompose(projection.board, String(peer.source)).records;
        for (const { key, payload } of contributions.values()) {
          if (text.match(key) === 'clear') compare(key, payload, safeMachine(publicDisplayName(String(peer.machine), handles), text));
        }
      }
      const conflicts = [...disagreements.keys()].map(key => (JSON.parse(key) as [string, string])[1]).sort();
      const conflictDetails = placements.flatMap(({ path, key }) => {
        const sources = disagreements.get(key);
        return sources ? [{ ...recordLabel(board, path), sources: [machine, ...[...sources].sort()] }] : [];
      });
      const attachments = 'person' in viewer ? (await db.all(`
        SELECT r.deliverable, r.question, r.hash, a.mime FROM mirror_asset_refs r
        JOIN mirror_assets a ON a.org = r.org AND a.project = r.project AND a.hash = r.hash
        WHERE r.org = ? AND r.project = ? AND r.source = ?
          AND NOT EXISTS (SELECT 1 FROM mirror_asset_erasures e WHERE e.org = r.org AND e.project = r.project AND e.hash = r.hash)
        ORDER BY r.deliverable, r.question, r.hash
      `, ...keys(scope))).filter(asset => {
        const item = object(board.items) ? board.items[String(asset.deliverable)] : undefined;
        return !hidden.has(JSON.stringify([asset.deliverable, asset.question])) && object(item) && Array.isArray(item.questions) &&
          item.questions.some(question => object(question) && question.id === asset.question);
      }).map(asset => ({
        deliverable: String(asset.deliverable), question: String(asset.question), hash: String(asset.hash),
        bundle: asset.mime === 'application/vnd.agent-kit.mockup+json',
      })) : [];
      return { ...metadata(row, this.#now()), machine, board, withheld: withheld || erased.withheld || erased.incomplete,
        conflicts, conflictDetails, attachments };
    });
  }

  remove(scope: MirrorScope, viewer: MirrorViewer, expected: unknown) {
    return this.#engine.transaction(true, async db => {
      const grant = 'token' in viewer ? await authorizeGrant(db, scope, viewer.token) : undefined;
      if ('person' in viewer) await requireMirrorOwner(db, scope.org, viewer.person);
      const row = await sourceRow(db, scope);
      if (!row) throw new StoreError('not_found');
      if (grant && row.grant_id !== grant) throw new StoreError('forbidden');
      if (row.board === null) return;
      const revision = Number(row.revision);
      checkRevision(expected, revision);
      const scopeKeys = keys(scope);
      await db.run(`
        UPDATE mirror_sources SET revision = ?, machine = NULL, last_pushed = NULL, board = NULL, source_person = NULL
        WHERE org = ? AND project = ? AND source = ?
      `, revision + 1, ...scopeKeys);
      await this.#withdraw(db, scope);
      await db.run('DELETE FROM mirror_asset_refs WHERE org = ? AND project = ? AND source = ?', ...scopeKeys);
      await db.run('DELETE FROM mirror_asset_staging WHERE org = ? AND project = ? AND source = ?', ...scopeKeys);
      await collectMirrorAssets(db, scope, this.#now());
      await db.run('INSERT INTO mirror_history VALUES (?, ?, ?, ?, ?, ?, ?)',
        ...scopeKeys, revision + 1, 'removed', 0, new Date(this.#now()).toISOString());
    });
  }

  async scrub(db: Sql, org: string) {
    const hidden = new Set<string>();
    const rows = await db.all('SELECT project, source, board, machine FROM mirror_sources WHERE org = ? AND board IS NOT NULL', org);
    for (const row of rows) {
      const source = [org, String(row.project), String(row.source)] as const;
      const original = JSON.parse(String(row.board)) as JsonObject;
      const text = await erasureText(db, org);
      const machineMatch = text.match(String(row.machine));
      const projection = await this.#registryPolicy(db, org, original, text, true);
      const { board } = projection;
      const machine = machineMatch === 'match' ? 'Name withheld' : row.machine;
      if (!isBoard(board)) {
        // Keep the source inaccessible on reads while an invalid envelope awaits repair.
        continue;
      }
      const withheld = projection.withheld ? withheldQuestions(projection.canonical, board) : new Set<string>();
      for (const key of withheld) {
        const [deliverable, question] = JSON.parse(key) as [string, string];
        hidden.add(JSON.stringify([String(row.project), String(row.source), deliverable, question]));
        await db.run(`DELETE FROM mirror_asset_refs
          WHERE org = ? AND project = ? AND source = ? AND deliverable = ? AND question = ?`,
        ...source, deliverable, question);
      }
      if (normalize(board) === row.board && machine === row.machine) continue;
      await db.run('UPDATE mirror_sources SET board = ?, machine = ? WHERE org = ? AND project = ? AND source = ?',
        normalize(board), machine, ...source);
      await collectMirrorAssets(db, { org, project: String(row.project) }, this.#now());
    }
    return hidden;
  }

  async visibleEvidence(db: Sql, scope: MirrorScope, hash: string) {
    const row = await sourceRow(db, scope);
    if (!row || row.board === null) return false;
    const text = await erasureText(db, scope.org);
    const original = JSON.parse(String(row.board)) as JsonObject;
    const erased = await this.#registryPolicy(db, scope.org, original, text);
    if (!isBoard(erased.board)) return false;
    const withheld = erased.withheld || erased.incomplete ? withheldQuestions(erased.canonical, erased.board) : new Set<string>();
    const handles = await organizationHandles(db, scope.org);
    const { board } = mirrorProjection(erased.board, handles);
    const references = await db.all(`SELECT deliverable, question FROM mirror_asset_refs
      WHERE org = ? AND project = ? AND source = ? AND hash = ?
      AND NOT EXISTS (SELECT 1 FROM mirror_asset_erasures e WHERE e.org = ? AND e.project = ? AND e.hash = ?)`,
    ...keys(scope), hash, scope.org, scope.project, hash);
    return references.some(ref => {
      if (withheld.has(JSON.stringify([ref.deliverable, ref.question]))) return false;
      const item = object(board.items) ? board.items[String(ref.deliverable)] : undefined;
      return object(item) && Array.isArray(item.questions) && item.questions.some(q => object(q) && q.id === ref.question);
    });
  }
}
