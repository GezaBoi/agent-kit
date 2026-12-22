import { unsafeText } from './board-contact.ts';
import { organizationHandles, publicDisplayName } from './mirror-contact.ts';
import { erasureText } from './erasure-text.ts';
import { createHash, randomBytes, randomUUID } from 'node:crypto';
import type { Scope } from './database.ts';
import { StoreError } from './store-error.ts';
import type { Engine, Sql } from './sql.ts';

const slug = /^[a-z0-9][a-z0-9_-]{0,99}$/;
const secretPattern = /^akm_[A-Za-z0-9_-]{43}$/;
export const containsMirrorSecret = /akm_[A-Za-z0-9_-]{43}/;
const digest = (secret: string) => createHash('sha256').update(secret).digest('hex');

export async function requireMirrorOwner(db: Sql, org: string, person: string) {
  const owner = await db.get(`
    SELECT 1 FROM org_members AS m JOIN persons AS p ON p.org = m.org AND p.id = m.person
    WHERE m.org = ? AND m.person = ? AND m.role = 'owner' AND p.deleted = 0 AND p.redirect IS NULL
  `, org, person);
  if (!owner) throw new StoreError('forbidden');
}

export async function authorizeGrant(db: Sql, scope: Scope, secret: string, receiveAnswers = false): Promise<string> {
  if (!secretPattern.test(secret)) throw new StoreError('invalid_token');
  const grant = await db.get(`
    SELECT g.id FROM mirror_grants AS g
    JOIN mirror_grant_projects AS grant_project ON grant_project.org = g.org AND grant_project.grant_id = g.id
    JOIN org_members AS m ON m.org = g.org AND m.person = g.issuer
    JOIN persons AS p ON p.org = m.org AND p.id = m.person
    WHERE g.org = ? AND grant_project.project = ? AND g.digest = ? AND g.revoked = 0
      AND m.role = 'owner' AND p.deleted = 0 AND p.redirect IS NULL
      AND grant_project.receive_answers >= ?
  `, scope.org, scope.project, digest(secret), Number(receiveAnswers));
  if (!grant) throw new StoreError('invalid_token');
  return String(grant.id);
}

export class MirrorGrants {
  readonly #engine: Engine;

  constructor(engine: Engine) {
    this.#engine = engine;
  }

  list(org: string, owner: string) {
    return this.#engine.transaction(false, async db => {
      await requireMirrorOwner(db, org, owner);
      const grants = await db.all('SELECT id, label, revoked FROM mirror_grants WHERE org = ? ORDER BY label, id', org);
      const projects = await db.all('SELECT id FROM projects WHERE org = ? ORDER BY id', org);
      const scopes = await db.all('SELECT grant_id, project, receive_answers FROM mirror_grant_projects WHERE org = ? ORDER BY project', org);
      const mirrors = await db.all(`
        SELECT grant_id, project, machine FROM mirror_sources WHERE org = ? AND board IS NOT NULL ORDER BY project, machine, source
      `, org);
      const handles = await organizationHandles(db, org);
      const erased = await erasureText(db, org);
      const display = (label: unknown) => erased.match(String(label)) === 'clear'
        ? publicDisplayName(String(label), handles) : 'Name withheld';
      return {
        projects: projects.map(project => String(project.id)),
        grants: grants.map(grant => ({
          id: String(grant.id), label: display(grant.label), revoked: grant.revoked === 1,
          projects: scopes.filter(project => project.grant_id === grant.id).map(project => String(project.project)),
          receiveAnswers: scopes.some(project => project.grant_id === grant.id && project.receive_answers === 1),
          mirrors: mirrors.filter(mirror => mirror.grant_id === grant.id).map(mirror => ({
            project: String(mirror.project), machine: display(mirror.machine),
          })),
        })),
      };
    });
  }

  issue(org: string, owner: string, label: unknown, projects: unknown, receiveAnswers = false) {
    if (typeof label !== 'string' || !label.trim() || label.trim().length > 100 || /[\p{Cc}]/u.test(label) || containsMirrorSecret.test(label) ||
        !Array.isArray(projects) || !projects.length || projects.length > 100 ||
        projects.some(project => typeof project !== 'string' || !slug.test(project))) {
      throw new StoreError('invalid_grant');
    }
    const selected = [...new Set<string>(projects)];
    return this.#engine.transaction(true, async db => {
      await requireMirrorOwner(db, org, owner);
      const erased = await erasureText(db, org);
      if (unsafeText(label, await organizationHandles(db, org)) || erased.match(label.trim()) !== 'clear') {
        throw new StoreError('invalid_grant');
      }
      for (const project of selected) {
        if (!await db.get('SELECT id FROM projects WHERE org = ? AND id = ?', org, project)) {
          throw new StoreError('invalid_grant');
        }
      }
      const token = 'akm_' + randomBytes(32).toString('base64url');
      const id = randomUUID();
      await db.run('INSERT INTO mirror_grants (org, id, issuer, label, digest) VALUES (?, ?, ?, ?, ?)',
        org, id, owner, label.trim(), digest(token));
      for (const project of selected) {
        await db.run('INSERT INTO mirror_grant_projects VALUES (?, ?, ?, ?)', org, id, project, Number(receiveAnswers));
      }
      return { id, token };
    });
  }

  revoke(org: string, owner: string, id: string) {
    return this.#engine.transaction(true, async db => {
      await requireMirrorOwner(db, org, owner);
      if (!await db.get('SELECT id FROM mirror_grants WHERE org = ? AND id = ?', org, id)) {
        throw new StoreError('not_found');
      }
      await db.run('UPDATE mirror_grants SET revoked = 1 WHERE org = ? AND id = ?', org, id);
    });
  }

  async scrubErased(db: Sql, org: string) {
    const erased = await erasureText(db, org);
    for (const row of await db.all('SELECT id, label FROM mirror_grants WHERE org = ?', org)) {
      if (erased.match(String(row.label)) === 'match') {
        await db.run('UPDATE mirror_grants SET label = ? WHERE org = ? AND id = ?', 'Name withheld', org, row.id);
      }
    }
  }
}
