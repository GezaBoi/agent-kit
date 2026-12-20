import { readFile } from 'node:fs/promises';
import { isIP } from 'node:net';
import { getDomain } from 'tldts';
import type { Scope } from './database.ts';
import type { ProviderName } from './auth-store.ts';
import type { ClientConfig } from './providers.ts';

export interface LoginConfig {
  origin: URL;
  mockupOrigin?: URL;
  scope: Scope;
  firstProvider: ProviderName;
  firstSubject: string;
  existingOwner?: string;
  oidc?: ClientConfig & { issuer: URL };
  github?: ClientConfig;
  trustProxy: string[];
}

function httpsUrl(value: string | undefined, originOnly: boolean): URL {
  if (!value) throw new Error('https_url_required');
  const url = new URL(value);
  if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash ||
      (originOnly && url.pathname !== '/')) throw new Error('https_url_required');
  return url;
}

function readProxyRanges(value: string | undefined): string[] {
  return (value ?? '').split(',').map(part => part.trim()).filter(Boolean).map(part => {
    const [ip, prefix, extra] = part.split('/');
    const family = isIP(ip);
    if (!family || extra !== undefined ||
        (prefix !== undefined && (!/^\d+$/.test(prefix) || Number(prefix) < 1 ||
          Number(prefix) > (family === 4 ? 32 : 128)))) throw new Error('invalid_proxy_range');
    return part;
  });
}

async function secret(env: NodeJS.ProcessEnv, key: string): Promise<string | undefined> {
  const inline = env[key];
  const file = env[key + '_FILE'];
  if (inline && file) throw new Error('duplicate_secret_source');
  return file ? (await readFile(file, 'utf8')).trim() : inline;
}

export async function configuration(env: NodeJS.ProcessEnv, flags: string[] = []) {
  const mode = flags.includes('--cloudron') ? 'cloudron' : env.AGENT_KIT_MODE ?? 'local';
  const packaged = flags.includes('--packaged') || flags.includes('--cloudron');
  const host = env.AGENT_KIT_HOST ?? (mode === 'local' ? '127.0.0.1' : '0.0.0.0');
  const port = Number(env.AGENT_KIT_PORT ?? '8080');
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('invalid_port');
  if (mode === 'local') {
    if (packaged || host !== '127.0.0.1') throw new Error('invalid_local_exposure');
    return { mode, host, port, fixtures: env.AGENT_KIT_FIXTURES === '1' } as const;
  }
  if ((mode !== 'public' && mode !== 'cloudron') || !isIP(host)) throw new Error('invalid_mode');
  if (env.AGENT_KIT_FIXTURES === '1') throw new Error('public_fixtures_disabled');
  if (mode === 'cloudron' && !env.CLOUDRON_POSTGRESQL_URL) throw new Error('cloudron_database_required');
  const origin = httpsUrl(mode === 'cloudron' ? env.CLOUDRON_APP_ORIGIN : env.AGENT_KIT_PUBLIC_ORIGIN, true);
  const scope = { org: env.AGENT_KIT_ORG ?? 'work-board', project: env.AGENT_KIT_PROJECT ?? 'work-board' };
  const slug = /^[a-z0-9][a-z0-9_-]{0,99}$/;
  if (!slug.test(scope.org) || !slug.test(scope.project)) throw new Error('invalid_scope');
  const firstProvider = env.AGENT_KIT_FIRST_OWNER_PROVIDER;
  const firstSubject = env.AGENT_KIT_FIRST_OWNER_SUBJECT;
  if ((firstProvider !== 'oidc' && firstProvider !== 'github') || !firstSubject?.trim() || firstSubject.length > 255 ||
      (firstProvider === 'github' && !/^[1-9]\d*$/.test(firstSubject))) throw new Error('first_owner_required');
  const existingOwner = env.AGENT_KIT_EXISTING_OWNER_ID || undefined;
  if (existingOwner !== undefined && (!existingOwner.trim() || existingOwner.length > 255)) {
    throw new Error('invalid_existing_owner');
  }
  const login: LoginConfig = {
    origin, scope, firstProvider, firstSubject, existingOwner, trustProxy: readProxyRanges(env.AGENT_KIT_TRUST_PROXY),
  };
  if (env.AGENT_KIT_MOCKUP_ORIGIN) {
    const viewer = httpsUrl(env.AGENT_KIT_MOCKUP_ORIGIN, true);
    const site = (url: URL) => getDomain(url.hostname, { allowPrivateDomains: true });
    if (!site(viewer) || !site(origin) || site(viewer) === site(origin)) throw new Error('mockup_origin_must_use_a_separate_site');
    login.mockupOrigin = viewer;
  }
  const prefix = mode === 'cloudron' ? 'CLOUDRON_OIDC_' : 'AGENT_KIT_OIDC_';
  const issuer = env[prefix + 'ISSUER'];
  const oidcId = env[prefix + 'CLIENT_ID'];
  const oidcSecret = await secret(env, prefix + 'CLIENT_SECRET');
  if (issuer || oidcId || oidcSecret || mode === 'cloudron') {
    if (!oidcId || !oidcSecret) throw new Error('oidc_configuration_required');
    login.oidc = { issuer: httpsUrl(issuer, false), id: oidcId, secret: oidcSecret };
  }
  const githubId = env.AGENT_KIT_GITHUB_CLIENT_ID;
  const githubSecret = await secret(env, 'AGENT_KIT_GITHUB_CLIENT_SECRET');
  if (githubId || githubSecret) {
    if (!githubId || !githubSecret) throw new Error('github_configuration_required');
    login.github = { id: githubId, secret: githubSecret };
  }
  if (!login[firstProvider]) throw new Error('login_provider_required');
  return { mode, host, port, fixtures: false, login } as const;
}
