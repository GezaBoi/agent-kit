import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { promisify } from "node:util";
import type { PluginHandlerContext } from "@getpaseo/plugin/server";

const exec = promisify(execFile);

type HostClient = {
  connect(): Promise<void>;
  close(): Promise<void>;
  getLastServerInfoMessage(): { serverId: string; version?: string | null } | null;
};

type HostClientOptions = {
  clientId: string;
  clientType: "cli";
  connectTimeoutMs: number;
  reconnect: { enabled: false };
};

async function loadDaemonClient() {
  // Paseo evaluates server bundles with its own require. Load the client from
  // that runtime so the plugin can compile without a local node_modules.
  // Native ESM rehearsals use ordinary package resolution.
  const load = typeof require === "function" ? require : (specifier: string) => import(specifier);
  const api: { createPaseoApi(client: HostClient): PluginHandlerContext["paseo"] } =
    await load("@getpaseo/client");
  const node: { createHostClient(endpoint: string, options: HostClientOptions): HostClient } =
    await load("@getpaseo/client/node");
  return { createPaseoApi: api.createPaseoApi, createHostClient: node.createHostClient };
}

export function durableQueue(version: string | null | undefined) {
  const match = /^(\d+)\.(\d+)\.(\d+)(?:\+.*)?$/u.exec(version ?? "");
  if (!match) return false;
  const [, major, minor, patch] = match.map(Number);
  return major > 0 || minor > 21 || (minor === 21 && patch >= 6);
}

export async function connectLocalDaemon() {
  const env = { ...process.env };
  delete env.PASEO_HOST;
  delete env.PASEO_AGENT_ID;
  const { stdout } = await exec("paseo", ["daemon", "status", "--json"], {
    env, timeout: 4_000, maxBuffer: 256 * 1024, shell: false,
  });
  const result = JSON.parse(stdout) as { listen?: unknown; serverId?: unknown };
  if (typeof result.listen !== "string" || typeof result.serverId !== "string" ||
      !/^(?:127\.0\.0\.1:[0-9]+|\[::1\]:[0-9]+|\/[^\r\n]+)$/u.test(result.listen)) {
    throw new Error("Work Board answers require the local Paseo daemon.");
  }
  const { createPaseoApi, createHostClient } = await loadDaemonClient();
  const client = createHostClient(result.listen, {
    clientId: "work-board-mirror:" + randomUUID(),
    clientType: "cli",
    connectTimeoutMs: 4_000,
    reconnect: { enabled: false },
  });
  try {
    await client.connect();
    const info = client.getLastServerInfoMessage();
    if (info?.serverId !== result.serverId) throw new Error("The local Paseo daemon changed.");
    return { serverId: info.serverId, paseo: createPaseoApi(client), durable: durableQueue(info.version), close: () => client.close() };
  } catch (error) {
    await client.close().catch(() => undefined);
    throw error;
  }
}
