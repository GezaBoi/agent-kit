import { object } from './contract.ts';
import type { Json, JsonObject } from './contract.ts';
import type { Scope } from './database.ts';
import type { Sql } from './sql.ts';
import { StoreError } from './store-error.ts';

export const routingVersion = 2;
const personPattern = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/u;

export function personId(value: unknown): string | undefined {
  return typeof value === 'string' && personPattern.test(value) ? value : undefined;
}

export function questionPerson(value: Json | undefined) {
  return object(value) && value.kind === 'person' ? personId(value.id) : undefined;
}

export async function activeProjectPerson(db: Sql, scope: Scope, person: string) {
  return db.get(`
    SELECT p.id, p.name, m.role, j.owner
    FROM projects j JOIN persons p ON p.org = j.org
    JOIN org_members m ON m.org = p.org AND m.person = p.id
    WHERE j.org = ? AND j.id = ? AND p.id = ? AND p.deleted = 0 AND p.redirect IS NULL
      AND (j.owner = p.id OR EXISTS (
        SELECT 1 FROM project_members a WHERE a.org = j.org AND a.project = j.id AND a.person = p.id))
  `, scope.org, scope.project, person);
}

export async function namedDecision(db: Sql, scope: Scope, question: JsonObject, holder: unknown) {
  if (question.intent === 'input' || !personId(holder) || typeof holder !== 'string') {
    throw new StoreError('forbidden');
  }
  const enrolled = await activeProjectPerson(db, scope, holder);
  if (!enrolled) throw new StoreError('forbidden');
  const authority = question.decision_authority ?? 'project_owner';
  const explicit = questionPerson(question.decision_recipient_identity);
  const legacy = question.intent === undefined && question.decision_recipient_identity === undefined;
  const person = explicit ?? (legacy && enrolled.owner === holder ? holder : undefined);
  if (!person || (authority !== 'project_owner' && authority !== 'source_holder')) {
    throw new StoreError('forbidden');
  }
  const recipient = await activeProjectPerson(db, scope, person);
  if (!recipient || (authority === 'project_owner' ? recipient.owner !== person : holder !== person)) {
    throw new StoreError('forbidden');
  }
  return { person, authority, holder, name: String(recipient.name ?? person), needsConsent: enrolled.owner !== holder };
}
