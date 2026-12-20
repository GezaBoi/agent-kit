import { createHash, randomBytes, randomUUID } from 'node:crypto';
import type { Scope } from './database.ts';
import { boardHasHandle } from './hygiene.ts';
import type { Engine, Sql } from './sql.ts';

export const sessionIdle = 30 * 60 * 1000;
export const sessionLifetime = 12 * 60 * 60 * 1000;
export const inviteLifetime = 60 * 60 * 1000;
const challengeLifetime = 5 * 60 * 1000;
export type ProviderName = 'github' | 'oidc';

export interface VerifiedIdentity {
  provider: ProviderName;
  instance: string;
  subject: string;
}

export interface Challenge {
  provider: ProviderName;
  verifier: string;
  nonce: string;
  invite: string | null;
  return_to: string | null;
}

export function opaque(): string {
  return randomBytes(32).toString('base64url');
}

export function digest(value: string) {
  return createHash('sha256').update(value).digest('base64url');
}

async function event(
  db: Sql, org: string, action: string, actor: string | null, target: string | null = null,
  now = Date.now(), previous: string | null = null, resulting: string | null = null,
) {
  await db.run(`
    INSERT INTO auth_events (org, person, action, target, happened_at, previous_role, resulting_role)
    VALUES (?, ?, ?, ?, ?, ?, ?)
  `, org, actor, action, target, now, previous, resulting);
}

export class AuthStore {
  #engine: Engine;

  constructor(engine: Engine) {
    this.#engine = engine;
  }

  begin(provider: ProviderName, invite: string | null, now: number, returnTo: string | null = null) {
    return this.#engine.transaction(true, async db => {
      await db.run('DELETE FROM auth_challenges WHERE expires <= ?', now);
      const state = opaque();
      const browser = opaque();
      const verifier = opaque();
      const nonce = opaque();
      await db.run(`
        INSERT INTO auth_challenges (state, browser, provider, verifier, nonce, invite, expires, return_to)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
      `, digest(state), digest(browser), provider, verifier, nonce, invite && digest(invite), now + challengeLifetime, returnTo);
      return { state, browser, verifier, nonce };
    });
  }

  take(provider: ProviderName, state: string, browser: string, now: number): Promise<Challenge | undefined> {
    return this.#engine.transaction(true, async db => {
      const row = await db.get(`
        SELECT provider, verifier, nonce, invite, return_to FROM auth_challenges
        WHERE state = ? AND browser = ? AND provider = ? AND expires > ?
      `, digest(state), digest(browser), provider, now);
      if (!row) return undefined;
      await db.run('DELETE FROM auth_challenges WHERE state = ?', digest(state));
      return row as unknown as Challenge;
    });
  }

  recordFailure(org: string) {
    return this.#engine.transaction(true, db => event(db, org, 'login_failed', null));
  }

  async #bootstrap(
    db: Sql, scope: Scope, identity: VerifiedIdentity, first: VerifiedIdentity, existingOwner: string | undefined,
    existingLink: string | undefined, now: number,
  ) {
    if (identity.provider !== first.provider || identity.instance !== first.instance || identity.subject !== first.subject ||
        await db.get('SELECT org FROM auth_bootstraps WHERE org = ?', scope.org)) return undefined;
    let person = existingOwner;
    const exists = await db.get('SELECT id FROM orgs WHERE id = ?', scope.org);
    if (exists) {
      if (!person || (existingLink && existingLink !== person)) return undefined;
      const owner = await db.get(`
        SELECT person.id FROM persons AS person
        JOIN org_members AS member ON member.org = person.org AND member.person = person.id
        JOIN project_members AS project ON project.org = person.org AND project.person = person.id
        WHERE person.org = ? AND person.id = ? AND project.project = ? AND member.role = 'owner'
          AND person.deleted = 0 AND person.redirect IS NULL
      `, scope.org, person, scope.project);
      if (!owner) return undefined;
    } else {
      if (person) return undefined;
      person = randomUUID();
      await db.run('INSERT INTO orgs VALUES (?)', scope.org);
      await db.run("INSERT INTO persons (org, id, name) VALUES (?, ?, 'owner')", scope.org, person);
      await db.run("INSERT INTO org_members VALUES (?, ?, 'owner')", scope.org, person);
      await db.run('INSERT INTO projects VALUES (?, ?, ?)', scope.org, scope.project, person);
      await db.run('INSERT INTO project_members VALUES (?, ?, ?)', scope.org, scope.project, person);
    }
    await db.run('INSERT INTO auth_bootstraps VALUES (?)', scope.org);
    await event(db, scope.org, 'owner_bootstrapped', person, null, now);
    return person;
  }

  async #inviteTarget(db: Sql, org: string, person: string) {
    return await db.get(`
      SELECT target.id FROM persons AS target
      LEFT JOIN org_members AS member ON member.org = target.org AND member.person = target.id
      WHERE target.org = ? AND target.id = ? AND target.deleted = 0 AND target.redirect IS NULL
        AND (member.role IS NULL OR member.role = 'member')
        AND NOT EXISTS (SELECT 1 FROM auth_enrollments WHERE org = target.org AND person = target.id)
    `, org, person);
  }

  async #redeem(db: Sql, org: string, invite: string, now: number, expectedPerson?: string) {
    const row = await db.get(`
      SELECT invite.project, invite.person
      FROM auth_invites AS invite
      JOIN org_members AS issuer ON issuer.org = invite.org AND issuer.person = invite.issuer
      JOIN persons AS target ON target.org = invite.org AND target.id = invite.person
      WHERE invite.org = ? AND digest = ? AND expires > ? AND issuer.role IN ('owner', 'admin')
        AND target.deleted = 0 AND target.redirect IS NULL
    `, org, invite, now);
    if (!row) return undefined;
    const person = String(row.person);
    if ((expectedPerson && expectedPerson !== person) || !await this.#inviteTarget(db, org, person)) return undefined;
    await db.run("INSERT INTO org_members VALUES (?, ?, 'member') ON CONFLICT DO NOTHING", org, person);
    await db.run('INSERT INTO project_members VALUES (?, ?, ?) ON CONFLICT DO NOTHING', org, String(row.project), person);
    await db.run('DELETE FROM auth_invites WHERE digest = ?', invite);
    await event(db, org, 'invite_redeemed', person, null, now);
    return person;
  }

  signIn(
    scope: Scope, identity: VerifiedIdentity, first: VerifiedIdentity, invite: string | null, now: number,
    existingOwner?: string,
  ) {
    return this.#engine.transaction(true, async db => {
      const args = [scope.org, identity.provider, identity.instance, identity.subject] as const;
      const link = await db.get(`
        SELECT account.person, verified, member.person AS active, enrollment.person AS enrolled
        FROM accounts AS account
        JOIN persons AS person ON person.org = account.org AND person.id = account.person
        LEFT JOIN org_members AS member ON member.org = account.org AND member.person = account.person
        LEFT JOIN auth_enrollments AS enrollment ON enrollment.org = account.org AND enrollment.provider = account.type
          AND enrollment.instance = account.instance AND enrollment.subject = account.handle AND enrollment.person = account.person
        WHERE account.org = ? AND type = ? AND account.instance = ? AND handle = ?
          AND person.deleted = 0 AND person.redirect IS NULL
      `, ...args);
      let person: string | undefined;
      if (link?.enrolled && link.verified === 1 && link.active !== null && invite === null) {
        person = String(link.person);
      } else if (!link?.enrolled && !await boardHasHandle(db, scope.org, identity.subject)) {
        const linkedPerson = link ? String(link.person) : undefined;
        person = invite
          ? await this.#redeem(db, scope.org, invite, now, linkedPerson)
          : await this.#bootstrap(db, scope, identity, first, existingOwner, linkedPerson, now);
        if (person) {
          if (link) {
            await db.run('UPDATE accounts SET verified = 1 WHERE org = ? AND type = ? AND instance = ? AND handle = ?', ...args);
          } else {
            await db.run('INSERT INTO accounts VALUES (?, ?, ?, ?, ?, 1)', scope.org, person,
              identity.provider, identity.instance, identity.subject);
          }
          await db.run('INSERT INTO auth_enrollments VALUES (?, ?, ?, ?, ?, ?, ?)', ...args,
            person, invite ? 'invite' : 'bootstrap', now);
        }
      }
      if (!person) {
        await event(db, scope.org, 'login_failed', null, null, now);
        return undefined;
      }
      await db.run('DELETE FROM auth_sessions WHERE expires <= ? OR idle <= ?', now, now);
      const session = opaque();
      await db.run('INSERT INTO auth_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', digest(session), opaque(), scope.org,
        person, identity.provider, identity.instance, identity.subject, now + sessionIdle, now + sessionLifetime);
      await event(db, scope.org, 'login', person, null, now);
      return session;
    });
  }

  issueInvite(scope: Scope, issuer: string, target: { name: string } | { id: string }, now: number) {
    return this.#engine.transaction(true, async db => {
      const admin = await db.get(`
        SELECT member.person FROM org_members AS member
        JOIN project_members AS project ON project.org = member.org AND project.person = member.person
        WHERE member.org = ? AND project.project = ? AND member.person = ? AND role IN ('owner', 'admin')
      `, scope.org, scope.project, issuer);
      if (!admin) return undefined;
      const person = 'id' in target ? target.id : randomUUID();
      if ('id' in target) {
        if (!await this.#inviteTarget(db, scope.org, person)) return undefined;
      } else {
        await db.run('INSERT INTO persons (org, id, name) VALUES (?, ?, ?)', scope.org, person, target.name);
      }
      await db.run('DELETE FROM auth_invites WHERE expires <= ?', now);
      const invite = opaque();
      await db.run('INSERT INTO auth_invites VALUES (?, ?, ?, ?, ?, ?)', digest(invite), scope.org, scope.project,
        person, issuer, now + inviteLifetime);
      await event(db, scope.org, 'invite_issued', issuer, person, now);
      return { invite, person };
    });
  }

  changeMemberRole(org: string, actor: string, person: string, role: 'member' | 'admin') {
    return this.#engine.transaction(true, async db => {
      const owner = await db.get("SELECT role FROM org_members WHERE org = ? AND person = ? AND role = 'owner'", org, actor);
      const target = await db.get("SELECT role FROM org_members WHERE org = ? AND person = ? AND role <> 'owner'", org, person);
      if (!owner || !target) return false;
      if (target.role !== role) {
        await db.run('UPDATE org_members SET role = ? WHERE org = ? AND person = ?', role, org, person);
        await event(db, org, 'role_changed', actor, person, Date.now(), String(target.role), role);
      }
      return true;
    });
  }

  session(value: string, now: number) {
    return this.sessionByDigest(digest(value), now, true);
  }

  sessionByDigest(key: string, now: number, renew = false) {
    return this.#engine.transaction(renew, async db => {
      const row = await db.get(`
        SELECT session.org, session.person, csrf, expires
        FROM auth_sessions AS session
        JOIN accounts AS account ON account.org = session.org AND account.person = session.person
          AND account.type = session.provider AND account.instance = session.instance
          AND account.handle = session.subject AND account.verified = 1
        JOIN auth_enrollments AS enrolled ON enrolled.org = session.org AND enrolled.person = session.person
          AND enrolled.provider = session.provider AND enrolled.instance = session.instance AND enrolled.subject = session.subject
        JOIN org_members AS member ON member.org = session.org AND member.person = session.person
        JOIN persons AS person ON person.org = session.org AND person.id = session.person
        WHERE session.digest = ? AND idle > ? AND expires > ? AND person.deleted = 0 AND person.redirect IS NULL
      `, key, now, now);
      if (!row) return undefined;
      if (renew) await db.run('UPDATE auth_sessions SET idle = ? WHERE digest = ?', Math.min(now + sessionIdle, Number(row.expires)), key);
      return { id: String(row.person), org: String(row.org), session: key, csrf: String(row.csrf) };
    });
  }

  revoke(session: string) {
    return this.#engine.transaction(true, db => db.run('DELETE FROM auth_sessions WHERE digest = ?', session));
  }
}
