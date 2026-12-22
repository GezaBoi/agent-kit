import type { FastifyInstance } from 'fastify';
import { receiptVersion } from './mirror-events.ts';
import type { AnswerScope, AnswerSubscription, MirrorEvents } from './mirror-events.ts';
import { StoreError } from './store-error.ts';

const slug = /^[a-z0-9][a-z0-9_-]{0,99}$/;
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const token = /^akm_[A-Za-z0-9_-]{43}$/;
const heartbeat = 5_000;
const maxStreams = 64;

function sequence(value: unknown) {
  const match = typeof value === 'string' && /^\d{1,15}$/.test(value) ? Number(value) : value;
  if (typeof match !== 'number' || !Number.isSafeInteger(match) || match < 0) {
    throw new StoreError('invalid_cursor');
  }
  return match;
}

function parseSubscriptions(value: unknown): AnswerSubscription[] {
  if (!Array.isArray(value) || !value.length || value.length > 50) throw new StoreError('invalid_subscription');
  return value.map(subscription => {
    if (!subscription || typeof subscription !== 'object' ||
        typeof subscription.org !== 'string' || !slug.test(subscription.org) ||
        typeof subscription.project !== 'string' || !slug.test(subscription.project) ||
        typeof subscription.source !== 'string' || !uuid.test(subscription.source) ||
        subscription.routingVersion !== 2 || subscription.receiptVersion !== receiptVersion ||
        typeof subscription.token !== 'string' || !token.test(subscription.token)) {
      throw new StoreError('invalid_subscription');
    }
    return { org: subscription.org, project: subscription.project, source: subscription.source,
      token: subscription.token, after: sequence(subscription.after) };
  });
}

export function registerMirrorStream(app: FastifyInstance, store: MirrorEvents) {
  let active = 0;
  app.get<{ Params: AnswerScope; Querystring: { after?: string; routingVersion?: string; receiptVersion?: string } }>(
    '/orgs/:org/projects/:project/mirrors/:source/events', async request => {
      const credential = request.headers.authorization?.match(/^Bearer (akm_[A-Za-z0-9_-]{43})$/)?.[1] ?? '';
      return { events: await store.read(request.params, credential, sequence(request.query.after ?? '0'),
        Number(request.query.routingVersion), Number(request.query.receiptVersion)) };
    });

  app.put<{ Params: AnswerScope & { sequence: string }; Body: { claim?: unknown; receiptVersion?: unknown } }>(
    '/orgs/:org/projects/:project/mirrors/:source/events/:sequence', async request => {
      const credential = request.headers.authorization?.match(/^Bearer (akm_[A-Za-z0-9_-]{43})$/)?.[1] ?? '';
      return store.acknowledge(request.params, credential, sequence(request.params.sequence), request.body?.claim,
        request.body?.receiptVersion);
    });

  app.post<{ Params: AnswerScope & { sequence: string }; Body: { receiptVersion?: unknown } }>(
    '/orgs/:org/projects/:project/mirrors/:source/events/:sequence/authorize', async request => {
      const credential = request.headers.authorization?.match(/^Bearer (akm_[A-Za-z0-9_-]{43})$/)?.[1] ?? '';
      return store.authorizeDelivery(request.params, credential, sequence(request.params.sequence), request.body?.receiptVersion);
    });

  app.post<{ Body: { subscriptions?: unknown } }>('/mirror-events/stream',
    { bodyLimit: 16_384, config: { rateLimit: { max: 30, timeWindow: '1 minute' } } }, async (request, reply) => {
      const subscriptions = parseSubscriptions(request.body?.subscriptions);
      const resume = request.headers['last-event-id'];
      if (resume !== undefined && resume !== subscriptions.map(subscription => subscription.after).join(',')) {
        throw new StoreError('invalid_cursor');
      }
      const initial = await store.watch(subscriptions);
      if (active >= maxStreams) return reply.code(503).send({ error: 'streams_busy' });
      active += 1;
      // Preserve the security headers already set by the application's request hook.
      reply.hijack();
      const response = reply.raw;
      for (const [name, value] of Object.entries(reply.getHeaders())) {
        if (value !== undefined) response.setHeader(name, value);
      }
      response.writeHead(200, { 'Content-Type': 'text/event-stream; charset=utf-8', 'Connection': 'keep-alive',
        'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no',
      });
      const sent = subscriptions.map(subscription => subscription.after);
      let checking = false;
      let dirty = false;
      let closed = false;
      function emit(events: Awaited<ReturnType<MirrorEvents['watch']>>) {
        const changed = events.filter(({ index, sequence }) => sequence > sent[index]);
        for (const { index, sequence } of changed) sent[index] = sequence;
        const frame = changed.length ? `id: ${sent.join(',')}\nevent: wake\ndata: [${changed.map(e => e.index).join(',')}]\n\n`
          : ': ready\n\n';
        if (!response.write(frame)) response.end();
      }
      const refresh = async () => {
        if (closed) return;
        if (checking) {
          dirty = true;
          return;
        }
        checking = true;
        try {
          do {
            dirty = false;
            const events = await store.watch(subscriptions);
            if (!closed) emit(events);
          } while (dirty && !closed);
        } catch {
          response.end();
        } finally {
          checking = false;
        }
      };
      const unsubscribe = store.subscribe(() => { void refresh(); });
      const timer = setInterval(() => { void refresh(); }, heartbeat).unref();
      response.once('close', () => {
        closed = true;
        active -= 1;
        unsubscribe();
        clearInterval(timer);
      });
      emit(initial);
    });
}
