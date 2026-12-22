import { createHash } from 'node:crypto';
import { object } from './contract.ts';
import type { JsonObject } from './contract.ts';
import type { Scope } from './database.ts';
import { authorizeGrant } from './mirror-grants.ts';
import { encodedBundleLimit, normalizeMirrorBundle, type BundleMode } from './mirror-bundle.ts';
import { normalizeMirrorRaster } from './mirror-raster.ts';
import type { Engine, Sql } from './sql.ts';
import { StoreError } from './store-error.ts';

type Source = Scope & { source: string };
type Reference = { deliverable: string; question: string; hash: string; inputs: Set<string> };
const digest = /^[a-f0-9]{64}$/;
const sourceId = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const stageAge = 24 * 60 * 60 * 1000;
const projectLimit = 256 * 1024 * 1024;
const snapshotLimit = 40 * 1024 * 1024;
const project = ({ org, project }: Scope) => [org, project] as const;
const source = (scope: Source) => [...project(scope), scope.source] as const;

async function checkStage(db: Sql, scope: Source, token: string) {
  if (!sourceId.test(scope.source)) throw new StoreError('not_found');
  const grant = await authorizeGrant(db, scope, token);
  const prior = await db.get('SELECT grant_id, CASE WHEN board IS NULL THEN 1 ELSE 0 END AS retired FROM mirror_sources WHERE org = ? AND project = ? AND source = ?',
    ...source(scope));
  if (prior && prior.grant_id !== grant) throw new StoreError('forbidden');
  if (prior?.retired === 1) throw new StoreError('mirror_retired');
  return grant;
}

async function rememberStage(db: Sql, scope: Source, grant: string, hash: string, expires: number) {
  if (await db.get('SELECT 1 FROM mirror_asset_refs WHERE org = ? AND project = ? AND source = ? AND hash = ?',
    ...source(scope), hash)) return;
  await db.run(`
    INSERT INTO mirror_asset_staging VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT (org, project, hash, source, grant_id) DO UPDATE SET expires = excluded.expires
  `, ...project(scope), hash, scope.source, grant, expires);
  const usage = await db.get(`
    SELECT SUM(a.size) AS bytes FROM mirror_asset_staging s JOIN mirror_assets a
      ON a.org = s.org AND a.project = s.project AND a.hash = s.hash
    WHERE s.org = ? AND s.project = ? AND s.source = ? AND s.grant_id = ?
  `, ...source(scope), grant);
  if (Number(usage?.bytes ?? 0) > snapshotLimit) throw new StoreError('mockup_size_limit');
}

export async function collectMirrorAssets(db: Sql, scope: Scope, now: number) {
  await db.run('DELETE FROM mirror_asset_staging WHERE org = ? AND project = ? AND expires <= ?', ...project(scope), now);
  await db.run(`
    DELETE FROM mirror_assets WHERE org = ? AND project = ?
      AND NOT EXISTS (SELECT 1 FROM mirror_asset_refs r
        WHERE r.org = mirror_assets.org AND r.project = mirror_assets.project AND r.hash = mirror_assets.hash)
      AND NOT EXISTS (SELECT 1 FROM mirror_asset_staging s
        WHERE s.org = mirror_assets.org AND s.project = mirror_assets.project AND s.hash = mirror_assets.hash)
  `, ...project(scope));
}

export async function eraseMirrorAssets(db: Sql, scope: Scope, hashes: string[], now: number) {
  for (const hash of new Set(hashes)) {
    await db.run('INSERT INTO mirror_asset_erasures VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING',
      ...project(scope), hash, new Date(now).toISOString());
    await db.run('DELETE FROM mirror_asset_refs WHERE org = ? AND project = ? AND hash = ?', ...project(scope), hash);
    await db.run('DELETE FROM mirror_asset_staging WHERE org = ? AND project = ? AND hash = ?', ...project(scope), hash);
    await db.run(`
      UPDATE mirror_answer_events SET text = NULL, note = NULL, feedback = NULL,
        status = CASE WHEN status = 'pending' THEN 'withdrawn' ELSE status END, updated_at = ?
      WHERE org = ? AND project = ? AND feedback LIKE ?
    `, new Date(now).toISOString(), ...project(scope), '%"attachment_hash":"' + hash + '"%');
  }
  await collectMirrorAssets(db, scope, now);
}

export async function replaceMirrorAssets(db: Sql, scope: Source, grant: string, board: JsonObject,
  input: unknown, now: number, withheld: ReadonlySet<string>, receiptProtocol = false) {
  if (input === undefined) input = [];
  if (!Array.isArray(input) || input.length > 500) throw new StoreError('invalid_mockup_manifest');
  const questions = new Map<string, Set<string>>();
  if (object(board.items)) {
    for (const item of Object.values(board.items)) {
      if (!object(item) || typeof item.deliverable !== 'string' || !Array.isArray(item.questions)) continue;
      questions.set(item.deliverable, new Set(item.questions
        .flatMap(row => object(row) && typeof row.id === 'string' ? [row.id] : [])));
    }
  }
  const rows = new Map<string, Reference>();
  const validated = new Set<string>();
  const counts = new Map<string, number>();
  const erased = new Set((await db.all('SELECT hash FROM mirror_asset_erasures WHERE org = ? AND project = ?',
    ...project(scope))).map(row => String(row.hash)));
  for (const candidate of input) {
    if (!candidate || typeof candidate !== 'object') throw new StoreError('invalid_mockup_manifest');
    const { deliverable, question, hash, input_hash, manifest_hash } = candidate as Record<string, unknown>;
    if (typeof deliverable !== 'string' || typeof question !== 'string' || typeof hash !== 'string' ||
        !digest.test(hash) || !questions.get(deliverable)?.has(question)) throw new StoreError('invalid_mockup_manifest');
    if (receiptProtocol) {
      if (typeof input_hash !== 'string' || !digest.test(input_hash) ||
          typeof manifest_hash !== 'string' || !digest.test(manifest_hash)) throw new StoreError('invalid_mockup_manifest');
      if (!erased.has(hash) && !await db.get('SELECT 1 FROM mirror_asset_inputs WHERE org = ? AND project = ? AND input_hash = ? AND hash = ?',
        ...project(scope), input_hash, hash)) throw new StoreError('invalid_mockup_manifest');
    }
    const questionKey = JSON.stringify([deliverable, question]);
    if (erased.has(hash)) continue;
    if (!validated.has(hash)) {
      const allowed = await db.get(`
        SELECT 1 FROM mirror_assets a WHERE a.org = ? AND a.project = ? AND a.hash = ?
          AND (EXISTS (SELECT 1 FROM mirror_asset_staging s
              WHERE s.org = a.org AND s.project = a.project AND s.hash = a.hash AND s.source = ?
              AND s.grant_id = ? AND s.expires > ?)
            OR EXISTS (SELECT 1 FROM mirror_asset_refs r
              WHERE r.org = a.org AND r.project = a.project AND r.hash = a.hash AND r.source = ?))
      `, ...project(scope), hash, scope.source, grant, now, scope.source);
      if (!allowed) throw new StoreError('unknown_mockup_asset');
      validated.add(hash);
    }
    if (withheld.has(questionKey)) continue;
    const rowKey = JSON.stringify([deliverable, question, hash]);
    const previous = rows.get(rowKey);
    const input = receiptProtocol ? String(input_hash) + ':' + String(manifest_hash) : null;
    if (previous) {
      if (input) previous.inputs.add(input);
      continue;
    }
    const count = (counts.get(questionKey) ?? 0) + 1;
    if (count > 8) throw new StoreError('mockup_count_limit');
    counts.set(questionKey, count);
    rows.set(rowKey, { deliverable, question, hash, inputs: new Set(input ? [input] : []) });
  }
  const existing = await db.all('SELECT deliverable, question, hash, input_hashes FROM mirror_asset_refs WHERE org = ? AND project = ? AND source = ?',
    ...source(scope));
  const serializedInputs = (row: Reference) => row.inputs.size ? JSON.stringify([...row.inputs].sort()) : null;
  if (existing.length === rows.size && existing.every(row => {
    const next = rows.get(JSON.stringify([row.deliverable, row.question, row.hash]));
    return next && row.input_hashes === serializedInputs(next);
  })) {
    return false;
  }
  const distinct = new Set([...rows.values()].map(({ hash }) => hash));
  let total = 0;
  for (const hash of distinct) {
    const row = await db.get('SELECT size FROM mirror_assets WHERE org = ? AND project = ? AND hash = ?',
      ...project(scope), hash);
    if (!row) throw new StoreError('unknown_mockup_asset');
    total += Number(row.size);
  }
  if (total > snapshotLimit) throw new StoreError('mockup_size_limit');
  await db.run('DELETE FROM mirror_asset_refs WHERE org = ? AND project = ? AND source = ?', ...source(scope));
  for (const row of rows.values()) {
    await db.run('INSERT INTO mirror_asset_refs (org, project, source, deliverable, question, hash, input_hashes) VALUES (?, ?, ?, ?, ?, ?, ?)',
      ...source(scope), row.deliverable, row.question, row.hash, serializedInputs(row));
  }
  for (const hash of distinct) {
    await db.run('DELETE FROM mirror_asset_staging WHERE org = ? AND project = ? AND hash = ? AND source = ? AND grant_id = ?',
      ...project(scope), hash, scope.source, grant);
  }
  await collectMirrorAssets(db, scope, now);
  return true;
}

export class MirrorAssets {
  readonly #engine: Engine;
  readonly #readProject: (db: Sql, scope: Scope, person: string) => Promise<unknown>;
  readonly #visible: (db: Sql, scope: Source, hash: string) => Promise<boolean>;
  #running = 0;

  constructor(engine: Engine, readProject: (db: Sql, scope: Scope, person: string) => Promise<unknown>,
    visible: (db: Sql, scope: Source, hash: string) => Promise<boolean>) {
    this.#engine = engine;
    this.#readProject = readProject;
    this.#visible = visible;
  }

  authorize(scope: Source, token: string) {
    return this.#engine.transaction(false, db => checkStage(db, scope, token));
  }

  lookup(scope: Source, token: string, input: unknown) {
    return this.#engine.transaction(true, async db => {
      const grant = await checkStage(db, scope, token);
      if (!Array.isArray(input) || input.length > 500 || input.some(hash => typeof hash !== 'string' || !digest.test(hash))) {
        throw new StoreError('invalid_mockup_manifest');
      }
      const now = Date.now();
      await collectMirrorAssets(db, scope, now);
      const found: Record<string, string> = {};
      for (const inputHash of new Set<string>(input)) {
        const row = await db.get('SELECT hash FROM mirror_asset_inputs WHERE org = ? AND project = ? AND input_hash = ?',
          ...project(scope), inputHash);
        if (!row) continue;
        const hash = String(row.hash);
        await rememberStage(db, scope, grant, hash, now + stageAge);
        found[inputHash] = hash;
      }
      return found;
    });
  }

  async stage(scope: Source, token: string, inputHash: string, input: Buffer, contentType: string, bundleMode?: BundleMode) {
    await this.#engine.transaction(false, db => checkStage(db, scope, token));
    if (bundleMode && input.length > encodedBundleLimit) throw new StoreError('mockup_size_limit');
    if (!digest.test(inputHash) || createHash('sha256').update(input).digest('hex') !== inputHash) {
      throw new StoreError('invalid_mockup_digest');
    }
    if (this.#running >= 2) throw new StoreError('mockup_busy');
    this.#running++;
    try {
      const asset = bundleMode ? await normalizeMirrorBundle(input, bundleMode) : await normalizeMirrorRaster(input, contentType);
      return await this.#engine.transaction(true, async db => {
        const grant = await checkStage(db, scope, token);
        if (await db.get('SELECT 1 FROM mirror_asset_erasures WHERE org = ? AND project = ? AND hash = ?',
          ...project(scope), asset.hash)) return { hash: asset.hash };
        const now = Date.now();
        await collectMirrorAssets(db, scope, now);
        const exists = await db.get('SELECT hash FROM mirror_assets WHERE org = ? AND project = ? AND hash = ?',
          ...project(scope), asset.hash);
        if (!exists) {
          const used = await db.get('SELECT SUM(size) AS bytes FROM mirror_assets WHERE org = ? AND project = ?', ...project(scope));
          if (Number(used?.bytes ?? 0) + asset.data.length > projectLimit) throw new StoreError('mockup_size_limit');
          await db.run('INSERT INTO mirror_assets VALUES (?, ?, ?, ?, ?, ?)',
            ...project(scope), asset.hash, asset.contentType, asset.data, asset.data.length);
        }
        await db.run('INSERT INTO mirror_asset_inputs VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING',
          ...project(scope), inputHash, asset.hash);
        await rememberStage(db, scope, grant, asset.hash, now + stageAge);
        return { hash: asset.hash };
      });
    } finally {
      this.#running--;
    }
  }

  read(scope: Source, person: string, hash: string) {
    return this.#engine.transaction(false, async db => {
      await this.#readProject(db, scope, person);
      if (!digest.test(hash) || !await this.#visible(db, scope, hash)) throw new StoreError('not_found');
      const row = await db.get(`
        SELECT a.bytes, a.mime FROM mirror_assets a WHERE a.org = ? AND a.project = ? AND a.hash = ?
          AND EXISTS (SELECT 1 FROM mirror_asset_refs r
            WHERE r.org = a.org AND r.project = a.project AND r.hash = a.hash AND r.source = ?)
      `, ...project(scope), hash, scope.source);
      if (!(row?.bytes instanceof Uint8Array)) throw new StoreError('not_found');
      return { bytes: Buffer.from(row.bytes), mime: String(row.mime) };
    });
  }

  published(scope: Source, person: string, hash: string) {
    return this.#engine.transaction(false, async db => {
      await this.#readProject(db, scope, person);
      if (!digest.test(hash) || !await this.#visible(db, scope, hash)) throw new StoreError('not_found');
    });
  }
}
