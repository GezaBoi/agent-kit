import Fastify from 'fastify';
import type { FastifyRequest } from 'fastify';
import { BoardConflict } from './board.ts';
import { StoreError } from './database.ts';
import type { BoardStore, Scope } from './database.ts';

export interface Viewer {
  id: string;
  session?: string;
}
export interface AppOptions {
  store: BoardStore;
  fixtures: boolean;
  viewer: (request: FastifyRequest) => Promise<Viewer | undefined>;
  canImport: (request: FastifyRequest, viewer: Viewer) => Promise<boolean>;
  trustProxy?: string[];
}
type Source = Scope & { source: string };

export function createApp(options: AppOptions) {
  const app = Fastify({ logger: false, bodyLimit: 2 * 1024 * 1024, trustProxy: options.trustProxy ?? false });
  app.addHook('onRequest', async (_request, reply) => {
    reply.header('Cache-Control', 'no-store');
    reply.header('X-Content-Type-Options', 'nosniff');
    reply.header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'");
    reply.header('Referrer-Policy', 'no-referrer');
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
  app.get('/health', async () => ({ status: 'ok' }));
  const route = '/orgs/:org/projects/:project/boards/:source';
  app.get<{ Params: Source }>(route, async (request, reply) => {
    const viewer = await options.viewer(request);
    if (!viewer) return reply.code(401).send({ error: 'login_required' });
    const data = await options.store.exportBoard(request.params, viewer.id, request.params.source);
    return reply.type('application/json').send(data);
  });
  app.put<{ Params: Source; Body: { fixture?: unknown; board?: unknown } }>(route, async (request, reply) => {
    const viewer = await options.viewer(request);
    if (!viewer) return reply.code(401).send({ error: 'login_required' });
    const fixture = options.fixtures && !viewer.session && request.body?.fixture === true;
    const authorized = fixture || await options.canImport(request, viewer);
    if (!authorized) return reply.code(403).send({ error: 'import_disabled' });
    return options.store.importBoard(request.params, viewer.id, request.params.source, request.body?.board, !fixture);
  });
  return app;
}
