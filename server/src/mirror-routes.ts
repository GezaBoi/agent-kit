import type { FastifyInstance, FastifyRequest } from 'fastify';
import { createHash } from 'node:crypto';
import type { Auth } from './auth.ts';
import type { BoardStore, Scope } from './database.ts';
import { mirrorBodyLimit } from './mirrors.ts';
import { mirrorRasterLimit } from './mirror-raster.ts';
import { encodedBundleLimit } from './mirror-bundle.ts';
import type { MirrorInput } from './mirrors.ts';
import { registerMirrorStream } from './mirror-stream.ts';
import { StoreError } from './store-error.ts';
import { object } from './contract.ts';

type Source = Scope & { source: string };

function bearer(request: FastifyRequest): string {
  return request.headers.authorization?.match(/^Bearer (akm_[A-Za-z0-9_-]{43})$/)?.[1] ?? '';
}

export function registerMirrorRoutes(app: FastifyInstance, store: BoardStore, auth: Auth) {
  registerMirrorStream(app, store.mirrorEvents);
  const route = '/orgs/:org/projects/:project/mirrors/:source';
  app.get<{ Params: Source }>(route + '/decision-authority', request =>
    store.mirrorEvents.decisionAuthority(request.params, bearer(request)));
  app.get<{ Params: Source }>(route + '/erasure-status', { config: { rateLimit: false } }, async (request, reply) => {
    reply.header('Cache-Control', 'no-store');
    return store.mirrors.erasureStatus(request.params, bearer(request));
  });
  app.register(async checks => {
    const media = 'application/vnd.agent-kit.erasure-check+json';
    checks.addContentTypeParser(media, { parseAs: 'buffer' }, (_request, body, done) => done(null, body));
    checks.post<{ Params: Source; Body: Buffer }>(route + '/erasure-check', { bodyLimit: mirrorBodyLimit }, (request, reply) => {
      reply.header('Cache-Control', 'no-store');
      if (!Buffer.isBuffer(request.body)) throw new StoreError('invalid_cleanup_request');
      let input;
      try { input = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(request.body)); }
      catch { throw new StoreError('invalid_cleanup_request'); }
      if (!object(input)) throw new StoreError('invalid_cleanup_request');
      return store.mirrors.cleanupPlan(request.params, bearer(request), input, createHash('sha256').update(request.body).digest('hex'));
    });
  });
  app.get<{ Params: Source }>(route + '/mockup-mode', async request => {
    await store.mirrorAssets.authorize(request.params, bearer(request));
    return { mode: auth.mockupOrigin ? 'interactive' : 'static' };
  });

  app.register(async uploads => {
    const receiving = new Set<FastifyRequest>();
    async function beforeUpload(request: FastifyRequest<{ Params: Source }>) {
      await store.mirrorAssets.authorize(request.params, bearer(request));
      if (receiving.size) throw new StoreError('mockup_busy');
      receiving.add(request);
      request.raw.once('aborted', () => receiving.delete(request));
    }
    uploads.addHook('onResponse', async request => { receiving.delete(request); });
    uploads.addContentTypeParser(['image/png', 'image/jpeg', 'image/webp', 'application/vnd.agent-kit.mockup+json'],
      { parseAs: 'buffer' },
      (_request, body, done) => done(null, body));
    uploads.post<{ Params: Source; Body: { hashes?: unknown } }>(route + '/assets/lookup',
      { bodyLimit: 48_000 }, async request => store.mirrorAssets.lookup(request.params, bearer(request), request.body?.hashes));
    uploads.put<{ Params: Source & { hash: string }; Body: Buffer }>(route + '/assets/:hash',
      { bodyLimit: mirrorRasterLimit, onRequest: beforeUpload,
        config: { rateLimit: { max: 30, timeWindow: '1 minute' } } }, async (request, reply) => {
        if (!Buffer.isBuffer(request.body)) return reply.code(415).send({ error: 'invalid_mockup_raster' });
        const type = String(request.headers['content-type'] ?? '').split(';', 1)[0].toLowerCase();
        return reply.code(201).send(await store.mirrorAssets.stage(request.params, bearer(request), request.params.hash,
          request.body, type));
      });
    uploads.put<{ Params: Source & { hash: string; mode: string }; Body: Buffer }>(route + '/bundles/:mode/:hash',
      { bodyLimit: encodedBundleLimit, onRequest: beforeUpload,
        config: { rateLimit: { max: 8, timeWindow: '1 minute' } } }, async (request, reply) => {
        const { hash, mode } = request.params;
        if (mode !== 'static' && (mode !== 'interactive' || !auth.mockupOrigin)) {
          return reply.code(400).send({ error: 'mockup_mode_unavailable' });
        }
        if (!Buffer.isBuffer(request.body) || request.headers['content-type'] !== 'application/vnd.agent-kit.mockup+json') {
          return reply.code(415).send({ error: 'invalid_mockup_bundle' });
        }
        return reply.code(201).send(await store.mirrorAssets.stage(request.params, bearer(request), hash, request.body,
          request.headers['content-type'], mode));
      });
  });

  app.get<{ Params: Omit<Source, 'org'> & { hash: string } }>('/mirrors/:project/:source/assets/:hash', async (request, reply) => {
    const viewer = await auth.viewer(request);
    if (!viewer) return reply.code(404).send({ error: 'not_found' });
    const asset = await store.mirrorAssets.read({ org: viewer.org, ...request.params }, viewer.id, request.params.hash);
    if (asset.mime !== 'image/webp') return reply.code(404).send({ error: 'not_found' });
    return reply.type(asset.mime).header('Content-Disposition', 'inline; filename="mockup.webp"').send(asset.bytes);
  });

  app.get<{ Params: Source }>(route, async request => {
    const { source, machine, revision, lastPushed, stale, board, conflicts, withheld } =
      await store.mirrors.read(request.params, { token: bearer(request) });
    return { source, machine, revision, lastPushed, stale, board, conflicts, withheld };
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
