import { isIP } from 'node:net';

export function listener(env: NodeJS.ProcessEnv) {
  const mode = env.AGENT_KIT_MODE ?? 'local';
  const packaged = env.AGENT_KIT_PACKAGED === '1';
  const host = env.AGENT_KIT_HOST ?? (mode === 'local' ? '127.0.0.1' : '0.0.0.0');
  const port = Number(env.AGENT_KIT_PORT ?? '8080');
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('invalid_port');
  if (mode === 'local') {
    // Loopback is the direct-run default and the only fixture-without-login binding.
    if (packaged || host !== '127.0.0.1') throw new Error('invalid_local_exposure');
  } else if (mode === 'proxy' || mode === 'cloudron') {
    if (env.AGENT_KIT_AUTH_PROXY !== '1' || !isIP(host)) throw new Error('auth_proxy_required');
    if (mode === 'cloudron' && !env.CLOUDRON_POSTGRESQL_URL) throw new Error('cloudron_database_required');
  } else {
    throw new Error('invalid_mode');
  }
  return { mode, host, port, fixtures: env.AGENT_KIT_FIXTURES === '1' };
}
