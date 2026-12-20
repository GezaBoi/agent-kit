import { timingSafeEqual } from 'node:crypto';
import type { FastifyInstance, FastifyReply, FastifyRequest } from 'fastify';
import { sessionLifetime } from './auth-store.ts';
import type { AuthStore, ProviderName, VerifiedIdentity } from './auth-store.ts';
import type { LoginConfig } from './config.ts';
import type { Provider } from './providers.ts';

const authCookie = '__Host-agent-kit-session';
const stateCookie = '__Host-agent-kit-oauth';
const tokenPattern = /^[A-Za-z0-9_-]{43}$/;

function mirrorDestination(value: unknown) {
  if (typeof value !== 'string' || value.length > 2000 ||
      !/^\/mirrors(?:[/?]|$)/u.test(value) || /[\\\p{Cc}]/u.test(value)) return null;
  const url = new URL(value, 'https://work-board.invalid');
  if (!/^\/mirrors(?:\/|$)/u.test(url.pathname)) return null;
  return url.pathname + url.search;
}

export function signInPage(returnTo: string) {
  const destination = mirrorDestination(returnTo);
  return destination ? '/?' + new URLSearchParams({ returnTo: destination }) : '/';
}

export interface SignedIn {
  id: string;
  org: string;
  session: string;
  csrf: string;
}

function readCookie(request: FastifyRequest, name: string) {
  const values = request.headers.cookie?.split(';').map(part => part.trim())
    .filter(part => part.startsWith(name + '='));
  const value = values?.length === 1 ? values[0].slice(name.length + 1) : '';
  return tokenPattern.test(value) ? value : undefined;
}

function cookie(reply: FastifyReply, name: string, value: string, seconds: number) {
  reply.header('Set-Cookie', name + '=' + value + '; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=' + seconds);
}

function validCSRF(request: FastifyRequest, viewer: SignedIn, origin: string,
  csrf: unknown = request.headers['x-csrf-token']): boolean {
  return request.headers.origin === origin && typeof csrf === 'string' && tokenPattern.test(csrf) &&
    timingSafeEqual(Buffer.from(csrf), Buffer.from(viewer.csrf));
}

export function createAuth(store: AuthStore, config: LoginConfig, providers: Provider[], now = Date.now) {
  const byName = new Map(providers.map(provider => [provider.name, provider]));
  const first = byName.get(config.firstProvider);
  if (!first) throw new Error('login_provider_required');
  const firstOwner: VerifiedIdentity = {
    provider: config.firstProvider, instance: first.instance, subject: config.firstSubject,
  };
  const origin = config.origin.origin;

  async function viewer(request: FastifyRequest) {
    const value = readCookie(request, authCookie);
    return value ? store.session(value, now()) : undefined;
  }

  return {
    origin: config.origin,
    mockupOrigin: config.mockupOrigin,
    viewer,
    mutation: (request: FastifyRequest, identity: SignedIn) => validCSRF(request, identity, origin),
    formMutation: (request: FastifyRequest, identity: SignedIn, csrf: unknown) =>
      typeof csrf === 'string' && validCSRF(request, identity, origin, csrf),
    register(app: FastifyInstance) {
      app.addContentTypeParser('application/x-www-form-urlencoded', { parseAs: 'string' }, (_request, body, done) => {
        done(null, Object.fromEntries(new URLSearchParams(String(body))));
      });
      const limit = { config: { rateLimit: { max: 10, timeWindow: '1 minute' } } };
      type ReturnTo = { returnTo?: string };
      type Start = { Params: { provider: ProviderName }; Body: { invite?: unknown }; Querystring: ReturnTo };
      function callback(provider: ProviderName) {
        return new URL('/auth/' + provider + '/callback', origin);
      }

      app.get<{ Querystring: ReturnTo }>('/', async (request, reply) => {
        const destination = mirrorDestination(request.query.returnTo);
        if (await viewer(request)) return reply.code(303).redirect(destination ?? '/mirrors');
        const query = destination ? '?' + new URLSearchParams({ returnTo: destination }) : '';
        const links = providers.map(({ name }) => `<li><a href="/auth/${name}/start${query}">Sign in with ${name}</a>
          <form method="post" action="/auth/${name}/start${query}">
          <label>Invite token <input name="invite" required autocomplete="off"></label>
          <button>Accept invite with ${name}</button></form></li>`).join('');
        return reply.type('text/html').send(`<!doctype html><html lang="en"><meta charset="utf-8">
          <title>Work Board</title><h1>Work Board</h1><ul>${links}</ul></html>`);
      });

      async function start(request: FastifyRequest<Start>, reply: FastifyReply) {
        const provider = byName.get(request.params.provider);
        if (!provider) return reply.code(404).send({ error: 'not_found' });
        let invite: string | null = null;
        if (request.method === 'POST') {
          if (request.headers.origin !== origin) return reply.code(403).send({ error: 'invalid_origin' });
          if (typeof request.body?.invite !== 'string' || !tokenPattern.test(request.body.invite)) {
            return reply.code(400).send({ error: 'invalid_invite' });
          }
          invite = request.body.invite;
        }
        const challenge = await store.begin(provider.name, invite, now(), mirrorDestination(request.query.returnTo));
        cookie(reply, stateCookie, challenge.browser, 5 * 60);
        return reply.code(303).redirect(provider.authorize(challenge, callback(provider.name)).href);
      }

      app.get<Start>('/auth/:provider/start', limit, start);
      app.post<Start>('/auth/:provider/start', limit, start);
      app.get<{ Params: { provider: ProviderName } }>('/auth/:provider/callback', limit, async (request, reply) => {
        const provider = byName.get(request.params.provider);
        if (!provider) return reply.code(404).send({ error: 'not_found' });
        const response = callback(provider.name);
        response.search = new URL(request.url, origin).search;
        const state = response.searchParams.get('state');
        const browser = readCookie(request, stateCookie);
        const challenge = state && tokenPattern.test(state) && browser &&
          await store.take(provider.name, state, browser, now());
        cookie(reply, stateCookie, '', 0);
        if (!challenge || !state) {
          await store.recordFailure(config.scope.org);
          return reply.code(403).send({ error: 'login_failed' });
        }
        let identity: VerifiedIdentity;
        try {
          identity = await provider.verify(response, callback(provider.name), challenge, state);
        } catch {
          await store.recordFailure(config.scope.org);
          return reply.code(403).send({ error: 'login_failed' });
        }
        const session = await store.signIn(config.scope, identity, firstOwner, challenge.invite, now(), config.existingOwner);
        if (!session) return reply.code(403).send({ error: 'login_failed' });
        const prior = await viewer(request);
        if (prior) await store.revoke(prior.session);
        cookie(reply, authCookie, session, sessionLifetime / 1000);
        return reply.code(303).redirect(mirrorDestination(challenge.return_to) ?? '/mirrors');
      });

      app.get('/session', async (request, reply) => {
        const identity = await viewer(request);
        if (!identity) return reply.code(401).send({ error: 'login_required' });
        return { person: identity.id, organization: identity.org, csrf: identity.csrf };
      });

      async function mutation(request: FastifyRequest, reply: FastifyReply) {
        const identity = await viewer(request);
        if (!identity) {
          await reply.code(401).send({ error: 'login_required' });
          return undefined;
        }
        if (!validCSRF(request, identity, origin)) {
          await reply.code(403).send({ error: 'csrf_required' });
          return undefined;
        }
        return identity;
      }

      app.post('/logout', async (request, reply) => {
        const identity = await mutation(request, reply);
        if (!identity) return;
        await store.revoke(identity.session);
        cookie(reply, authCookie, '', 0);
        return reply.code(204).send();
      });

      app.put<{ Params: { person: string }; Body: { role?: unknown } }>('/members/:person/role', limit, async (request, reply) => {
        const identity = await mutation(request, reply);
        if (!identity) return;
        const role = request.body?.role;
        if (role !== 'admin' && role !== 'member') return reply.code(400).send({ error: 'invalid_role' });
        if (!await store.changeMemberRole(identity.org, identity.id, request.params.person, role)) {
          return reply.code(403).send({ error: 'role_change_forbidden' });
        }
        return reply.code(204).send();
      });

      app.post<{ Body: { person?: unknown; name?: unknown } }>('/invites', limit, async (request, reply) => {
        const identity = await mutation(request, reply);
        if (!identity) return;
        const { person, name } = request.body ?? {};
        const target = typeof person === 'string' && person.length > 0 && person.length <= 255 ? { id: person } :
          typeof name === 'string' && name.trim() && name.length <= 120 ? { name: name.trim() } : undefined;
        if (!target) return reply.code(400).send({ error: 'invalid_person' });
        const result = await store.issueInvite(config.scope, identity.id, target, now());
        if (!result) return reply.code(403).send({ error: 'invite_forbidden' });
        return reply.code(201).send(result);
      });
    },
  };
}

export type Auth = ReturnType<typeof createAuth>;
