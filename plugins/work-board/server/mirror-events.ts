import type { BoardCli } from "./cli";
import type { MirrorEvent, MirrorLink } from "../shared/mirror";

type Transport = ReturnType<BoardCli["mirrorTransport"]>;
type Outcome = "delivered" | "answered_locally" | "withdrawn" | "blocked" | "uncertain";
type Session = {
  links: MirrorLink[];
  signature: string;
  closed: boolean;
  connection?: Transport;
  timer?: ReturnType<typeof setTimeout>;
  attempt: number;
  retry: Map<string, ReturnType<typeof setTimeout>>;
};

export function mirrorEventSessions(
  client: () => Promise<BoardCli>,
  deliver: (link: MirrorLink, event: MirrorEvent, actor: string, cli: BoardCli) => Promise<Outcome>,
) {
  const sessions = new Map<string, Session>();
  const pending = new Map<string, { again: boolean }>();

  async function drain(cli: BoardCli, link: MirrorLink) {
    const key = link.key + "/" + link.source;
    const current = pending.get(key);
    if (current) {
      current.again = true;
      return;
    }
    const job = { again: false };
    pending.set(key, job);
    try {
      do {
        job.again = false;
        const batch = await cli.mirrorEvents(link);
        if (batch.disconnected || !batch.server_person) return;
        for (const event of batch.events) {
          const outcome = event.status === "pending" ? await deliver(link, event, batch.server_person, cli) : undefined;
          await cli.acknowledgeMirrorEvent(link, event.sequence, outcome);
        }
        if (batch.events.length === 50) job.again = true;
      } while (job.again);
    } finally {
      pending.delete(key);
    }
  }

  function pull(cli: BoardCli, session: Session, links: readonly MirrorLink[]) {
    for (const link of links) {
      clearTimeout(session.retry.get(link.key));
      session.retry.delete(link.key);
      void drain(cli, link).catch(() => {
        if (session.closed) return;
        console.error("Could not process Work Board answer events. Retrying.");
        session.retry.set(link.key, setTimeout(() => {
          pull(cli, session, [link]);
        }, 15_000).unref());
      });
    }
  }

  async function connect(origin: string, session: Session) {
    if (session.closed) return;
    try {
      const cli = await client();
      if (session.closed) return;
      const transport = cli.mirrorTransport(origin, session.links,
        () => {
          session.attempt = 0;
          pull(cli, session, session.links);
        },
        keys => {
          const selected = new Set(keys);
          pull(cli, session, session.links.filter(link => selected.has(link.key)));
        });
      session.connection = transport;
      await transport.closed;
      if (!session.closed) pull(cli, session, session.links);
    } finally {
      if (!session.closed) {
        const delay = Math.min(60_000, 2_000 * 2 ** Math.min(session.attempt++, 5));
        session.timer = setTimeout(() => { void connect(origin, session).catch(() => undefined); }, delay).unref();
      }
    }
  }

  function stop(session: Session) {
    session.closed = true;
    clearTimeout(session.timer);
    for (const retry of session.retry.values()) clearTimeout(retry);
    session.connection?.close();
  }

  return {
    reconcile(links: readonly MirrorLink[]) {
      const origins = new Map<string, MirrorLink[]>();
      for (const link of links) {
        if (!link.receives) continue;
        const group = origins.get(link.origin) ?? [];
        group.push(link);
        origins.set(link.origin, group);
      }
      for (const [origin, session] of sessions) {
        if (origins.has(origin)) continue;
        stop(session);
        sessions.delete(origin);
      }
      for (const [origin, links] of origins) {
        links.sort((left, right) => left.key.localeCompare(right.key));
        const signature = JSON.stringify(links.map(({ key, checkout, source }) => [key, checkout, source]));
        const current = sessions.get(origin);
        if (current?.signature === signature) continue;
        if (current) stop(current);
        const session = { signature, links, closed: false, attempt: 0, retry: new Map() };
        sessions.set(origin, session);
        void connect(origin, session).catch(() => undefined);
      }
    },
    close() {
      for (const session of sessions.values()) stop(session);
      sessions.clear();
    },
  };
}
