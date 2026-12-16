import { afterEach, describe, expect, it, vi } from 'vitest';
import { mkdtempSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { ConverterRegistry, FileManager } from '../file-manager.js';

const dirs = [];
function manager(maxFileSize = 1000) {
  const dir = mkdtempSync(join(tmpdir(), 'fm-image-'));
  dirs.push(dir);
  const fm = new FileManager({ converterRegistry: new ConverterRegistry(), allowedExtensions: new Set(['.png', '.txt']), maxFileSize });
  return { dir, download: options => fm.download('https://example.com/content', 'file.png', { dir, ...options }) };
}
afterEach(() => {
  vi.unstubAllGlobals();
  for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe('FileManager bounded bodies and image content', () => {
  it('cancels a stream that exceeds the real byte limit despite small metadata', async () => {
    const cancel = vi.fn();
    const body = new globalThis.ReadableStream({ start(c) { c.enqueue(new Uint8Array(8)); c.enqueue(new Uint8Array(8)); }, cancel });
    vi.stubGlobal('fetch', vi.fn(async () => new Response(body)));
    const { download, dir } = manager(10);
    expect(await download({ maxSize: 1 })).toMatchObject({ skipped: true, skipReason: expect.stringMatching(/too large/) });
    expect(cancel).toHaveBeenCalledOnce();
    expect(readdirSync(dir)).toEqual([]);
  });

  it.each([
    ['image/jpeg', 'ffd8ffe000104a46494600010100000100010000ffd9'],
    ['image/gif', '47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b'],
    ['image/webp', '5249464616000000574542505650384c090000002f00000000071011fd0f00'],
  ])('uses the %s byte signature instead of the filename', async (mimeType, hex) => {
    const bytes = Buffer.from(hex, 'hex');
    vi.stubGlobal('fetch', vi.fn(async () => new Response(bytes)));
    const { download } = manager();
    expect((await download({ includeImage: true })).image).toEqual({ type: 'image', data: bytes.toString('base64'), mimeType });
  });

  it('does not attach image bytes unless requested by the caller', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(Buffer.from('GIF89a0000'))));
    const { download } = manager();
    expect((await download()).image).toBeUndefined();
  });
});
