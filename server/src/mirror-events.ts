import { createHash } from 'node:crypto';
import { isFeedbackPin, object } from './contract.ts';
import type { Json, JsonObject } from './contract.ts';
import type { Scope } from './database.ts';
import { readMirrorBundle } from './mirror-bundle.ts';
import { authorizeGrant, containsMirrorSecret, requireMirrorOwner } from './mirror-grants.ts';
import type { Engine, Row, Sql } from './sql.ts';
import { StoreError } from './store-error.ts';

export type AnswerScope = Scope & { source: string };
export type AnswerSubscription = AnswerScope & { token: string; after: number };
const eventLimit = 50;
const pending = "status = 'pending'";
const validStatus = new Set(['delivered', 'answered_locally', 'withdrawn', 'blocked', 'uncertain']);

function scopeArgs({ org, project, source }: AnswerScope) {
  return [org, project, source] as const;
}

async function sourceRow(db: Sql, scope: AnswerScope) {
  const row = await db.get('SELECT grant_id, board FROM mirror_sources WHERE org = ? AND project = ? AND source = ?',
    ...scopeArgs(scope));
  if (!row || row.board === null) throw new StoreError('not_found');
  return row;
}

async function authorize(db: Sql, scope: AnswerScope, token: string) {
  const grant = await authorizeGrant(db, scope, token, true);
  if ((await sourceRow(db, scope)).grant_id !== grant) throw new StoreError('forbidden');
}

function storedQuestion(board: JsonObject, deliverable: string, id: string) {
  const item = object(board.items) && Object.hasOwn(board.items, deliverable) ? board.items[deliverable] : undefined;
  if (!object(item) || !Array.isArray(item.questions)) return;
  const question = item.questions.find(q => object(q) && q.id === id);
  if (object(question) && !question.resolution) return question;
}

async function feedbackPayload(db: Sql, scope: AnswerScope, deliverable: string, question: string,
  feedback: { comment?: unknown; pins?: unknown }) {
  const comment = typeof feedback.comment === 'string' ? feedback.comment.trim() : '';
  const pins = feedback.pins ?? [];
  if (!comment || [...comment].length > 4000 || comment.includes('\0') || containsMirrorSecret.test(comment) ||
      !Array.isArray(pins) || pins.length > 10 || !pins.every(isFeedbackPin)) throw new StoreError('invalid_mockup_feedback');
  const rows = await db.all(`
    SELECT r.hash, a.mime FROM mirror_asset_refs r
    JOIN mirror_assets a ON a.org = r.org AND a.project = r.project AND a.hash = r.hash
    WHERE r.org = ? AND r.project = ? AND r.source = ? AND r.deliverable = ? AND r.question = ?
  `, ...scopeArgs(scope), deliverable, question);
  if (!rows.length) throw new StoreError('invalid_mockup_feedback');
  const assets = new Map(rows.map(row => [row.hash, row.mime]));
  const screens = new Map<string, Set<string>>();
  for (const pin of pins) {
    const mime = assets.get(pin.attachment_hash);
    if (pin.kind === 'raster') {
      if (mime !== 'image/webp') throw new StoreError('invalid_mockup_feedback');
      continue;
    }
    if (mime !== 'application/vnd.agent-kit.mockup+json') throw new StoreError('invalid_mockup_feedback');
    let names = screens.get(pin.attachment_hash);
    if (!names) {
      const bundle = await db.get('SELECT bytes FROM mirror_assets WHERE org = ? AND project = ? AND hash = ?',
        scope.org, scope.project, pin.attachment_hash);
      if (!(bundle?.bytes instanceof Uint8Array)) throw new StoreError('invalid_mockup_feedback');
      names = new Set(Object.keys(readMirrorBundle(Buffer.from(bundle.bytes)).screens));
      screens.set(pin.attachment_hash, names);
    }
    if (!names.has(pin.screen)) throw new StoreError('invalid_mockup_feedback');
  }
  return { comment, pins };
}

function choiceNotes(question: JsonObject): Json[] {
  return Array.isArray(question.choice_details) ? question.choice_details.map(detail =>
    object(detail) && detail.requires_note === true) : [];
}

function questionVersion(question: JsonObject) {
  return createHash('sha256').update(JSON.stringify([
    question.id, question.global_id ?? null, question.asked_by, question.asked_at,
    question.text, question.choices, question.free_text_allowed ?? null, choiceNotes(question),
  ])).digest('hex');
}

function cleanAnswer(text: unknown, note: unknown, other: unknown, question: JsonObject) {
  const choice = typeof text === 'string' ? text.trim() : '';
  const reason = typeof note === 'string' ? note.trim() : '';
  if (!choice || choice.length > 4000 || reason.length > 4000 || choice.includes('\0') || reason.includes('\0') ||
      containsMirrorSecret.test(choice) || containsMirrorSecret.test(reason)) {
    throw new StoreError('invalid_answer');
  }
  const choices = Array.isArray(question.choices) ? question.choices : [];
  const index = choices.indexOf(choice);
  const writeIn = other === true || index < 0;
  if ((writeIn && question.free_text_allowed !== true) || (writeIn && reason) ||
      (!writeIn && !reason && (choiceNotes(question)[index] || (choice.toLowerCase() === 'revise' && question.preview)))) {
    throw new StoreError('invalid_answer');
  }
  return { choice, reason, writeIn };
}

function event(row: Row) {
  return {
    sequence: Number(row.sequence), deliverable: String(row.deliverable), question: String(row.question),
    questionVersion: String(row.question_version), actor: String(row.actor), text: row.text, note: row.note,
    other: row.other === 1, createdAt: String(row.created_at), status: String(row.status),
    ...(typeof row.feedback === 'string' ? { feedback: JSON.parse(row.feedback) } : {}),
    retryOf: row.retry_of === null ? undefined : Number(row.retry_of),
  };
}

export class MirrorEvents {
  private readonly subscribers = new Set<() => void>();

  readonly #engine: Engine;

  constructor(engine: Engine) {
    this.#engine = engine;
  }

  subscribe(wake: () => void) {
    this.subscribers.add(wake);
    return () => this.subscribers.delete(wake);
  }

  wake() {
    for (const listener of this.subscribers) listener();
  }

  async submit(scope: AnswerScope, actor: string, deliverable: string, id: string,
    text: unknown, note: unknown, other: unknown, feedback?: { comment?: unknown; pins?: unknown }) {
    const sequence = await this.#engine.transaction(true, async db => {
      await requireMirrorOwner(db, scope.org, actor);
      const source = await sourceRow(db, scope);
      if (!await db.get(`
        SELECT 1 FROM mirror_grants AS g JOIN mirror_grant_projects AS p ON p.org = g.org AND p.grant_id = g.id
        WHERE g.org = ? AND p.project = ? AND g.id = ? AND g.revoked = 0 AND p.receive_answers = 1
      `, scope.org, scope.project, source.grant_id)) throw new StoreError('answer_delivery_disabled');
      const question = storedQuestion(JSON.parse(String(source.board)), deliverable, id);
      const withChoice = typeof text === 'string' && !!text.trim();
      if (!question || (withChoice && question.answer)) throw new StoreError('question_closed');
      if (!withChoice && !feedback) throw new StoreError('invalid_answer');
      const version = questionVersion(question);
      if (withChoice && await db.get(`
        SELECT sequence FROM mirror_answer_events
        WHERE org = ? AND project = ? AND source = ? AND deliverable = ? AND question = ?
          AND entry_kind = 'answer' AND (status = 'pending' OR (question_version = ? AND status IN ('delivered', 'uncertain')))
      `, ...scopeArgs(scope), deliverable, id, version)) throw new StoreError('answer_pending');
      const answer = withChoice ? cleanAnswer(text, note, other, question) : null;
      const comment = feedback ? await feedbackPayload(db, scope, deliverable, id, feedback) : null;
      const row = await db.get('SELECT max(sequence) AS latest FROM mirror_answer_events WHERE org = ? AND project = ?',
        scope.org, scope.project);
      const sequence = Number(row?.latest ?? 0) + 1;
      const at = new Date().toISOString();
      await db.run(`
        INSERT INTO mirror_answer_events (org, project, sequence, source, deliverable, question, question_version,
          actor, text, note, other, created_at, status, updated_at, feedback, entry_kind)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
      `, scope.org, scope.project, sequence, scope.source, deliverable, id, version, actor,
        answer?.choice ?? null, answer?.reason || null, Number(answer?.writeIn ?? false), at, at,
        comment ? JSON.stringify(comment) : null, withChoice ? 'answer' : 'feedback');
      return sequence;
    });
    this.wake();
    return { sequence };
  }

  async resend(scope: AnswerScope, actor: string, previous: number) {
    await this.#engine.transaction(true, async db => {
      await requireMirrorOwner(db, scope.org, actor);
      const source = await sourceRow(db, scope);
      if (!await db.get(`
        SELECT 1 FROM mirror_grants AS g JOIN mirror_grant_projects AS p ON p.org = g.org AND p.grant_id = g.id
        WHERE g.org = ? AND p.project = ? AND g.id = ? AND g.revoked = 0 AND p.receive_answers = 1
      `, scope.org, scope.project, source.grant_id)) throw new StoreError('answer_delivery_disabled');
      const old = await db.get(`
        SELECT * FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ? AND sequence = ?
          AND status = 'uncertain' AND actor = ? AND (text IS NOT NULL OR feedback IS NOT NULL)
      `, ...scopeArgs(scope), previous, actor);
      if (!old) throw new StoreError('answer_not_retryable');
      if (await db.get(`
        SELECT 1 FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ?
          AND deliverable = ? AND question = ? AND (retry_of = ? OR (entry_kind = 'answer' AND ? = 'answer'))
          AND sequence > ?
      `, ...scopeArgs(scope), old.deliverable, old.question, previous, old.entry_kind, previous)) return;
      const row = await db.get('SELECT max(sequence) AS latest FROM mirror_answer_events WHERE org = ? AND project = ?',
        scope.org, scope.project);
      const at = new Date().toISOString();
      await db.run(`
        INSERT INTO mirror_answer_events (org, project, sequence, source, deliverable, question, question_version,
          actor, text, note, other, created_at, status, updated_at, retry_of, feedback, entry_kind)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
      `, scope.org, scope.project, Number(row?.latest ?? 0) + 1, scope.source, old.deliverable, old.question,
        old.question_version, actor, old.text, old.note, old.other, at, at, previous, old.feedback, old.entry_kind);
    });
    this.wake();
  }

  read(scope: AnswerScope, token: string, after: number) {
    return this.#engine.transaction(false, async db => {
      await authorize(db, scope, token);
      const rows = await db.all(`
        SELECT * FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ? AND sequence > ?
        ORDER BY sequence LIMIT ?
      `, ...scopeArgs(scope), after, eventLimit);
      return rows.map(row => {
        const answer = event(row);
        return answer.status === 'pending' ? answer : { sequence: answer.sequence, status: answer.status };
      });
    });
  }

  status(scope: AnswerScope, actor: string) {
    return this.#engine.transaction(false, async db => {
      await requireMirrorOwner(db, scope.org, actor);
      const row = await sourceRow(db, scope);
      const enabled = await db.get(`
        SELECT 1 FROM mirror_grants AS g JOIN mirror_grant_projects AS p ON p.org = g.org AND p.grant_id = g.id
        WHERE p.org = ? AND p.project = ? AND g.id = ? AND g.revoked = 0 AND p.receive_answers = 1
      `, scope.org, scope.project, row.grant_id);
      const statuses = await db.all(`
        SELECT sequence, deliverable, question, status, actor, entry_kind = 'answer' AS has_answer,
          (entry_kind = 'feedback' OR feedback IS NOT NULL) AS has_feedback
        FROM mirror_answer_events
        WHERE org = ? AND project = ? AND source = ? ORDER BY sequence DESC LIMIT 100
      `, ...scopeArgs(scope));
      return { enabled: !!enabled, statuses };
    });
  }

  async acknowledge(scope: AnswerScope, token: string, sequence: number, status: string) {
    if (!validStatus.has(status)) throw new StoreError('invalid_answer_status');
    await this.#engine.transaction(true, async db => {
      await authorize(db, scope, token);
      const row = await db.get(`
        SELECT status FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ? AND sequence = ?
      `, ...scopeArgs(scope), sequence);
      if (!row) throw new StoreError('not_found');
      if (row.status !== 'pending') {
        if (row.status === status || row.status === 'withdrawn') return;
        throw new StoreError('answer_status_conflict');
      }
      await db.run(`
        UPDATE mirror_answer_events SET status = ?, updated_at = ?
        WHERE org = ? AND project = ? AND source = ? AND sequence = ?
      `, status, new Date().toISOString(), ...scopeArgs(scope), sequence);
    });
  }

  watch(subscriptions: AnswerSubscription[]) {
    return this.#engine.transaction(false, async db => {
      const wake: Array<{ index: number; sequence: number }> = [];
      for (const [index, subscription] of subscriptions.entries()) {
        const { token, after } = subscription;
        await authorize(db, subscription, token);
        const row = await db.get(`
          SELECT max(sequence) AS latest FROM mirror_answer_events
          WHERE org = ? AND project = ? AND source = ? AND sequence > ?
        `, ...scopeArgs(subscription), after);
        if (row?.latest !== null && row?.latest !== undefined) wake.push({ index, sequence: Number(row.latest) });
      }
      return wake;
    });
  }

  async withdraw(db: Sql, scope: AnswerScope) {
    await db.run(`
      UPDATE mirror_answer_events SET status = 'withdrawn', text = NULL, note = NULL, feedback = NULL, updated_at = ?
      WHERE org = ? AND project = ? AND source = ? AND ${pending}
    `, new Date().toISOString(), ...scopeArgs(scope));
  }

  async erase(db: Sql, org: string, actor: string) {
    await db.run(`
      UPDATE mirror_answer_events SET text = NULL, note = NULL, feedback = NULL, updated_at = ?,
        status = CASE WHEN ${pending} THEN 'withdrawn' ELSE status END
      WHERE org = ? AND actor IN (SELECT id FROM persons WHERE org = ? AND (id = ? OR redirect = ?))
    `, new Date().toISOString(), org, org, actor, actor);
  }
}
