import assert from 'node:assert/strict';
import { test } from 'node:test';
import { normalizeMirrorBundle, readMirrorBundle, renderBundleResource, type BundleMode } from '../src/mirror-bundle.ts';

function file(path: string, text: string, kind = 'file') {
  return { path, kind, data: Buffer.from(text).toString('base64') };
}

function pack(mode: BundleMode, files: ReturnType<typeof file>[], screens = { main: 'index.html' }) {
  return Buffer.from(JSON.stringify({ mode, files, screens }));
}

test('bundle modes keep the local layout and enforce the author script policy', async () => {
  const files = [
    file('index.html', '<link rel="stylesheet" href="screen.css"><main><button onclick="update()">Review</button></main>' +
      '<script src="screen.js"></script><script>update()</script>'),
    file('screen.css', 'main { padding: 1rem }'),
    file('screen.js', 'function update() {}'),
  ];
  for (const mode of ['static', 'interactive'] as const) {
    const { data, hash } = await normalizeMirrorBundle(pack(mode, files), mode);
    const reordered = await normalizeMirrorBundle(pack(mode, files.toReversed()), mode);
    assert.equal(hash, reordered.hash);
    const bundle = readMirrorBundle(data);
    assert.equal(bundle.mode, mode);
    assert.equal(bundle.screens.main, 'index.html');
    const page = renderBundleResource(bundle, 'index.html', path => '/signed/' + path).data.toString();
    assert.match(page, /<button[^>]*>Review<\/button>/);
    assert.match(page, /href="\/signed\/screen.css"/);
    if (mode === 'static') {
      assert.doesNotMatch(page, /script|onclick|update\(\)/);
      assert.throws(() => renderBundleResource(bundle, 'screen.js', String), /not_found/);
    } else {
      assert.match(page, /src="\/signed\/screen.js"/);
      assert.match(page, /<script>update\(\)<\/script>/);
    }
  }
});

test('bundle validation rejects invalid paths, files, references and screen maps', async () => {
  const valid = file('index.html', '<main>Review</main>');
  for (const candidate of [
    file('../layout.css', 'main{}'),
    file('/layout.css', 'main{}'),
    file('assets\\layout.css', 'main{}'),
    file('INDEX.HTML', '<main>Copy</main>'),
    file('assets/picture.png', '', 'symlink'),
    file('assets/layout.css', '', 'hardlink'),
    file('assets/preview.zip', 'unrelated'),
    file('image.png', '<svg></svg>'),
    file('layout.css', '@import "https://assets.example.test/layout.css";'),
    file('layout.css', 'main { background: url(https://assets.example.test/example.png) }'),
    file('extra.html', '<iframe title="Extra" src="screen.html"></iframe>'),
    file('extra.html', '<img src="missing.png">'),
  ]) {
    await assert.rejects(normalizeMirrorBundle(pack('static', [valid, candidate]), 'static'), /invalid_mockup/);
  }
  await assert.rejects(normalizeMirrorBundle(pack('static', [valid], { main: 'missing.html' }), 'static'), /invalid_mockup_bundle/);
  await assert.rejects(normalizeMirrorBundle(pack('static', [valid]), 'interactive'), /invalid_mockup_bundle/);
  await assert.rejects(normalizeMirrorBundle(pack('static', [valid, file('large.js', 'x'.repeat(5 * 1024 * 1024 + 1))]),
    'static'), /invalid_mockup_bundle/);
});

test('static bundle removes navigation markup and javascript attributes', async () => {
  const { data } = await normalizeMirrorBundle(pack('static', [file('index.html',
    '<meta http-equiv="refresh" content="5; url=https://example.test/"><a href="https://example.test/">Reference</a>' +
    '<button onclick="update()">Review</button>')]), 'static');
  const page = renderBundleResource(readMirrorBundle(data), 'index.html', String).data.toString();
  assert.match(page, /<a>Reference<\/a>/);
  assert.doesNotMatch(page, /refresh|https:|onclick/);
});
