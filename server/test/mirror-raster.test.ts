import assert from 'node:assert/strict';
import { test } from 'node:test';
import sharp from 'sharp';
import { mirrorRasterLimit, normalizeMirrorRaster } from '../src/mirror-raster.ts';

test('mock-up raster normalization accepts verified PNG, JPEG and WebP and strips metadata', async () => {
  for (const format of ['png', 'jpeg', 'webp'] as const) {
    const original = await sharp({ create: { width: 30, height: 20, channels: 3, background: '#456789' } })
      .withMetadata({ orientation: 6 }).toFormat(format).toBuffer();
    const normalized = await normalizeMirrorRaster(original, 'image/' + format);
    const metadata = await sharp(normalized.data).metadata();
    assert.equal(normalized.contentType, 'image/webp');
    assert.deepEqual([metadata.width, metadata.height], [20, 30]);
    assert.equal(metadata.exif, undefined);
    assert.equal(metadata.icc, undefined);
    assert.equal(normalized.hash, (await normalizeMirrorRaster(original, 'image/' + format)).hash);
    await assert.rejects(normalizeMirrorRaster(original, 'image/svg+xml'), /invalid_mockup_raster/);
    await assert.rejects(normalizeMirrorRaster(Buffer.concat([original, Buffer.from('unexpected')]), 'image/' + format),
      /invalid_mockup_raster/);
  }
});

test('mock-up raster rejects spoofed, malformed and oversized inputs', async () => {
  await assert.rejects(normalizeMirrorRaster(Buffer.from('<svg></svg>'), 'image/png'), /invalid_mockup_raster/);
  await assert.rejects(normalizeMirrorRaster(Buffer.alloc(mirrorRasterLimit + 1), 'image/png'), /mockup_size_limit/);
  const tooManyPixels = await sharp({ create: { width: 4001, height: 4000, channels: 3, background: '#fff' } })
    .png().toBuffer();
  await assert.rejects(normalizeMirrorRaster(tooManyPixels, 'image/png'), /invalid_mockup_raster/);
});
