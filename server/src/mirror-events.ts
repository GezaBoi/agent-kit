import { createHash, randomUUID } from 'node:crypto';
import { declaredRecord, isFeedbackPin, normalize, object, projectErased, unsafeMirrorField } from './contract.ts';
import type { Json, JsonObject } from './contract.ts';
import type { FeedbackPin } from './board.generated.ts';
import type { Scope } from './database.ts';
import { readMirrorBundle } from './mirror-bundle.ts';
import { authorizeGrant, containsMirrorSecret, requireMirrorOwner } from './mirror-grants.ts';
import type { Engine, Row, Sql } from './sql.ts';
import { activeProjectPerson, namedDecision, questionPerson, routingVersion } from './mirror-routing.ts';
import { organizationHandles, publicDisplayName, questionWithheld } from './mirror-contact.ts';
import { unsafeText } from './board-contact.ts';
import { erasureText } from './erasure-text.ts';
import type { ErasureText } from './erasure-text.ts';
import { StoreError } from './store-error.ts';

export type AnswerScope = Scope & { source: string };
export type AnswerSubscription = AnswerScope & { token: string; after: number };
const pending = "status = 'pending'";
const digest = /^[a-f0-9]{64}$/u;
const referencePattern = /^[a-f0-9]{32}$/u;
const notSentReasons = new Set(['local_answer', 'local_closed', 'policy', 'recipient']);
export const receiptVersion = 1;

function safeText(values: readonly unknown[], handles: ReadonlySet<string>, erased: ErasureText) {
  return values.every(value => typeof value !== 'string' || (!unsafeText(value, handles) && erased.match(value) === 'clear'));
}

function erasedField(value: Json, erased: ErasureText, definition: string) {
  const projection = projectErased(value, erased, definition);
  return projection.matches > 0 || projection.incomplete;
}

function safePins(pins: unknown, handles: ReadonlySet<string>, erased: ErasureText): pins is FeedbackPin[] {
  return Array.isArray(pins) && pins.every(pin => isFeedbackPin(pin) && !unsafeMirrorField(pin, handles, 'FeedbackPin') &&
    !erasedField(pin as unknown as Json, erased, 'FeedbackPin'));
}

function visibleName(value: string, handles: ReadonlySet<string>, erased: ErasureText) {
  return erased.match(value) === 'clear' ? publicDisplayName(value, handles) : 'Name withheld';
}
function scopeArgs({ org, project, source }: AnswerScope) {
  return [org, project, source] as const;
}

async function sourceRow(db: Sql, scope: AnswerScope, retired = false) {
  const row = await db.get('SELECT grant_id, board, machine, routing_version, source_person, receipt_version, answer_ack FROM mirror_sources WHERE org = ? AND project = ? AND source = ?',
    ...scopeArgs(scope));
  if (!row || (!retired && row.board === null)) throw new StoreError('not_found');
  return row;
}

async function authorize(db: Sql, scope: AnswerScope, token: string) {
  const grant = await authorizeGrant(db, scope, token, true);
  if ((await sourceRow(db, scope, true)).grant_id !== grant) throw new StoreError('forbidden');
}

function storedQuestion(board: JsonObject, deliverable: string, id: string, includeResolved = false) {
  const item = object(board.items) && Object.hasOwn(board.items, deliverable) ? board.items[deliverable] : undefined;
  if (!object(item) || !Array.isArray(item.questions)) return;
  const question = item.questions.find(q => object(q) && q.id === id);
  if (object(question) && (includeResolved || !question.resolution)) return question;
}

function decisionBlock(question: JsonObject) {
  if (question.approval_subject) return 'local_approval_required';
  if (question.answer) return 'answered_locally';
  if (question.resolution) return 'question_closed';
  if (question.outside_wait) return 'answer_waiting_outside';
  const check = question.agent_check;
  if (object(check) && check.state === 'checking' &&
      typeof check.deadline === 'string' && Date.parse(check.deadline) > Date.now()) {
    return 'answer_checking';
  }
}

async function feedbackPayload(db: Sql, scope: AnswerScope, deliverable: string, question: string,
  feedback: { comment?: unknown; pins?: unknown }) {
  const comment = typeof feedback.comment === 'string' ? feedback.comment.trim() : '';
  const pins = feedback.pins ?? [];
  if (!comment || [...comment].length > 4000 || comment.includes('\0') || containsMirrorSecret.test(comment) ||
      !Array.isArray(pins) || pins.length > 10 || !pins.every(isFeedbackPin)) throw new StoreError('invalid_mockup_feedback');
  if (!pins.length) return { comment, pins };
  const rows = await db.all(`
    SELECT r.hash, a.mime, r.input_hashes FROM mirror_asset_refs r
    JOIN mirror_assets a ON a.org = r.org AND a.project = r.project AND a.hash = r.hash
    WHERE r.org = ? AND r.project = ? AND r.source = ? AND r.deliverable = ? AND r.question = ?
      AND NOT EXISTS (SELECT 1 FROM mirror_asset_erasures e WHERE e.org = r.org AND e.project = r.project AND e.hash = r.hash)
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

async function routedQuestion(db: Sql, scope: AnswerScope, deliverable: string, id: string, includeResolved = false) {
  const source = await sourceRow(db, scope);
  if (source.routing_version !== routingVersion || !await db.get(`
    SELECT 1 FROM mirror_grants g JOIN mirror_grant_projects p ON p.org = g.org AND p.grant_id = g.id
    WHERE g.org = ? AND p.project = ? AND g.id = ? AND g.revoked = 0 AND p.receive_answers = 1
  `, scope.org, scope.project, source.grant_id)) throw new StoreError('answer_delivery_disabled');
  const board = JSON.parse(String(source.board)) as JsonObject;
  const question = storedQuestion(board, deliverable, id, includeResolved);
  if (!question) throw new StoreError('question_closed');
  const item = object(board.items) ? board.items[deliverable] : undefined;
  const handles = await organizationHandles(db, scope.org);
  const erased = await erasureText(db, scope.org);
  const itemFields = object(item) ? { ...item, questions: [] } : item;
  const withheld = questionWithheld(question, handles) || unsafeMirrorField(itemFields, handles, 'StoredItem') ||
    !safeText([deliverable, id], handles, erased) || erasedField(question, erased, 'StoredQuestion') ||
    (object(item) && erasedField({ ...item, activity: [], questions: [] }, erased, 'StoredItem'));
  const wait = object(item) ? item.owner_wait : undefined;
  const linkedReview = object(wait) && wait.question_id === id && !!wait.design_url && !!wait.design_workspace;
  const assets = await db.all(`
    SELECT r.hash, a.mime, r.input_hashes FROM mirror_asset_refs r
    JOIN mirror_assets a ON a.org = r.org AND a.project = r.project AND a.hash = r.hash
    WHERE r.org = ? AND r.project = ? AND r.source = ? AND r.deliverable = ? AND r.question = ?
      AND NOT EXISTS (SELECT 1 FROM mirror_asset_erasures e WHERE e.org = r.org AND e.project = r.project AND e.hash = r.hash)
    ORDER BY r.hash
  `, ...scopeArgs(scope), deliverable, id);
  return { source, question, assets, linkedReview, handles, erased, withheld,
    version: questionDisplayVersion(question, assets.flatMap(asset =>
      asset.input_hashes ? (JSON.parse(String(asset.input_hashes)) as string[])
        .map(input => String(asset.hash) + ':' + input) : [String(asset.hash)]).sort(), linkedReview) };
}

function currentConsent(db: Sql, scope: AnswerScope, deliverable: string, id: string, version: string) {
  return db.get(`
    SELECT * FROM mirror_decision_consents
    WHERE org = ? AND project = ? AND source = ? AND deliverable = ? AND question = ? AND question_version = ?
  `, ...scopeArgs(scope), deliverable, id, version);
}

async function approvedDecision(db: Sql, scope: AnswerScope, source: Row, question: JsonObject,
  deliverable: string, id: string, version: string) {
  const route = await namedDecision(db, scope, question, source.source_person);
  if (!route.needsConsent) return { ...route, revision: 0 };
  const consent = await currentConsent(db, scope, deliverable, id, version);
  if (!consent || consent.withdrawn_at || consent.source_person !== route.holder ||
      consent.decision_person !== route.person || consent.authority !== route.authority) {
    throw new StoreError('forbidden');
  }
  return { ...route, revision: Number(consent.revision) };
}

async function nextSequence(db: Sql, scope: Scope) {
  const row = await db.get('SELECT max(sequence) AS latest FROM mirror_answer_events WHERE org = ? AND project = ?',
    scope.org, scope.project);
  return Number(row?.latest ?? 0) + 1;
}

function choiceNotes(question: JsonObject): Json[] {
  return Array.isArray(question.choice_details) ? question.choice_details.map(detail =>
    object(detail) && detail.requires_note === true) : [];
}

function questionRevisionParts(question: JsonObject) {
  return [
    question.id, question.global_id ?? null, question.asked_by, question.asked_at,
    question.text, question.choices, question.free_text_allowed ?? null, choiceNotes(question),
  ];
}

export function questionRevision(question: JsonObject) {
  return createHash('sha256').update(JSON.stringify(questionRevisionParts(question))).digest('hex');
}

export function questionVersion(question: JsonObject) {
  return createHash('sha256').update(JSON.stringify([
    ...questionRevisionParts(question),
    question.intent ?? 'decision', questionPerson(question.requester_identity) ?? null,
    questionPerson(question.decision_recipient_identity) ?? null, question.decision_authority ?? null,
  ])).digest('hex');
}

function currentQuestionContext(question: JsonObject) {
  const context = question.context;
  return object(context) && context.questionRevision === questionRevision(question) ? context : undefined;
}

export function questionDisplayVersion(question: JsonObject, hashes: string[] = [], linkedReview = false) {
  return createHash('sha256').update(normalize([
    questionVersion(question), question.headline ?? null, question.choice_details ?? null,
    question.preview ?? null, hashes, linkedReview, currentQuestionContext(question) ?? null,
  ])).digest('hex');
}

export function choiceRequiresNote(question: JsonObject, index: number, linkedReview: boolean) {
  const choice = Array.isArray(question.choices) ? question.choices[index] : undefined;
  return !!choiceNotes(question)[index] ||
    (typeof choice === 'string' && choice.toLowerCase() === 'revise' && (!!question.preview || linkedReview));
}

function cleanAnswer(text: unknown, note: unknown, other: unknown, question: JsonObject, linkedReview: boolean) {
  const choice = typeof text === 'string' ? text.trim() : '';
  const reason = typeof note === 'string' ? note.trim() : '';
  if (!choice || choice.length > 4000 || reason.length > 4000 || choice.includes('\0') || reason.includes('\0') ||
      containsMirrorSecret.test(choice) || containsMirrorSecret.test(reason)) {
    throw new StoreError('invalid_answer');
  }
  const choices = Array.isArray(question.choices) ? question.choices : [];
  const index = choices.indexOf(choice);
  const writeIn = other === true || index < 0;
  if ((writeIn && question.free_text_allowed !== true) || (writeIn && reason)) {
    throw new StoreError('invalid_answer');
  }
  if (!writeIn && !reason && choiceRequiresNote(question, index, linkedReview)) {
    throw new StoreError('answer_note_required');
  }
  return { choice, reason, writeIn };
}

function coordinates(scope: AnswerScope, row: Row) {
  return { org: scope.org, project: scope.project, source: scope.source,
    sequence: Number(row.sequence), reference: String(row.reference) };
}

function event(scope: AnswerScope, row: Row) {
  return {
    ...coordinates(scope, row), deliverable: String(row.deliverable), question: String(row.question),
    questionVersion: String(row.question_version), displayVersion: String(row.displayed_version),
    actor: String(row.actor), text: String(row.text), note: row.note === null ? null : String(row.note),
    other: row.other === 1, routingVersion, intent: 'decision',
    authorityPerson: String(row.authority_person), authorityKind: String(row.authority_kind),
    sourcePerson: String(row.source_person), consentRevision: Number(row.consent_revision),
    retryOf: row.retry_of == null ? null : Number(row.retry_of),
  };
}

function eventBinding(scope: AnswerScope, row: Row) {
  return createHash('sha256').update(normalize(event(scope, row))).digest('hex');
}

async function bindEvent(db: Sql, scope: AnswerScope, sequence: number) {
  const row = await db.get(`
    SELECT * FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ? AND sequence = ?
  `, ...scopeArgs(scope), sequence);
  if (!row) throw new StoreError('not_found');
  await db.run(`
    UPDATE mirror_answer_events SET event_binding = ? WHERE org = ? AND project = ? AND source = ? AND sequence = ?
  `, eventBinding(scope, row), ...scopeArgs(scope), sequence);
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

  async decisionAuthority(scope: AnswerScope, token: string) {
    return this.#engine.transaction(false, async db => {
      await authorize(db, scope, token);
      const source = await sourceRow(db, scope);
      if (source.routing_version !== routingVersion) throw new StoreError('answer_delivery_disabled');
      const project = await db.get('SELECT owner FROM projects WHERE org = ? AND id = ?', scope.org, scope.project);
      const owner = typeof project?.owner === 'string' ? project.owner : null;
      const holder = typeof source.source_person === 'string' ? source.source_person : null;
      return {
        projectOwner: owner && await activeProjectPerson(db, scope, owner) ? owner : null,
        sourceHolder: holder && await activeProjectPerson(db, scope, holder) ? holder : null,
      };
    });
  }

  questionCard(scope: AnswerScope, actor: string, deliverable: string, id: string, draft?: Record<string, string | undefined>) {
    return this.#engine.transaction(false, async db => {
      const viewer = await activeProjectPerson(db, scope, actor);
      if (!viewer) throw new StoreError('forbidden');
      const { source, question, assets, linkedReview, version, handles, erased, withheld } = await routedQuestion(db, scope, deliverable, id, true);
      const route = await namedDecision(db, scope, question, source.source_person).catch(error => {
        if (!(error instanceof StoreError)) throw error;
        return null;
      });
      if (viewer.owner !== actor && actor !== route?.holder && actor !== route?.person) {
        throw new StoreError('forbidden');
      }
      if (withheld) throw new StoreError('unsafe_board');
      const approval = await approvedDecision(db, scope, source, question, deliverable, id, version).catch(error => {
        if (!(error instanceof StoreError)) throw error;
        return null;
      });
      const consent = route?.needsConsent && route.holder === actor && !question.resolution && !question.approval_subject ? {
        name: visibleName(route.name, handles, erased), approved: !!approval,
        machine: visibleName(String(source.machine), handles, erased),
      } : null;
      const requesterId = questionPerson(question.requester_identity);
      const requester = requesterId ? await activeProjectPerson(db, scope, requesterId) : undefined;
      const canGiveInput = viewer.owner === actor && !!requester && !question.resolution;
      const decision = await db.get(`
        SELECT sequence, status, text, note FROM mirror_answer_events
        WHERE org = ? AND project = ? AND source = ? AND deliverable = ? AND question = ?
          AND actor = ? AND routing_version = ?
        ORDER BY sequence DESC LIMIT 1
      `, ...scopeArgs(scope), deliverable, id, actor, routingVersion);
      const input = await db.get(`
        SELECT id FROM mirror_question_inputs
        WHERE org = ? AND project = ? AND source = ? AND deliverable = ? AND question = ? AND actor = ?
        ORDER BY created_at DESC, id DESC LIMIT 1
      `, ...scopeArgs(scope), deliverable, id, actor);
      const blocked = decisionBlock(question);
      const decisionStatus = decision && {
        sequence: decision.sequence,
        status: safeText([decision.text, decision.note], handles, erased) ? decision.status : 'review_required',
      };
      const publicQuestion = declaredRecord(question, 'StoredQuestion');
      const draftFields = Object.entries(draft ?? {}).filter(([key]) =>
        ['selection', 'choice', 'note', 'other', 'comment', 'asset', 'x', 'y'].includes(key))
        .map(([key, value]) => key === 'selection' ? value?.replace(/^choice:/u, '') : value);
      let draftAllowed = safeText(draftFields, handles, erased);
      for (const key of ['feedback_pins', 'html_pin']) {
        const serialized = draft?.[key];
        if (!serialized) continue;
        try {
          const value = JSON.parse(serialized);
          draftAllowed &&= safePins(key === 'html_pin' ? [value] : value, handles, erased);
        } catch { draftAllowed = false; }
      }
      return { question: publicQuestion, context: currentQuestionContext(publicQuestion), version, consent, canGiveInput, blocked,
        linkedReview, requesterName: requester ? visibleName(String(requester.name), handles, erased) : undefined,
        decision: decisionStatus, input, draftAllowed,
        canDecide: source.receipt_version === receiptVersion && approval?.person === actor && !blocked &&
          !['pending', 'uncertain', 'delivered'].includes(String(decision?.status)), assets };
    });
  }

  async consent(scope: AnswerScope, actor: string, deliverable: string, id: string,
    expectedVersion: unknown, action: unknown) {
    await this.#engine.transaction(true, async db => {
      const { source, question, version, withheld } = await routedQuestion(db, scope, deliverable, id);
      if (expectedVersion !== version) throw new StoreError('question_closed');
      const recipient = await namedDecision(db, scope, question, source.source_person);
      if (actor !== recipient.holder || !recipient.needsConsent) throw new StoreError('forbidden');
      if (withheld) throw new StoreError('unsafe_board');
      if (question.approval_subject) throw new StoreError('local_approval_required');
      const at = new Date().toISOString();
      if (action === 'withdraw') {
        await db.run(`
          UPDATE mirror_decision_consents SET withdrawn_at = ?
          WHERE org = ? AND project = ? AND source = ? AND deliverable = ? AND question = ?
            AND question_version = ? AND withdrawn_at IS NULL
        `, at, ...scopeArgs(scope), deliverable, id, version);
        return;
      }
      if (action !== 'approve') throw new StoreError('invalid_routing');
      await db.run(`
        INSERT INTO mirror_decision_consents
          (org, project, source, deliverable, question, question_version, source_person,
           decision_person, authority, revision, approved_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
        ON CONFLICT (org, project, source, deliverable, question, question_version)
        DO UPDATE SET revision = mirror_decision_consents.revision + 1,
          approved_at = excluded.approved_at, withdrawn_at = NULL
        WHERE mirror_decision_consents.withdrawn_at IS NOT NULL
      `, ...scopeArgs(scope), deliverable, id, version, actor, recipient.person, recipient.authority, at);
    });
  }

  async submit(scope: AnswerScope, actor: string, deliverable: string, id: string,
    text: unknown, note: unknown, other: unknown, feedback?: { comment?: unknown; pins?: unknown },
    expectedVersion?: unknown) {
    const result = await this.#engine.transaction(true, async db => {
      if (!await activeProjectPerson(db, scope, actor)) throw new StoreError('forbidden');
      const { source, question, linkedReview, version, handles, erased, withheld } = await routedQuestion(db, scope, deliverable, id);
      if (withheld) throw new StoreError('unsafe_board');
      if (version !== expectedVersion) throw new StoreError('question_changed');
      const answer = typeof text === 'string' && text.trim() ? cleanAnswer(text, note, other, question, linkedReview) : null;
      if (!answer && !feedback) throw new StoreError('invalid_answer');

      const direction = answer && question.intent !== 'input' ? answer : null;
      const advisory = question.intent === 'input' ? answer : null;
      const requester = questionPerson(question.requester_identity);
      const validRequester = requester && await activeProjectPerson(db, scope, requester) ? requester : null;
      const at = new Date().toISOString();
      let sequence: number | undefined;
      let inputId: string | undefined;

      if (!safeText([answer?.choice, answer?.reason, feedback?.comment], handles, erased) ||
          (feedback?.pins !== undefined && !safePins(feedback.pins, handles, erased))) {
        throw new StoreError('invalid_answer');
      }
      if (direction) {
        if (source.receipt_version !== receiptVersion) throw new StoreError('answer_delivery_disabled');
        const blocked = decisionBlock(question);
        if (blocked) throw new StoreError(blocked);
        const route = await approvedDecision(db, scope, source, question, deliverable, id, version);
        if (actor !== route.person) throw new StoreError('forbidden');
        if (await db.get(`
          SELECT sequence FROM mirror_answer_events
          WHERE org = ? AND project = ? AND source = ? AND deliverable = ? AND question = ?
            AND (status = 'pending' OR (question_version = ? AND status IN ('delivered', 'uncertain')))
        `, ...scopeArgs(scope), deliverable, id, questionVersion(question))) throw new StoreError('answer_pending');
        sequence = await nextSequence(db, scope);
        await db.run(`
          INSERT INTO mirror_answer_events (org, project, sequence, source, deliverable, question, question_version,
            actor, text, note, other, created_at, status, updated_at, routing_version, requester_person,
            authority_person, authority_kind, source_person, consent_revision, displayed_version, reference)
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        `, scope.org, scope.project, sequence, scope.source, deliverable, id, questionVersion(question), actor,
        direction.choice, direction.reason || null, Number(direction.writeIn), at, at, routingVersion,
        validRequester, route.person, route.authority, route.holder, route.revision, version, randomUUID().replaceAll('-', ''));
        await bindEvent(db, scope, sequence);
      }
      if (advisory || feedback) {
        // Until scoped member evidence is available, only the project owner submits Input.
        const author = await activeProjectPerson(db, scope, actor);
        if (!author || author.owner !== actor || !validRequester) throw new StoreError('forbidden');
        const comment = feedback ? await feedbackPayload(db, scope, deliverable, id, feedback) : null;
        inputId = randomUUID();
        await db.run(`
          INSERT INTO mirror_question_inputs
            (org, project, source, id, deliverable, question, question_version,
             requester_person, actor, text, note, other, feedback, decision_sequence, created_at)
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        `, ...scopeArgs(scope), inputId, deliverable, id, version, validRequester, actor,
        advisory?.choice ?? null, advisory?.reason || null, Number(advisory?.writeIn ?? false),
        comment ? JSON.stringify(comment) : null, sequence ?? null, at);
      }
      return { sequence, inputId };
    });
    if (result.sequence !== undefined) this.wake();
    return result;
  }

  async resend(scope: AnswerScope, actor: string, previous: number) {
    await this.#engine.transaction(true, async db => {
      const row = await db.get(`
        SELECT * FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ? AND sequence = ?
          AND routing_version = ? AND status = 'uncertain' AND actor = ? AND terminal_proof IS NOT NULL
      `, ...scopeArgs(scope), previous, routingVersion, actor);
      if (!row) throw new StoreError('answer_not_retryable');
      await this.#authorizeEvent(db, scope, row);
      if (await db.get(`
        SELECT 1 FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ?
          AND deliverable = ? AND question = ? AND sequence > ?
      `, ...scopeArgs(scope), row.deliverable, row.question, previous)) return;
      const at = new Date().toISOString();
      const sequence = await nextSequence(db, scope);
      await db.run(`
        INSERT INTO mirror_answer_events (org, project, sequence, source, deliverable, question, question_version,
          actor, text, note, other, created_at, status, updated_at, retry_of, routing_version, requester_person,
          authority_person, authority_kind, source_person, consent_revision, displayed_version, reference)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      `, scope.org, scope.project, sequence, scope.source, row.deliverable, row.question,
      row.question_version, actor, row.text, row.note, row.other, at, at, previous, routingVersion,
      row.requester_person, row.authority_person, row.authority_kind, row.source_person, row.consent_revision,
        row.displayed_version, randomUUID().replaceAll('-', ''));
      await bindEvent(db, scope, sequence);
    });
    this.wake();
  }

  async #authorizeEvent(db: Sql, scope: AnswerScope, row: Row) {

    const deliverable = String(row.deliverable);
    const id = String(row.question);
    const { source, question, version, handles, erased, withheld } = await routedQuestion(db, scope, deliverable, id);
    if (withheld || !safeText([row.text, row.note], handles, erased) ||
        !row.event_binding || eventBinding(scope, row) !== row.event_binding) throw new StoreError('unsafe_board');
    if (version !== row.displayed_version || questionVersion(question) !== row.question_version ||
        row.routing_version !== routingVersion || source.receipt_version !== receiptVersion) {
      throw new StoreError('question_closed');
    }
    const blocked = decisionBlock(question);
    if (blocked && blocked !== 'answered_locally') throw new StoreError(blocked);
    const route = await approvedDecision(db, scope, source, question, deliverable, id, version);
    if (row.actor !== route.person || row.authority_person !== route.person || row.source_person !== route.holder ||
        row.authority_kind !== route.authority || Number(row.consent_revision) !== route.revision) {
      throw new StoreError('forbidden');
    }
  }

  authorizeDelivery(scope: AnswerScope, token: string, sequence: number, version?: unknown) {
    return this.#engine.transaction(false, async db => {
      await authorize(db, scope, token);
      if (version !== receiptVersion) throw new StoreError('answer_delivery_disabled');
      const source = await sourceRow(db, scope, true);
      const row = await db.get(`
        SELECT * FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ? AND sequence > ?
        ORDER BY sequence LIMIT 1
      `, ...scopeArgs(scope), source.answer_ack);
      if (!row || Number(row.sequence) !== sequence || row.status !== 'pending') return { authorized: false };
      try {
        await this.#authorizeEvent(db, scope, row);
        return { authorized: true, event: event(scope, row), binding: row.event_binding };
      } catch (error) {
        if (error instanceof StoreError) return { authorized: false };
        throw error;
      }
    });
  }

  read(scope: AnswerScope, token: string, after: number, version: unknown, receipts?: unknown) {
    return this.#engine.transaction(false, async db => {
      await authorize(db, scope, token);
      const source = await sourceRow(db, scope, true);
      if (version !== routingVersion || receipts !== receiptVersion || source.receipt_version !== receiptVersion) {
        throw new StoreError('answer_delivery_disabled');
      }
      if (after > Number(source.answer_ack)) throw new StoreError('invalid_cursor');
      const row = await db.get(`
        SELECT * FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ? AND sequence > ?
        ORDER BY sequence LIMIT 1
      `, ...scopeArgs(scope), after);
      if (!row) return [];
      const coordinatesOnly = coordinates(scope, row);
      if (row.terminal_proof) {
        return [{ ...coordinatesOnly, status: row.status, reconcileOnly: true, proof: JSON.parse(String(row.terminal_proof)) }];
      }
      if (row.status !== 'pending') return [{ ...coordinatesOnly, status: row.status, reconcileOnly: true }];
      try {
        await this.#authorizeEvent(db, scope, row);
        return [{ ...event(scope, row), status: 'pending', binding: row.event_binding }];
      } catch (error) {
        if (!(error instanceof StoreError)) throw error;
        const status = error.code === 'unsafe_board' ? 'review_required' : 'withdrawn';
        return [{ ...coordinatesOnly, status, reconcileOnly: true }];
      }
    });
  }

  inbox(org: string, requester: string, before?: string) {
    return this.#engine.transaction(false, async db => {
      const cursor = before ? Buffer.from(before, 'base64url').toString('utf8').split('|') : ['9999', ''];
      if (before && (before.length > 800 || cursor.length !== 2 ||
          !/^\d{4}-\d\d-\d\dT[0-9:.]+Z$/u.test(cursor[0]) || !/^[A-Za-z0-9_:/-]+$/u.test(cursor[1]))) {
        throw new StoreError('invalid_cursor');
      }
      const rows = await db.all(`
        SELECT feedback.* FROM (
          SELECT i.id, i.project, i.source, i.deliverable, i.question, i.actor, i.text, i.note,
                 i.feedback, i.created_at, 'input' AS intent, NULL AS status, s.board,
                 i.project || '/' || i.source || '/i:' || i.id AS row_key
          FROM mirror_question_inputs i JOIN mirror_sources s USING (org, project, source)
          WHERE i.org = ? AND i.requester_person = ? AND s.board IS NOT NULL
          UNION ALL
          SELECT CAST(e.sequence AS TEXT) AS id, e.project, e.source, e.deliverable, e.question, e.actor,
                 e.text, e.note, NULL AS feedback, e.created_at, 'decision' AS intent, e.status, s.board,
                 e.project || '/' || e.source || '/d:' || CAST(e.sequence AS TEXT) AS row_key
          FROM mirror_answer_events e JOIN mirror_sources s USING (org, project, source)
          WHERE e.org = ? AND e.requester_person = ? AND s.board IS NOT NULL AND e.text IS NOT NULL
        ) feedback
        JOIN projects j ON j.org = ? AND j.id = feedback.project
        JOIN persons p ON p.org = j.org AND p.id = ? AND p.deleted = 0 AND p.redirect IS NULL
        JOIN org_members m ON m.org = j.org AND m.person = p.id
        WHERE (j.owner = p.id OR EXISTS (
          SELECT 1 FROM project_members a WHERE a.org = j.org AND a.project = j.id AND a.person = p.id
        )) AND (feedback.created_at < ? OR (feedback.created_at = ? AND feedback.row_key < ?))
        ORDER BY feedback.created_at DESC, feedback.row_key DESC LIMIT 50
      `, org, requester, org, requester, org, requester, cursor[0], cursor[0], cursor[1]);
      const handles = await organizationHandles(db, org);
      const erased = await erasureText(db, org);
      const visible = [];
      let withheld = 0;
      for (const row of rows) {
        const scope = { org, project: String(row.project) };
        const board = JSON.parse(String(row.board)) as JsonObject;
        const question = storedQuestion(board, String(row.deliverable), String(row.question), true);
        const author = typeof row.actor === 'string' ? await activeProjectPerson(db, scope, row.actor) : undefined;
        let feedback: { comment: string; pins: FeedbackPin[] } | null = null;
        try {
          if (typeof row.feedback === 'string') {
            const value = JSON.parse(row.feedback);
            if (!object(value) || Object.keys(value).some(key => key !== 'comment' && key !== 'pins') ||
                typeof value.comment !== 'string' || !safePins(value.pins, handles, erased)) throw new Error('invalid feedback');
            feedback = { comment: value.comment,
              pins: value.pins.map(pin => declaredRecord(pin as unknown as JsonObject, 'FeedbackPin') as unknown as FeedbackPin) };
          }
        } catch {
          withheld++;
          continue;
        }
        if ((question && (questionWithheld(question, handles) || erasedField(question, erased, 'StoredQuestion'))) ||
            !safeText([row.text, row.note, feedback?.comment, row.deliverable, row.question, row.project], handles, erased)) {
          withheld++;
          continue;
        }
        if (feedback?.pins?.length) {
          const assets = await db.all(`
            SELECT hash FROM mirror_asset_refs
            WHERE org = ? AND project = ? AND source = ? AND deliverable = ? AND question = ?
          `, org, scope.project, row.source, row.deliverable, row.question);
          const hashes = new Set(assets.map(asset => asset.hash));
          feedback.pins = feedback.pins.filter((pin: { attachment_hash: string }) => hashes.has(pin.attachment_hash));
        }
        visible.push({
          id: String(row.id), intent: String(row.intent), status: row.status, project: scope.project,
          question: String(question?.headline ?? question?.text ?? row.question), author: author ? visibleName(String(author.name), handles, erased) : null,
          text: row.text, note: row.note, feedback,
          at: String(row.created_at),
        });
      }
      const last = rows.length === 50 ? rows.at(-1) : null;
      return { entries: visible, withheld,
        before: last ? Buffer.from(String(last.created_at) + '|' + String(last.row_key)).toString('base64url') : null };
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
        WITH history AS (
          SELECT sequence, deliverable, question, status, actor, text, note, entry_kind = 'answer' AS has_answer,
            (entry_kind = 'feedback' OR feedback IS NOT NULL) AS has_feedback,
            row_number() OVER (
              PARTITION BY deliverable, question, entry_kind, feedback IS NOT NULL ORDER BY sequence DESC
            ) AS position
          FROM mirror_answer_events
          WHERE org = ? AND project = ? AND source = ?
        )
        SELECT sequence, deliverable, question, status, actor, text, note, has_answer, has_feedback
        FROM history WHERE position = 1 OR status IN ('pending', 'uncertain', 'review_required')
        ORDER BY sequence DESC
      `, ...scopeArgs(scope));
      const handles = await organizationHandles(db, scope.org);
      const erased = await erasureText(db, scope.org);
      return { enabled: !!enabled && row.receipt_version === receiptVersion,
        statuses: statuses.filter(status => safeText([status.deliverable, status.question], handles, erased))
          .map(row => ({
            sequence: row.sequence, deliverable: row.deliverable, question: row.question, actor: row.actor,
            has_answer: row.has_answer, has_feedback: row.has_feedback,
            status: safeText([row.text, row.note], handles, erased) ? row.status : 'review_required',
          })) };
    });
  }

  async acknowledge(scope: AnswerScope, token: string, sequence: number, input: unknown, version: unknown) {
    if (version !== receiptVersion || !object(input as Json)) {
      throw new StoreError('invalid_answer_status');
    }
    const claim = input as JsonObject;
    if (typeof claim.reference !== 'string' || !referencePattern.test(claim.reference)) {
      throw new StoreError('invalid_answer_status');
    }
    return this.#engine.transaction(true, async db => {
      await authorize(db, scope, token);
      const source = await sourceRow(db, scope, true);
      if (source.receipt_version !== receiptVersion) throw new StoreError('answer_delivery_disabled');
      const row = await db.get(`
        SELECT * FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ? AND sequence = ?
      `, ...scopeArgs(scope), sequence);
      if (!row || row.reference !== claim.reference) throw new StoreError('not_found');
      if (row.terminal_proof) {
        const proof = JSON.parse(String(row.terminal_proof));
        if (normalize(claim) === normalize(proof.claim)) return proof;
        throw new StoreError('answer_status_conflict');
      }
      const next = await db.get(`
        SELECT sequence FROM mirror_answer_events WHERE org = ? AND project = ? AND source = ? AND sequence > ?
        ORDER BY sequence LIMIT 1
      `, ...scopeArgs(scope), source.answer_ack);
      if (!next || Number(next.sequence) !== sequence) throw new StoreError('invalid_cursor');

      let status = String(row.status);
      if (claim.kind === 'server') {
        if (status === 'pending') {
          try {
            await this.#authorizeEvent(db, scope, row);
          } catch (error) {
            if (!(error instanceof StoreError)) throw error;
            status = error.code === 'unsafe_board' ? 'review_required' : 'withdrawn';
          }
        }
        if (Object.keys(claim).length !== 3 || status === 'pending' || claim.status !== status) {
          throw new StoreError('invalid_answer_status');
        }
      } else {
        const { binding, receipt, outcome, reason } = claim;
        if (Object.keys(claim).length !== (reason === undefined ? 5 : 6) ||
            claim.kind !== 'local' || !row.event_binding || binding !== row.event_binding ||
            typeof receipt !== 'string' || !digest.test(receipt) ||
            !['pending', 'withdrawn', 'review_required'].includes(status)) throw new StoreError('invalid_answer_status');
        if (outcome === 'accepted' && reason === undefined) status = 'delivered';
        else if (outcome === 'unconfirmed' && reason === undefined) status = 'uncertain';
        else if (outcome === 'not_sent' && typeof reason === 'string' && notSentReasons.has(reason)) {
          status = reason === 'local_answer' ? 'answered_locally' : 'blocked';
        } else throw new StoreError('invalid_answer_status');
      }
      const proof = { ...coordinates(scope, row), status, claim };
      await db.run(`
        UPDATE mirror_answer_events SET status = ?, updated_at = ?, terminal_proof = ?
        WHERE org = ? AND project = ? AND source = ? AND sequence = ?
      `, status, new Date().toISOString(), normalize(proof), ...scopeArgs(scope), sequence);
      await db.run('UPDATE mirror_sources SET answer_ack = ? WHERE org = ? AND project = ? AND source = ?',
        sequence, ...scopeArgs(scope));
      return proof;
    });
  }

  watch(subscriptions: AnswerSubscription[]) {
    return this.#engine.transaction(false, async db => {
      const wake: Array<{ index: number; sequence: number }> = [];
      for (const [index, subscription] of subscriptions.entries()) {
        const { token, after } = subscription;
        await authorize(db, subscription, token);
        if ((await sourceRow(db, subscription, true)).receipt_version !== receiptVersion) {
          throw new StoreError('answer_delivery_disabled');
        }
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
    await db.run('DELETE FROM mirror_question_inputs WHERE org = ? AND project = ? AND source = ?', ...scopeArgs(scope));
    await db.run('DELETE FROM mirror_decision_consents WHERE org = ? AND project = ? AND source = ?', ...scopeArgs(scope));
    await db.run(`
      UPDATE mirror_answer_events SET requester_person = NULL, authority_person = NULL, source_person = NULL
      WHERE org = ? AND project = ? AND source = ?
    `, ...scopeArgs(scope));
    await db.run(`
      UPDATE mirror_answer_events SET status = 'withdrawn', text = NULL, note = NULL, feedback = NULL, updated_at = ?
      WHERE org = ? AND project = ? AND source = ? AND ${pending}
    `, new Date().toISOString(), ...scopeArgs(scope));
  }

  async erase(db: Sql, org: string, actor: string) {
    const people = await db.all('SELECT id FROM persons WHERE org = ? AND (id = ? OR redirect = ?)', org, actor, actor);
    for (const person of people) {
      await db.run('DELETE FROM mirror_question_inputs WHERE org = ? AND (actor = ? OR requester_person = ?)',
        org, person.id, person.id);
      await db.run('DELETE FROM mirror_decision_consents WHERE org = ? AND (source_person = ? OR decision_person = ?)',
        org, person.id, person.id);
      await db.run('UPDATE mirror_sources SET source_person = NULL WHERE org = ? AND source_person = ?', org, person.id);
      await db.run(`
        UPDATE mirror_answer_events SET requester_person = NULL, authority_person = NULL, source_person = NULL,
          text = NULL, note = NULL, feedback = NULL,
          status = CASE WHEN ${pending} THEN 'withdrawn' ELSE status END
        WHERE org = ? AND (requester_person = ? OR authority_person = ? OR source_person = ?)
      `, org, person.id, person.id, person.id);
    }
    await db.run(`
      UPDATE mirror_answer_events SET text = NULL, note = NULL, feedback = NULL, updated_at = ?,
        status = CASE WHEN ${pending} THEN 'withdrawn' ELSE status END
      WHERE org = ? AND actor IN (SELECT id FROM persons WHERE org = ? AND (id = ? OR redirect = ?))
    `, new Date().toISOString(), org, org, actor, actor);
  }

  async scrubErased(db: Sql, org: string, hidden: ReadonlySet<string>) {
    const erased = await erasureText(db, org);
    function includesErasure(row: Row) {
      const location = [row.project, row.source, row.deliverable];
      if (hidden.has(JSON.stringify([...location, row.question])) ||
          [row.deliverable, row.question, row.text, row.note].some(value =>
            typeof value === 'string' && erased.match(value) === 'match')) return true;
      if (typeof row.feedback !== 'string') return false;
      try {
        const feedback = JSON.parse(row.feedback);
        if (!object(feedback)) return erased.match(row.feedback) === 'match';
        const { comment, ...rest } = feedback;
        return projectErased({ ...rest, text: comment }, erased, 'FeedbackNote').matches > 0;
      } catch {
        return erased.match(row.feedback) === 'match';
      }
    }
    const inputs = await db.all('SELECT project, source, id, deliverable, question, text, note, feedback FROM mirror_question_inputs WHERE org = ?', org);
    for (const row of inputs.filter(includesErasure)) {
      await db.run('DELETE FROM mirror_question_inputs WHERE org = ? AND project = ? AND source = ? AND id = ?',
        org, row.project, row.source, row.id);
    }
    const decisions = await db.all('SELECT project, source, sequence, deliverable, question, text, note, feedback FROM mirror_answer_events WHERE org = ?', org);
    for (const row of decisions.filter(includesErasure)) {
      await db.run(`UPDATE mirror_answer_events SET text = NULL, note = NULL, feedback = NULL,
        status = CASE WHEN ${pending} THEN 'review_required' ELSE status END, deliverable = ?, question = ?
        WHERE org = ? AND project = ? AND sequence = ?`,
      erased.match(String(row.deliverable)) === 'match' ? 'withheld' : row.deliverable,
      erased.match(String(row.question)) === 'match' ? 'withheld' : row.question, org, row.project, row.sequence);
    }
    const consents = await db.all('SELECT project, source, deliverable, question, question_version FROM mirror_decision_consents WHERE org = ?', org);
    for (const row of consents.filter(includesErasure)) {
      await db.run(`DELETE FROM mirror_decision_consents
        WHERE org = ? AND project = ? AND source = ? AND deliverable = ? AND question = ? AND question_version = ?`,
      org, row.project, row.source, row.deliverable, row.question, row.question_version);
    }
  }
}
