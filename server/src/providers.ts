import * as oidc from 'openid-client';
import { digest } from './auth-store.ts';
import type { Challenge, ProviderName, VerifiedIdentity } from './auth-store.ts';

interface LoginStart {
  state: string;
  nonce: string;
  verifier: string;
}

export interface Provider {
  name: ProviderName;
  instance: string;
  authorize(start: LoginStart, callback: URL): URL;
  verify(response: URL, callback: URL, challenge: Challenge, state: string): Promise<VerifiedIdentity>;
}

export interface ClientConfig {
  id: string;
  secret: string;
}

export async function oidcProvider(issuer: URL, client: ClientConfig, allowMockHttp = false): Promise<Provider> {
  const config = await oidc.discovery(issuer, client.id, client.secret, undefined, {
    execute: [
      oidc.enableNonRepudiationChecks,
      ...(allowMockHttp ? [oidc.allowInsecureRequests] : []),
    ],
    timeout: 10,
  });
  const instance = config.serverMetadata().issuer;
  return {
    name: 'oidc', instance,
    authorize(start, callback) {
      return oidc.buildAuthorizationUrl(config, {
        scope: 'openid', response_type: 'code', redirect_uri: callback.href,
        state: start.state, nonce: start.nonce, code_challenge: digest(start.verifier), code_challenge_method: 'S256',
      });
    },
    async verify(response, _callback, challenge, state) {
      const tokens = await oidc.authorizationCodeGrant(config, response, {
        pkceCodeVerifier: challenge.verifier, expectedState: state, expectedNonce: challenge.nonce,
      });
      const subject = tokens.claims()?.sub;
      if (!subject || subject.length > 255) throw new Error('invalid_subject');
      return { provider: 'oidc', instance, subject };
    },
  };
}

const githubEndpoints = {
  authorize: 'https://github.com/login/oauth/authorize',
  exchange: 'https://github.com/login/oauth/access_token',
  profile: 'https://api.github.com/user',
};

export function githubProvider(client: ClientConfig, endpoints = githubEndpoints): Provider {
  const instance = 'https://github.com';
  return {
    name: 'github', instance,
    authorize(start, callback) {
      const url = new URL(endpoints.authorize);
      url.search = new URLSearchParams({
        client_id: client.id, redirect_uri: callback.href, state: start.state, allow_signup: 'false',
        code_challenge: digest(start.verifier), code_challenge_method: 'S256',
      }).toString();
      return url;
    },
    async verify(response, callback, challenge, state) {
      const code = response.searchParams.get('code');
      if (!code || response.searchParams.get('state') !== state) throw new Error('invalid_callback');
      const exchange = await fetch(endpoints.exchange, {
        method: 'POST', redirect: 'error', signal: AbortSignal.timeout(10000),
        headers: { accept: 'application/json' },
        body: new URLSearchParams({
          client_id: client.id, client_secret: client.secret, code, redirect_uri: callback.href,
          code_verifier: challenge.verifier,
        }),
      });
      if (!exchange.ok) throw new Error('exchange_failed');
      const { access_token: token } = await exchange.json() as { access_token?: unknown };
      if (typeof token !== 'string' || !token) throw new Error('exchange_failed');
      const profile = await fetch(endpoints.profile, {
        redirect: 'error', signal: AbortSignal.timeout(10000),
        headers: { accept: 'application/vnd.github+json', authorization: 'Bearer ' + token, 'user-agent': 'agent-kit-work-board' },
      });
      if (!profile.ok) throw new Error('profile_failed');
      const { id } = await profile.json() as { id?: number };
      if (typeof id !== 'number' || !Number.isSafeInteger(id) || id < 1) throw new Error('invalid_subject');
      return { provider: 'github', instance, subject: String(id) };
    },
  };
}
