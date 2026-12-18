import type { GlobalId, IdentityRef } from './board.generated.ts';
import type { Person } from './database.ts';

export type ResolvedIdentity =
  | { kind: 'person'; id: GlobalId; label: string }
  | { kind: 'deleted'; id: GlobalId; label: 'deleted person' }
  | { kind: 'unresolved'; label: 'needs identity'; reference: IdentityRef | string }
  | { kind: 'agent'; id: GlobalId; host?: string; person?: ResolvedIdentity };

export interface IdentityDirectory {
  person(id: GlobalId): Promise<Person | undefined>;
  legacy(label: string): Promise<Person | undefined>;
  owner(): Promise<Person | undefined>;
}

export async function resolveIdentity(reference: IdentityRef | string, directory: IdentityDirectory): Promise<ResolvedIdentity> {
  const unresolved = { kind: 'unresolved', label: 'needs identity', reference } as const;
  if (typeof reference !== 'string' && reference.kind === 'agent') {
    return {
      kind: 'agent', id: reference.id, host: reference.host,
      person: reference.on_behalf_of && await resolveIdentity(reference.on_behalf_of, directory),
    };
  }
  let person: Person | undefined;
  if (typeof reference === 'string') person = await directory.legacy(reference);
  else if (reference.kind === 'person') person = await directory.person(reference.id);
  else if (reference.kind === 'role' && reference.role === 'owner') person = await directory.owner();
  else if (reference.kind === 'owner') person = await directory.legacy(reference.name);
  else if (reference.kind === 'legacy') person = await directory.legacy(reference.raw);
  if (!person) return unresolved;
  if (person.deleted) return { kind: 'deleted', id: person.id, label: 'deleted person' };
  return { kind: 'person', id: person.id, label: person.name ?? '' };
}

export function recipientPerson(identity: ResolvedIdentity): GlobalId | undefined {
  if (identity.kind === 'person') return identity.id;
  if (identity.kind === 'agent' && identity.person) return recipientPerson(identity.person);
}
