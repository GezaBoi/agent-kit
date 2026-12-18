import Fastify from 'fastify';
import rateLimit from '@fastify/rate-limit';
import type { Auth } from './auth.ts';
import type { FastifyRequest } from 'fastify';
import { BoardConflict } from './board.ts';
import { StoreError } from './database.ts';
import type { BoardStore, Scope } from './database.ts';

export interface Viewer {
  id: string;
  session?: string;
  csrf?: string;
  org?: string;
}
export interface AppOptions {
  store: BoardStore;
  fixtures: boolean;
  auth?: Auth;
  fixtureViewer?: string;
  trustProxy?: string[];
}
type Source = Scope & { source: string };

export async function createApp(options: AppOptions) {
  const app = Fastify({ logger: false, bodyLimit: 2 * 1024 * 1024, trustProxy: options.trustProxy ?? false });
  await app.register(rateLimit, { global: true, max: 180, timeWindow: '1 minute' });
  async function resolveViewer(request: FastifyRequest): Promise<Viewer | undefined> {
    if (options.auth) return options.auth.viewer(request);
    if (options.fixtureViewer) return { id: options.fixtureViewer };
  }

  app.addHook('onRequest', async (_request, reply) => {
    reply.header('Cache-Control', 'no-store');
    reply.header('X-Content-Type-Options', 'nosniff');
    reply.header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'");
    reply.header('Referrer-Policy', 'no-referrer');
    if (options.auth) reply.header('Strict-Transport-Security', 'max-age=31536000');
  });
  app.setErrorHandler((error, _request, reply) => {
    if (error instanceof BoardConflict) return reply.code(409).send({ error: error.message, records: error.keys });
    if (error instanceof StoreError) {
      const status = error.code === 'not_found' ? 404 : error.code === 'forbidden' ? 403 : 400;
      return reply.code(status).send({ error: error.code });
    }
    const status = (error as { statusCode?: number }).statusCode ?? 500;
    if (status >= 400 && status < 500) return reply.code(status).send({ error: 'invalid_request' });
    return reply.code(500).send({ error: 'internal_error' });
  });
  options.auth?.register(app);
  app.get('/health', { config: { rateLimit: false } }, async () => ({ status: 'ok' }));
  const route = '/orgs/:org/projects/:project/boards/:source';
  app.get<{ Params: Source }>(route, async (request, reply) => {
    const viewer = await resolveViewer(request);
    if (!viewer) return reply.code(401).send({ error: 'login_required' });
    if (viewer.org && viewer.org !== request.params.org) return reply.code(404).send({ error: 'not_found' });
    const data = await options.store.exportBoard(request.params, viewer.id, request.params.source);
    return reply.type('application/json').send(data);
  });
  app.put<{ Params: Source; Body: { fixture?: unknown; board?: unknown } }>(route, async (request, reply) => {
    const viewer = await resolveViewer(request);
    if (!viewer) return reply.code(401).send({ error: 'login_required' });
    const fixture = options.fixtures && !viewer.session && request.body?.fixture === true;
    if (viewer.org && viewer.org !== request.params.org) return reply.code(404).send({ error: 'not_found' });
    const authorized = viewer.org && viewer.session && viewer.csrf && options.auth &&
      options.auth.mutation(request, { id: viewer.id, org: viewer.org, session: viewer.session, csrf: viewer.csrf });
    if (!fixture && !authorized) return reply.code(403).send({ error: 'import_disabled' });
    return options.store.importBoard(request.params, viewer.id, request.params.source, request.body?.board, !fixture);
  });
  return app;
}
