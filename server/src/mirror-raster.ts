import { createHash } from 'node:crypto';
import sharp from 'sharp';
import { StoreError } from './store-error.ts';

export const mirrorRasterLimit = 8 * 1024 * 1024;
const pixelLimit = 16_000_000;
const pngSignature = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);

function isPng(input: Buffer) {
  let offset = pngSignature.length;
  while (offset + 12 <= input.length) {
    const length = input.readUInt32BE(offset);
    const kind = input.toString('latin1', offset + 4, offset + 8);
    offset += length + 12;
    if (offset > input.length || ['acTL', 'fcTL', 'fdAT'].includes(kind)) return false;
    if (kind === 'IEND') return length === 0 && offset === input.length;
  }
  return false;
}

function isJpeg(input: Buffer) {
  let offset = 2;
  let inScan = false;
  while (offset < input.length) {
    if (inScan) offset = input.indexOf(0xff, offset);
    if (offset < 0 || input[offset] !== 0xff) return false;
    while (input[offset] === 0xff) offset++;
    const marker = input[offset++];
    if (inScan && (marker === 0 || (marker >= 0xd0 && marker <= 0xd7))) continue;
    if (marker === 0xd9) return offset === input.length;
    if (offset + 2 > input.length || marker === 0xd8) return false;
    const length = input.readUInt16BE(offset);
    if (length < 2) return false;
    offset += length;
    inScan = marker === 0xda;
  }
  return false;
}

function isWebp(input: Buffer) {
  if (input.readUInt32LE(4) !== input.length - 8) return false;
  let offset = 12;
  while (offset + 8 <= input.length) {
    const kind = input.toString('latin1', offset, offset + 4);
    if (kind === 'ANIM' || kind === 'ANMF') return false;
    const length = input.readUInt32LE(offset + 4);
    offset += 8 + length + (length % 2);
  }
  return offset === input.length;
}

function inputFormat(input: Buffer) {
  if (input.subarray(0, 8).equals(pngSignature)) return isPng(input) ? 'png' : undefined;
  if (input[0] === 0xff && input[1] === 0xd8) return isJpeg(input) ? 'jpeg' : undefined;
  if (input.length >= 12 && input.toString('latin1', 0, 4) === 'RIFF' && input.toString('latin1', 8, 12) === 'WEBP') {
    return isWebp(input) ? 'webp' : undefined;
  }
}

export async function normalizeMirrorRaster(input: Buffer, contentType: string) {
  if (input.length > mirrorRasterLimit) throw new StoreError('mockup_size_limit');
  const format = inputFormat(input);
  if (!format || contentType !== 'image/' + format) throw new StoreError('invalid_mockup_raster');
  let data: Buffer;
  try {
    const image = sharp(input, { failOn: 'warning', limitInputPixels: pixelLimit });
    const info = await image.metadata();
    if (info.format !== format || (info.pages ?? 1) !== 1 || info.width * info.height > pixelLimit) {
      throw new StoreError('invalid_mockup_raster');
    }
    data = await image.autoOrient().webp({ lossless: true }).toBuffer();
  } catch {
    throw new StoreError('invalid_mockup_raster');
  }
  if (data.length > mirrorRasterLimit) throw new StoreError('mockup_size_limit');
  return { data, contentType: 'image/webp', hash: createHash('sha256').update(data).digest('hex') };
}
