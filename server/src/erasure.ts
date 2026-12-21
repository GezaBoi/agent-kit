import { object } from './contract.ts';
import type { Json, JsonObject } from './contract.ts';

const twins: Readonly<Record<string, readonly string[]>> = {
  owner_identity: ['owner'], project_owner_identity: ['project_owner'], by_identity: ['by'],
  completed_by_identity: ['completed_by'], asked_by_identity: ['asked_by'], asker_identity: ['asked_by'],
  for_identity: ['for', 'person'], recipient_identity: ['for', 'person'], approved_by_identity: ['approved_by'],
  answered_by_identity: ['answered_by'], recorded_by_identity: ['recorded_by'],
  actor_identity: ['agent'], flagged_by_identity: ['flagged_by'], assignee_identity: ['assignee'],
};
const displayFields = new Set([
  'name', 'owner', 'project_owner', 'by', 'for', 'person', 'raw', 'asked_by', 'answered_by',
  'recorded_by', 'approved_by', 'completed_by', 'agent', 'flagged_by', 'assignee',
]);
const structuralObjects = new Set(['origin', 'project_ref']);
const deleted = 'deleted person';

export interface Erasures {
  id(id: string): boolean;
  label(label: string): boolean;
}

export function maskErased(value: Json, erased: Erasures, extension = false, display = false): Json {
  if (typeof value === 'string') return (extension || display) && erased.label(value) ? deleted : value;
  if (Array.isArray(value)) return value.map(child => maskErased(child, erased, extension));
  if (!object(value)) return value;
  const output: JsonObject = Object.fromEntries(Object.entries(value).flatMap(([key, child]) => {
    if (!extension && (key === 'items' || key === 'goals')) {
      return [[key, object(child)
        ? Object.fromEntries(Object.entries(child).map(([id, record]) => [id, maskErased(record, erased)]))
        : child]];
    }
    if (extension && erased.label(key)) return [];
    return [[key, !extension && structuralObjects.has(key) ? child :
      maskErased(child, erased, extension || key === 'ext', displayFields.has(key))]];
  }));
  function personDeleted(reference: Json): boolean {
    return object(reference) && (
      (reference.kind === 'person' && typeof reference.id === 'string' && erased.id(reference.id)) ||
      (reference.kind === 'agent' && personDeleted(reference.on_behalf_of)) ||
      (reference.kind === 'legacy' && typeof reference.raw === 'string' && erased.label(reference.raw)) ||
      ((reference.kind === 'owner' || reference.kind === 'outside') &&
        typeof reference.name === 'string' && erased.label(reference.name))
    );
  }
  if (personDeleted(value) && typeof value.name === 'string') {
    if (value.kind === 'person' || value.kind === 'agent') delete output.name;
    else output.name = deleted;
  }
  for (const [identity, labels] of Object.entries(twins)) {
    if (!personDeleted(value[identity])) continue;
    for (const field of labels) if (typeof value[field] === 'string') output[field] = deleted;
  }
  return output;
}

export function canonicalizeRedirects(
  value: Json,
  redirects: ReadonlyMap<string, { id: string; name: string | null }>,
): Json {
  if (!redirects.size) return value;
  if (Array.isArray(value)) return value.map(child => canonicalizeRedirects(child, redirects));
  if (!object(value)) return value;
  function redirected(reference: Json): { id: string; name: string | null } | undefined {
    if (!object(reference)) return undefined;
    if (reference.kind === 'person' && typeof reference.id === 'string') return redirects.get(reference.id);
    if (reference.kind === 'agent') return redirected(reference.on_behalf_of);
  }

  const output: JsonObject = Object.fromEntries(Object.entries(value).map(([key, child]) => [
    key, key === 'ext' || structuralObjects.has(key) ? child : canonicalizeRedirects(child, redirects),
  ]));
  if (value.kind === 'person' && typeof value.id === 'string') {
    const target = redirects.get(value.id);
    if (target) {
      output.id = target.id;
      if (target.name && typeof value.name === 'string') output.name = target.name;
      else delete output.name;
    }
  }
  for (const [identity, labels] of Object.entries(twins)) {
    const target = redirected(value[identity]);
    if (!target) continue;
    for (const field of labels) if (typeof value[field] === 'string') output[field] = target.name ?? deleted;
  }
  return output;
}
