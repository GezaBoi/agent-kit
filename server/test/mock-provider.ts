import { createHash, generateKeyPairSync, randomUUID, sign } from 'node:crypto';
import { createServer } from 'node:http';
import type { IncomingMessage, ServerResponse } from 'node:http';
import { createServer as createTLS } from 'node:https';
import { readFileSync } from 'node:fs';
const digest = (value: string) => createHash('sha256').update(value).digest('base64url');

interface Pending {
  subject: string;
  challenge: string;
  nonce: string;
  callback: string;
  client: string;
  wrongSignature: boolean;
}
const pair = generateKeyPairSync('rsa', { modulusLength: 2048 });
const jwk = { ...pair.publicKey.export({ format: 'jwk' }), kid: 'mock-key', alg: 'RS256', use: 'sig' };

export function mockHandler(issuer: () => string) {
  const codes = new Map<string, Pending>();
  const tokens = new Map<string, string>();
  return async (request: IncomingMessage, response: ServerResponse) => {
    const url = new URL(request.url ?? '/', issuer());
    function json(body: unknown, status = 200) {
      response.writeHead(status, { 'content-type': 'application/json' }).end(JSON.stringify(body));
    }
    function jwt(pending: Pending) {
      const now = Math.floor(Date.now() / 1000);
      const encoded = [
        { alg: 'RS256', kid: 'mock-key' },
        { iss: issuer(), sub: pending.subject, aud: pending.client, nonce: pending.nonce, iat: now, exp: now + 120 },
      ].map(value => Buffer.from(JSON.stringify(value)).toString('base64url')).join('.');
      return encoded + '.' + sign('sha256', Buffer.from(encoded), pair.privateKey).toString('base64url').replace(/^./, first => pending.wrongSignature ? (first === 'A' ? 'B' : 'A') : first);
    }
    if (url.pathname === '/.well-known/openid-configuration') {
      return json({
        issuer: issuer(), authorization_endpoint: issuer() + '/authorize', token_endpoint: issuer() + '/token',
        jwks_uri: issuer() + '/keys', response_types_supported: ['code'], subject_types_supported: ['public'],
        id_token_signing_alg_values_supported: ['RS256'], code_challenge_methods_supported: ['S256'],
        token_endpoint_auth_methods_supported: ['client_secret_post'],
      });
    }
    if (url.pathname === '/keys') return json({ keys: [jwk] });
    if (url.pathname === '/authorize' || url.pathname === '/github/authorize') {
      const code = randomUUID();
      const p = url.searchParams;
      const callback = p.get('redirect_uri')!;
      codes.set(code, {
        subject: p.get('mock_subject') ?? 'fixture-owner',
        nonce: p.has('mock_wrong_nonce') ? 'wrong-nonce' : p.get('nonce') ?? '',
        wrongSignature: p.has('mock_wrong_signature'),
        challenge: p.get('code_challenge') ?? '', callback, client: p.get('client_id') ?? '',
      });
      const redir = new URL(callback);
      redir.searchParams.set('code', code);
      redir.searchParams.set('state', p.get('state') ?? '');
      response.writeHead(302, { location: redir.href }).end();
      return;
    }
    if (url.pathname === '/token' || url.pathname === '/github/token') {
      let body = '';
      for await (const chunk of request) body += chunk;
      const form = new URLSearchParams(body);
      const code = form.get('code') ?? '';
      const pending = codes.get(code);
      codes.delete(code);
      if (!pending || digest(form.get('code_verifier') ?? '') !== pending.challenge ||
          form.get('redirect_uri') !== pending.callback || form.get('client_id') !== pending.client ||
          form.get('client_secret') !== 'fixture-client-secret') return json({ error: 'invalid_grant' }, 400);
      const token = randomUUID();
      tokens.set(token, pending.subject);
      return json({
        access_token: token, token_type: 'Bearer',
        ...(url.pathname === '/token' ? { id_token: jwt(pending) } : {}),
      });
    }
    if (url.pathname === '/github/user') {
      const subject = tokens.get(request.headers.authorization?.slice(7) ?? '');
      if (!subject) return json({ error: 'unknown_token' }, 401);
      return json({ id: Number(subject), email: 'fixture@example.test' });
    }
    return json({}, 404);
  };
}

export async function startMock() {
  let origin = '';
  const provider = createServer(mockHandler(() => origin));
  await new Promise<void>(resolve => provider.listen(0, '127.0.0.1', resolve));
  const address = provider.address();
  if (!address || typeof address === 'string') throw new Error('test server unavailable');
  origin = 'http://127.0.0.1:' + address.port;
  return { origin, close: () => new Promise<void>((resolve, reject) => provider.close(error => error ? reject(error) : resolve())) };
}

if (process.argv.includes('--container')) {
  const tls = createTLS({ key: readFileSync('/tls/key.pem'), cert: readFileSync('/tls/cert.pem') },
    mockHandler(() => 'https://mock-oidc:8443'));
  tls.listen(8443, '0.0.0.0');
}
