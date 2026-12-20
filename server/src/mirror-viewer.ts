import { createHash, createHmac, randomBytes, timingSafeEqual } from 'node:crypto';
import type { FastifyInstance, FastifyReply, FastifyRequest } from 'fastify';
import { signInPage, type Auth } from './auth.ts';
import type { BoardStore } from './database.ts';
import { readMirrorBundle, renderBundleResource, type MirrorBundle } from './mirror-bundle.ts';
import { StoreError } from './store-error.ts';

type Preview = { project: string; source: string; hash: string };
type Authority = Preview & { org: string; person: string; session: string; viewer: string; expires: number };
type Active = Authority & { bundle: MirrorBundle; size: number };
const capability = /^[a-zA-Z0-9_-]{43}$/;
const pathPart = /^[a-zA-Z0-9._/-]{1,512}$/;
const budget = 40 * 1024 * 1024;
const key = () => randomBytes(32).toString('base64url');
const hash = (script: string) => createHash('sha256').update(script).digest('base64');
const js = (value: string) => JSON.stringify(value).replaceAll('<', '\\u003c');
const escape = (value: string) => value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
const namespace = '/mockup-viewer/';

function document(reply: FastifyReply, title: string, markup: string, script: string, csp: string) {
  return reply.type('text/html').header('Content-Security-Policy', csp + `; script-src 'sha256-${hash(script)}'`)
    .send(`<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport"
      content="width=device-width, initial-scale=1"><title>${title}</title><main>${markup}</main><script>${script}</script></html>`);
}

function shellScript(dashboard: string) {
  return `
const dashboard = ${js(dashboard)};
const frame = document.querySelector('iframe');
const screens = document.querySelector('select');
const overlay = document.querySelector('#overlay');
const output = document.querySelector('output');
const layer = document.querySelector('#pins');
const list = document.querySelector('#pin-list');
const pins = new Map();
let opened, moving, cursor = { x: 0.5, y: 0.5 };
function showPins() {
  layer.replaceChildren();
  list.replaceChildren();
  let number = 0;
  for (const [id, pin] of pins) {
    number += 1;
    if (pin.screen === screens.value) {
      const marker = document.createElement('span');
      marker.className = 'pin-marker';
      marker.style.left = 100 * pin.x + '%';
      marker.style.top = 100 * pin.y + '%';
      marker.textContent = number;
      layer.append(marker);
    }
    const row = document.createElement('li');
    row.textContent = 'Pin ' + number + ' on ' + pin.screen + ' ';
    const move = document.createElement('button');
    move.textContent = 'Move pin ' + number;
    move.onclick = () => {
      if (screens.value !== pin.screen) {
        screens.value = pin.screen;
        frame.src = opened.screens[pin.screen];
      }
      showPins();
      place(id, pin);
    };
    const remove = document.createElement('button');
    remove.textContent = 'Remove pin ' + number;
    remove.onclick = () => {
      pins.delete(id);
      showPins();
      parent.postMessage({ removePin: id }, dashboard);
      document.querySelector('#annotate').focus();
    };
    row.append(move, remove);
    list.append(row);
  }
}
function place(id, position = { x: 0.5, y: 0.5 }) {
  moving = id;
  cursor = { x: position.x, y: position.y };
  overlay.hidden = false;
  overlay.focus();
}
window.addEventListener('message', async event => {
  if (event.origin === dashboard && event.source === parent && typeof event.data?.launch === 'string' && !opened) {
    const response = await fetch('/mockup-viewer/redeem', {
      method:'POST', credentials:'omit', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({ launch:event.data.launch }),
    });
    if (!response.ok) { output.textContent = 'This preview has expired. Open it again from the board.'; return; }
    opened = await response.json();
    document.querySelector('#annotate').hidden = event.data.allowPins !== true;
    for (const screen of Object.keys(opened.screens)) screens.add(new Option(screen, screen));
    frame.src = opened.screens[screens.value];
    if (opened.interactive) {
      output.textContent = 'Interactive mock-ups can navigate away and expose mock-up data, your IP address and viewing time.';
    }
  }
  if (event.origin === 'null' && event.source === frame.contentWindow && typeof event.data?.path === 'string') {
    const pin = [...pins.values()].find(pin => pin.nonce === event.data.nonce);
    if (!pin) return;
    parent.postMessage({ pin: { ...pin, path: event.data.path.slice(0,512) } }, dashboard);
  }
});
screens.addEventListener('change', () => {
  if (opened) frame.src = opened.screens[screens.value];
  overlay.hidden = true;
  showPins();
});
document.querySelector('#annotate').addEventListener('click', () => {
  if (!opened) return;
  if (pins.size >= 10) { output.textContent = 'Remove a pin before adding another.'; return; }
  place(crypto.randomUUID());
});
const clamp = value => Math.max(0,Math.min(1,value));
overlay.addEventListener('keydown', event => {
  if (event.key === 'Escape') {
    overlay.hidden = true;
    document.querySelector('#annotate').focus();
    return;
  }
  const steps = { ArrowLeft: [-0.05, 0], ArrowRight: [0.05, 0], ArrowUp: [0, -0.05], ArrowDown: [0, 0.05] };
  const step = steps[event.key];
  if (!step) return;
  event.preventDefault();
  cursor = { x: clamp(cursor.x + step[0]), y: clamp(cursor.y + step[1]) };
  output.textContent = Math.round(cursor.x * 100) + '%, ' + Math.round(cursor.y * 100) + '%. Press Enter to place.';
});
overlay.addEventListener('click', event => {
  const bounds = frame.getBoundingClientRect();
  const x = event.detail ? clamp((event.clientX - bounds.left) / bounds.width) : cursor.x;
  const y = event.detail ? clamp((event.clientY - bounds.top) / bounds.height) : cursor.y;
  const width = Math.round(frame.clientWidth), height = Math.round(frame.clientHeight);
  const pin = { id:moving, x, y, width, height, screen:screens.value, nonce:crypto.randomUUID() };
  pins.set(moving, pin);
  showPins();
  parent.postMessage({ pin }, dashboard);
  frame.contentWindow.postMessage({ lookup:pin }, '*');
  overlay.hidden = true;
  document.querySelector('#annotate').focus();
});
parent.postMessage({ ready:true }, dashboard);
`;
}

function bridge(viewer: string) {
  return `
window.addEventListener('message', event => {
  if (event.origin !== ${js(viewer)} || event.source !== parent || !event.data?.lookup) return;
  const { x, y, nonce } = event.data.lookup;
  if (typeof nonce !== 'string' || typeof x !== 'number' || typeof y !== 'number') return;
  const parts = [];
  let node = document.elementFromPoint(x * innerWidth, y * innerHeight);
  while (node && parts.length < 12) {
    const index = node.parentElement ? Array.from(node.parentElement.children).indexOf(node) + 1 : 1;
    parts.unshift(node.localName + ':nth-child(' + index + ')');
    node = node.parentElement;
  }
  parent.postMessage({ nonce, path:parts.join(' > ').slice(0,512) }, ${js(viewer)});
});
`;
}

export function registerMirrorViewer(app: FastifyInstance, store: BoardStore, auth: Auth) {
  const dashboard = auth.origin.origin;
  const viewOrigin = auth.mockupOrigin ?? auth.origin;
  const viewer = viewOrigin.origin;
  const secret = randomBytes(32);
  const pending = new Map<string, Authority>();
  const active = new Map<string, Active>();
  const signed = (id: string, path: string) => createHmac('sha256', secret).update(JSON.stringify([id, path])).digest('base64url');
  const address = (id: string, path: string) => namespace + 'file/' + id + '/' + signed(id, path) + '/' +
    path.split('/').map(encodeURIComponent).join('/');
  function sweep() {
    const now = Date.now();
    for (const [id, grant] of pending) if (grant.expires <= now) pending.delete(id);
    for (const [id, grant] of active) if (grant.expires <= now) active.delete(id);
  }
  const timer = setInterval(sweep, 30_000).unref();
  app.addHook('onClose', async () => clearInterval(timer));

  function requireViewer(request: FastifyRequest) {
    if (request.host !== viewOrigin.host) throw new StoreError('not_found');
  }

  async function check(grant: Authority) {
    const current = await store.auth.sessionByDigest(grant.session, Date.now());
    if (current?.org !== grant.org || current.id !== grant.person) throw new StoreError('not_found');
    await store.mirrorAssets.published(grant, grant.person, grant.hash);
  }

  app.get<{ Params: Preview }>('/mirrors/:project/:source/preview/:hash', async (request, reply) => {
    const person = await auth.viewer(request);
    if (request.headers['sec-fetch-site'] === 'cross-site') throw new StoreError('not_found');
    if (!person) return reply.code(303).redirect(signInPage(request.url));
    const scope = { org: person.org, ...request.params };
    await store.mirrorAssets.published(scope, person.id, scope.hash);
    sweep();
    if (pending.size >= 128) throw new StoreError('mockup_busy');
    const nonce = key();
    pending.set(nonce, { ...scope, person: person.id, session: person.session, viewer, expires: Date.now() + 60_000 });
    const target = new URL(namespace + 'shell', viewOrigin).href;
    const script = `
const preview = document.querySelector('iframe');
const viewer = ${js(viewer)};
let launched = false;
const pins = new Map();
const field = document.querySelector('#pin');
function writePins() {
  if (field) field.value = JSON.stringify([...pins.values()]);
}
window.addEventListener('message', event => {
  if (event.origin !== viewer || event.source !== preview.contentWindow) return;
  if (event.data?.ready === true && !launched) {
    launched = true;
    preview.contentWindow.postMessage({ launch:${js(nonce)}, allowPins:!!field }, viewer);
  }
  if (typeof event.data?.removePin === 'string') {
    pins.delete(event.data.removePin);
    writePins();
    document.querySelector('output').textContent = 'Pin removed.';
    return;
  }
  if (!event.data?.pin) return;
  const { id, x, y, width, height, screen, path } = event.data.pin;
  if (![x,y].every(value => typeof value === 'number' && value >= 0 && value <= 1) ||
      ![width,height].every(value => Number.isInteger(value) && value > 0 && value <= 8192) ||
      typeof screen !== 'string' || screen.length > 64 ||
      typeof id !== 'string' || !/^[a-f0-9-]{36}$/.test(id) || (!pins.has(id) && pins.size >= 10)) return;
  const pin = { kind:'html', attachment_hash:${js(scope.hash)}, x, y, viewport_width:width, viewport_height:height, screen };
  if (typeof path === 'string' && path.length && path.length <= 512) pin.element_path = path;
  if (!field) return;
  pins.set(id, pin);
  writePins();
  document.querySelector('output').textContent = 'Pin on ' + screen + ' at ' + Math.round(100*x) + '%, ' + Math.round(100*y) + '%.';
});
`;
    const action = '/mirrors/' + encodeURIComponent(scope.project) + '/' + encodeURIComponent(scope.source) + '/answer';
    const deliverable = typeof (request.query as Record<string, unknown>)?.deliverable === 'string'
      ? String((request.query as Record<string, unknown>).deliverable) : '';
    const question = typeof (request.query as Record<string, unknown>)?.question === 'string'
      ? String((request.query as Record<string, unknown>).question) : '';
    const card = await store.mirrorEvents.questionCard(scope, person.id, deliverable, question).catch(error => {
      if (!(error instanceof StoreError)) throw error;
      return null;
    });
    const canComment = !!card?.canGiveInput && card.assets.some(asset => asset.hash === scope.hash);
    reply.header('Referrer-Policy', 'same-origin');
    return document(reply, 'Mock-up preview',
      `<h1>Mock-up preview</h1><iframe title="Mock-up viewer" src="${escape(target)}" width="100%" height="630"></iframe>
      ${canComment ? `<form method="post" action="${action}"><input type="hidden" name="csrf" value="${escape(person.csrf)}">
      <input type="hidden" name="deliverable" value="${escape(deliverable)}">
      <input type="hidden" name="question" value="${escape(question)}">
      <input type="hidden" name="questionVersion" value="${escape(card.version)}">
      <input type="hidden" id="pin" name="feedback_pins"><p><output></output></p>
      <label>Mock-up feedback <textarea name="comment" required maxlength="4000"></textarea></label>
      <button name="send" value="feedback">Send feedback</button></form>` : ''}`, script,
      `default-src 'none'; frame-src ${viewer}; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`);
  });

  app.get(namespace + 'shell', async (request, reply) => {
    requireViewer(request);
    return document(reply, 'Mock-up viewer',
      `<style>.pin-marker{position:absolute;transform:translate(-50%,-50%);border-radius:50%;
        background:#1b4373;color:white;padding:.1em .45em;border:2px solid white}</style>
      <label>Screen <select></select></label> <button id="annotate" hidden aria-describedby="pin-help">Place a pin</button> <output></output>
      <span id="pin-help">Use arrow keys to position a pin, then press Enter.</span>
      <div style="position:relative"><iframe title="Mock-up screen" sandbox="allow-scripts" width="100%" height="540" style="display:block"></iframe>
      <div id="pins" aria-hidden="true" style="position:absolute;inset:0;pointer-events:none"></div>
      <button id="overlay" hidden aria-label="Place pin at preview position"
        style="position:absolute;inset:0;background:transparent;cursor:crosshair"></button></div>
      <ol id="pin-list" aria-label="Pins on this mock-up"></ol>`,
      shellScript(dashboard), `default-src 'none'; style-src 'unsafe-inline'; frame-src 'self'; connect-src 'self';
        form-action 'none'; frame-ancestors ${dashboard}; base-uri 'none'`.replace(/\s+/g, ' '));
  });

  app.post<{ Body: { launch?: unknown } }>(namespace + 'redeem', { bodyLimit: 1024 }, async (request) => {
    requireViewer(request);
    const nonce = request.body?.launch;
    if (request.headers.origin !== viewer || typeof nonce !== 'string' || !capability.test(nonce)) throw new StoreError('not_found');
    sweep();
    const grant = pending.get(nonce);
    if (!grant || grant.viewer !== viewer) throw new StoreError('not_found');
    pending.delete(nonce);
    await check(grant);
    const data = await store.mirrorAssets.read(grant, grant.person, grant.hash);
    if (data.mime !== 'application/vnd.agent-kit.mockup+json') throw new StoreError('not_found');
    if (data.bytes.length + [...active.values()].reduce((sum, state) => sum + state.size, 0) > budget) {
      throw new StoreError('mockup_busy');
    }
    const bundle = readMirrorBundle(data.bytes);
    if (bundle.mode === 'interactive' && !auth.mockupOrigin) throw new StoreError('not_found');
    const id = key();
    active.set(id, { ...grant, expires: Date.now() + 300_000, bundle, size: data.bytes.length });
    return { interactive: bundle.mode === 'interactive',
      screens: Object.fromEntries(Object.entries(bundle.screens).map(([name, path]) => [name, address(id, path)])) };
  });

  app.get<{ Params: { id: string; signature: string; '*': string } }>(namespace + 'file/:id/:signature/*', async (request, reply) => {
    requireViewer(request);
    const { id, signature, '*': path } = request.params;
    if (!capability.test(id) || !capability.test(signature) || !pathPart.test(path) ||
        !timingSafeEqual(Buffer.from(signature), Buffer.from(signed(id, path)))) throw new StoreError('not_found');
    sweep();
    const grant = active.get(id);
    if (!grant || grant.viewer !== viewer) throw new StoreError('not_found');
    await check(grant);
    const resource = renderBundleResource(grant.bundle, path, key => address(id, key));
    if (resource.mime !== 'text/html') {
      if (resource.mime.startsWith('font/')) reply.header('Access-Control-Allow-Origin', 'null');
      return reply.type(resource.mime).send(resource.data);
    }
    const trusted = bridge(viewer);
    const scripts = grant.bundle.mode === 'interactive' ? `'unsafe-inline' ${viewer}${namespace}file/` : `'sha256-${hash(trusted)}'`;
    return reply.type('text/html')
      .header('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), display-capture=(), fullscreen=(), payment=()')
      .header('Content-Security-Policy', [
        "sandbox allow-scripts", "default-src 'none'", "base-uri 'none'", "form-action 'none'",
        "connect-src 'none'", "frame-src 'none'", "worker-src 'none'", "object-src 'none'",
        `frame-ancestors ${dashboard} ${viewer}`, `script-src ${scripts}`,
        `img-src ${viewer}${namespace}file/`, `font-src ${viewer}${namespace}file/`,
        `style-src 'unsafe-inline' ${viewer}${namespace}file/`,
      ].join('; '))
      .send(resource.data.toString('utf8') + `<script>${trusted}</script>`);
  });
}
