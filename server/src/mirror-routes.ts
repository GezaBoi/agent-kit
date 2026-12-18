import type { FastifyInstance, FastifyRequest } from 'fastify';
import type { Auth } from './auth.ts';
import type { BoardStore, Scope } from './database.ts';
import { mirrorBodyLimit } from './mirrors.ts';
import type { MirrorInput } from './mirrors.ts';
import { registerMirrorStream } from './mirror-stream.ts';

type Source = Scope & { source: string };

function bearer(request: FastifyRequest): string {
  return request.headers.authorization?.match(/^Bearer (akm_[A-Za-z0-9_-]{43})$/)?.[1] ?? '';
}

export function registerMirrorRoutes(app: FastifyInstance, store: BoardStore, auth: Auth) {
  registerMirrorStream(app, store.mirrorEvents);
  const route = '/orgs/:org/projects/:project/mirrors/:source';

  app.get<{ Params: Source }>(route, async request => {
    const { source, machine, revision, lastPushed, stale, board, conflicts } =
      await store.mirrors.read(request.params, { token: bearer(request) });
    return { source, machine, revision, lastPushed, stale, board, conflicts };
  });

  app.put<{ Params: Source; Body: MirrorInput }>(route, { bodyLimit: mirrorBodyLimit }, async request => {
    return store.mirrors.push(request.params, bearer(request), request.body ?? {});
  });

  app.delete<{ Params: Source; Body: { revision?: unknown } }>(route, async (request, reply) => {
    await store.mirrors.remove(request.params, { token: bearer(request) }, request.body?.revision);
    return reply.code(204).send();
  });

  app.post<{ Body: { label?: unknown; projects?: unknown; receiveAnswers?: unknown } }>('/mirror-grants', async (request, reply) => {
    const viewer = await auth.viewer(request);
    if (!viewer) return reply.code(401).send({ error: 'login_required' });
    if (!auth.mutation(request, viewer)) return reply.code(403).send({ error: 'csrf_required' });
    const data = await store.mirrorGrants.issue(viewer.org, viewer.id, request.body?.label, request.body?.projects,
      request.body?.receiveAnswers === true);
    return reply.code(201).send(data);
  });

  app.delete<{ Params: { grant: string } }>('/mirror-grants/:grant', async (request, reply) => {
    const viewer = await auth.viewer(request);
    if (!viewer) return reply.code(401).send({ error: 'login_required' });
    if (!auth.mutation(request, viewer)) return reply.code(403).send({ error: 'csrf_required' });
    await store.mirrorGrants.revoke(viewer.org, viewer.id, request.params.grant);
    store.mirrorEvents.wake();
    return reply.code(204).send();
  });
}
