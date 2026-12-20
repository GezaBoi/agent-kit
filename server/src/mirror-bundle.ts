import { createHash } from 'node:crypto';
import { posix } from 'node:path';
import { parse as parseCss, generate as generateCss, walk as walkCss } from 'css-tree';
import { parse, serialize, type DefaultTreeAdapterTypes } from 'parse5';
import { normalizeMirrorRaster } from './mirror-raster.ts';
import { StoreError } from './store-error.ts';

type Element = DefaultTreeAdapterTypes.Element;
type Parent = DefaultTreeAdapterTypes.ParentNode;
export type BundleMode = 'static' | 'interactive';
type Resource = { mime: string; data: Buffer };
export type MirrorBundle = { mode: BundleMode; screens: Record<string, string>; files: Map<string, Resource> };

const fileLimit = 5 * 1024 * 1024;
const bundleLimit = 40 * 1024 * 1024;
export const encodedBundleLimit = 56 * 1024 * 1024;
const utf8 = new TextDecoder('utf-8', { fatal: true });
const filename = /^[a-zA-Z0-9._-]{1,128}$/;
const screenName = /^[a-zA-Z0-9_-]{1,64}$/;
const mimes = new Map([
  ['.html', 'text/html'], ['.css', 'text/css'], ['.js', 'text/javascript'], ['.mjs', 'text/javascript'],
  ['.png', 'image/png'], ['.jpg', 'image/jpeg'], ['.jpeg', 'image/jpeg'], ['.webp', 'image/webp'],
  ['.woff', 'font/woff'], ['.woff2', 'font/woff2'],
]);

const safeTags = new Set((
  'html head body title meta style link ' +
  'div span main section article aside footer header nav p h1 h2 h3 h4 h5 h6 ' +
  'ol ul li dl dt dd figure figcaption picture img hr br strong em b i u s small sup sub pre code blockquote mark ' +
  'table caption colgroup col thead tbody tfoot tr th td a button label input select option textarea details summary progress'
).split(' '));
const safeAttrs = new Set((
  'class id title lang dir role hidden tabindex alt width height loading decoding disabled checked selected type ' +
  'value name placeholder min max step rows cols colspan rowspan scope for open multiple size charset content'
).split(' '));
const safeAtRules = new Set(['charset', 'font-face', 'media', 'supports', 'keyframes', '-webkit-keyframes', 'layer', 'container']);

function invalid(): never {
  throw new StoreError('invalid_mockup_bundle');
}

function pathName(value: unknown): value is string {
  if (typeof value !== 'string' || value.length > 512) return false;
  const parts = value.split('/');
  return parts.length <= 8 && parts.every(part => filename.test(part) && part !== '.' && part !== '..');
}

function resolveResource(bundle: MirrorBundle, current: string, value: string, mime: string, href: (path: string) => string) {
  if (!pathName(value)) invalid();
  const path = posix.join(posix.dirname(current), value);
  const target = bundle.files.get(path);
  if (!target || (!target.mime.startsWith(mime) && mime !== '*')) invalid();
  return href(path);
}

function css(bundle: MirrorBundle, path: string, input: string, href: (path: string) => string, inline = false) {
  const tree = parseCss(input, { context: inline ? 'declarationList' : 'stylesheet',
    parseCustomProperty: true, onParseError: invalid });
  walkCss(tree, node => {
    if (node.type === 'Raw' || (node.type === 'Atrule' && !safeAtRules.has(node.name.toLowerCase())) ||
        (node.type === 'Function' && ['image-set', '-webkit-image-set', 'src'].includes(node.name.toLowerCase()))) invalid();
    if (node.type === 'Url') {
      const target = resolveResource(bundle, path, node.value, '*', href);
      if (!/^[a-zA-Z0-9./_?&=%:-]+$/.test(target)) invalid();
      node.value = target;
    }
  });
  return generateCss(tree);
}

function html(bundle: MirrorBundle, path: string, input: string, href: (path: string) => string) {
  const document = parse(input, { scriptingEnabled: false });
  const pending: Parent[] = [document];
  while (pending.length) {
    const parent = pending.pop()!;
    parent.childNodes = parent.childNodes.filter(child => {
      if (child.nodeName === '#comment') return false;
      if (!('tagName' in child)) return true;
      const element = child as Element;
      const tag = element.tagName;
      if (element.namespaceURI !== 'http://www.w3.org/1999/xhtml') invalid();
      if (tag === 'script' && bundle.mode === 'static') return false;
      if (!safeTags.has(tag) && tag !== 'script') invalid();
      if (tag === 'meta' && !element.attrs.some(attr => attr.name === 'charset')) return false;
      if (tag === 'link' && !element.attrs.some(attr => attr.name === 'rel' && attr.value === 'stylesheet')) invalid();
      element.attrs = element.attrs.flatMap(attr => {
        const { name, value } = attr;
        if (attr.namespace) invalid();
        if (name === 'style') return [{ ...attr, value: css(bundle, path, value, href, true) }];
        if (tag === 'img' && name === 'src') return [{ ...attr, value: resolveResource(bundle, path, value, 'image/', href) }];
        if (tag === 'link' && name === 'href') return [{ ...attr, value: resolveResource(bundle, path, value, 'text/css', href) }];
        if (tag === 'script' && name === 'src') return [{ ...attr, value: resolveResource(bundle, path, value, 'text/javascript', href) }];
        if (tag === 'link' && name === 'rel') return [attr];
        if (tag === 'a' && name === 'href' && /^#[a-zA-Z0-9_-]+$/.test(value)) return [attr];
        if (safeAttrs.has(name) || /^(?:data|aria)-[a-z0-9_-]+$/.test(name)) return [attr];
        if (bundle.mode === 'interactive' && /^on[a-z]+$/.test(name)) return [attr];
        return [];
      });
      if (tag === 'style') {
        for (const child of element.childNodes) {
          if ('value' in child) child.value = css(bundle, path, child.value, href).replaceAll('<', '\\3c ');
        }
      }
      pending.push(element);
      return true;
    });
  }
  return serialize(document);
}

export function renderBundleResource(bundle: MirrorBundle, path: string, href: (path: string) => string): Resource {
  const file = bundle.files.get(path);
  if (!file) throw new StoreError('not_found');
  if (file.mime === 'text/html') return { mime: file.mime, data: Buffer.from(html(bundle, path, utf8.decode(file.data), href)) };
  if (file.mime === 'text/css') return { mime: file.mime, data: Buffer.from(css(bundle, path, utf8.decode(file.data), href)) };
  if (file.mime === 'text/javascript' && bundle.mode === 'static') throw new StoreError('not_found');
  return file;
}

export async function normalizeMirrorBundle(input: Buffer, mode: BundleMode) {
  if (input.length > encodedBundleLimit) throw new StoreError('mockup_size_limit');
  let manifest: unknown;
  try { manifest = JSON.parse(utf8.decode(input)); } catch { invalid(); }
  if (!manifest || typeof manifest !== 'object') invalid();
  const { files, screens } = manifest as Record<string, unknown>;
  if ((manifest as Record<string, unknown>).mode !== mode) invalid();
  if (!Array.isArray(files) || !files.length || files.length > 200 ||
      !screens || typeof screens !== 'object' || Array.isArray(screens)) invalid();
  const bundle: MirrorBundle = { mode, files: new Map(), screens: Object.create(null) as Record<string, string> };
  const paths = new Set<string>();
  let size = 0;
  for (const file of files) {
    if (!file || typeof file !== 'object') invalid();
    const { path, kind, data } = file as Record<string, unknown>;
    if (kind !== 'file' || !pathName(path) || typeof data !== 'string' || data.length > Math.ceil(fileLimit / 3) * 4 ||
        paths.has(path.toLowerCase())) invalid();
    const mime = mimes.get(posix.extname(path).toLowerCase());
    if (!mime) invalid();
    paths.add(path.toLowerCase());
    const bytes = Buffer.from(data, 'base64');
    if (bytes.toString('base64') !== data || bytes.length > fileLimit) invalid();
    size += bytes.length;
    if (size > bundleLimit) throw new StoreError('mockup_size_limit');
    if (mime === 'text/javascript' && mode === 'static') continue;
    if (mime.startsWith('image/')) {
      const image = await normalizeMirrorRaster(bytes, mime);
      bundle.files.set(path, { mime: image.contentType, data: image.data });
    } else {
      if (mime.startsWith('font/')) {
        const magic = mime === 'font/woff' ? 'wOFF' : 'wOF2';
        if (bytes.length < 48 || bytes.toString('latin1', 0, 4) !== magic || bytes.readUInt32BE(8) !== bytes.length ||
            bytes.readUInt32BE(16) > fileLimit) invalid();
      } else {
        try { utf8.decode(bytes); } catch { invalid(); }
      }
      bundle.files.set(path, { mime, data: bytes });
    }
  }
  const named = Object.entries(screens);
  if (!named.length || named.length > 30) invalid();
  for (const [name, path] of named) {
    if (!screenName.test(name) || !pathName(path) || bundle.files.get(path)?.mime !== 'text/html') invalid();
    bundle.screens[name] = path;
  }
  for (const path of bundle.files.keys()) renderBundleResource(bundle, path, key => '/' + key);
  const data = Buffer.from(JSON.stringify({
    mode, screens: Object.fromEntries(Object.entries(bundle.screens).sort()),
    files: [...bundle.files].sort(([a], [b]) => a.localeCompare(b, 'en')).map(([path, file]) =>
      [path, file.mime, file.data.toString('base64')]),
  }));
  if (data.length > encodedBundleLimit) throw new StoreError('mockup_size_limit');
  return { data, contentType: 'application/vnd.agent-kit.mockup+json', hash: createHash('sha256').update(data).digest('hex') };
}

export function readMirrorBundle(data: Buffer): MirrorBundle {
  const stored = JSON.parse(utf8.decode(data)) as {
    mode: BundleMode; screens: Record<string, string>; files: [string, string, string][];
  };
  return { mode: stored.mode, screens: stored.screens,
    files: new Map(stored.files.map(([path, mime, bytes]) => [path, { mime, data: Buffer.from(bytes, 'base64') }])) };
}
