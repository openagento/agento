import { afterEach, describe, expect, it, vi } from 'vitest';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { InMemoryTransport } from '@modelcontextprotocol/sdk/inMemory.js';
import { register } from '../../modules/jira/toolbox/jira.js';
import { ConverterRegistry, FileManager } from '../file-manager.js';
import { wrapHandler } from '../adapters/large-result.js';

// Complete 1x1 RGB PNG, including valid chunk checksums and IEND.
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGMQMgkDAAD4AJ3MaiF4AAAAAElFTkSuQmCC', 'base64');
const HOST = 'https://example.atlassian.net';
const directories = [];

function setup({ body = PNG, filename = 'screen.png', mimeType = 'image/png', listed = true, status = 200, key = 'AI-1', size = body.length, server } = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'jira-images-'));
  directories.push(dir);
  const downloadsDir = join(dir, 'downloads');
  mkdirSync(downloadsDir);
  const meta = { id: '900', filename, mimeType, size, content: 'https://untrusted.example/content' };
  const fetchMock = vi.fn(async (url) => {
    if (url === `${HOST}/rest/api/3/issue/AI-1?fields=attachment`) {
      return Response.json({ key, fields: { attachment: listed ? [meta] : [] } });
    }
    if (url === `${HOST}/rest/api/3/attachment/900`) return Response.json(meta);
    if (url === `${HOST}/rest/api/3/attachment/content/900?redirect=false`) {
      if (status === 303) throw new TypeError('fetch failed');
      return new Response(body, { status });
    }
    throw new Error('Unexpected request');
  });
  vi.stubGlobal('fetch', fetchMock);
  const registry = new ConverterRegistry();
  const fm = new FileManager({ converterRegistry: registry, allowedExtensions: new Set(['.png', '.jpg', '.gif', '.webp', '.svg', '.pdf', '.xlsx']), maxFileSize: 10 * 1024 * 1024 });
  const handlers = {};
  register(server ?? { tool(name, desc, schema, handler) { handlers[name] = handler; } }, {
    log: vi.fn(), moduleConfigs: { jira: { jira_host: HOST, jira_user: 'test@example.com', jira_token: 'private-test-token' } },
    isToolEnabled: n => n === 'jira_get_attachment', artifactsDir: dir, downloadsDir, fileManager: fm,
  });
  return { call: (args = {}) => handlers.jira_get_attachment({ issue_key: 'AI-1', attachment_id: '900', ...args }), fetchMock, registry, downloadsDir };
}

afterEach(() => {
  vi.unstubAllGlobals();
  for (const dir of directories.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe('Jira attachment image response', () => {
  it('delivers the JSON metadata and image through the MCP client and result adapter', async () => {
    const server = new McpServer({ name: 'jira-image-test', version: '1.0.0' });
    const client = new Client({ name: 'jira-image-test-client', version: '1.0.0' });
    const originalTool = server.tool.bind(server);
    server.tool = (name, description, schema, handler) => originalTool(name, description, schema,
      wrapHandler(handler, name, 'text', { artifactsDir: tmpdir(), threshold: 10_000 }));
    setup({ server });
    const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair();
    try {
      await Promise.all([server.connect(serverTransport), client.connect(clientTransport)]);
      const result = await client.callTool({ name: 'jira_get_attachment', arguments: { issue_key: 'AI-1', attachment_id: '900' } });
      expect(result.isError).toBeUndefined();
      expect(result.content).toHaveLength(2);
      const out = JSON.parse(result.content[0].text);
      expect(readFileSync(out.localPath)).toEqual(PNG);
      expect(result.content[1]).toEqual({ type: 'image', data: PNG.toString('base64'), mimeType: 'image/png' });
    } finally {
      await client.close();
      await server.close();
    }
  });

  it('keeps JSON paths and adds PNG bytes without fetching the external metadata URL', async () => {
    const { call, fetchMock } = setup();
    const result = await call();
    expect(result.isError).toBeUndefined();
    const out = JSON.parse(result.content[0].text);
    expect(out).toMatchObject({ id: '900', filename: 'screen.png', convertedPath: null, error: null });
    expect(readFileSync(out.localPath)).toEqual(PNG);
    expect(result.content[1]).toEqual({ type: 'image', data: PNG.toString('base64'), mimeType: 'image/png' });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      `${HOST}/rest/api/3/issue/AI-1?fields=attachment`,
      `${HOST}/rest/api/3/attachment/content/900?redirect=false`,
    ]);
    expect(fetchMock.mock.calls[1][1]).toMatchObject({ redirect: 'error', signal: expect.any(AbortSignal) });
    expect(JSON.stringify(result)).not.toMatch(/private-test-token|Basic |untrusted.example/);
  });

  it.each([{ listed: false }, { key: 'AI-2' }])('refuses an attachment outside the issue: %j', async (options) => {
    const { call, fetchMock } = setup(options);
    expect((await call()).isError).toBe(true);
    expect(fetchMock.mock.calls.every(([url]) => url.includes('/issue/'))).toBe(true);
  });

  it('checks membership again even when the image is cached', async () => {
    const { call, fetchMock } = setup();
    const first = await call();
    const second = await call();
    expect(second.content).toEqual(first.content);
    expect(fetchMock.mock.calls.filter(([url]) => url.includes('/content/'))).toHaveLength(1);
    fetchMock.mockResolvedValueOnce(Response.json({ key: 'AI-1', fields: { attachment: [] } }));
    expect((await call()).isError).toBe(true);
  });

  it.each([403, 404, 429])('reports HTTP %s without claiming an image was read', async status => {
    const result = await setup({ status }).call();
    expect(result.isError).toBe(true);
    expect(result.content[0].text).toContain(String(status));
    expect(result.content.some(c => c.type === 'image')).toBe(false);
  });

  it('reports a refused redirect without returning an image', async () => {
    const result = await setup({ status: 303 }).call();
    expect(result.isError).toBe(true);
    expect(result.content).toHaveLength(1);
  });

  it('refuses malformed attachment IDs before any request', async () => {
    const { call, fetchMock } = setup();
    expect((await call({ attachment_id: '../900?x=1' })).isError).toBe(true);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([Buffer.alloc(0), Buffer.from('<html>login</html>'), Buffer.from('<svg></svg>'), Buffer.alloc(5 * 1024 * 1024 + 1)])(
    'reports an unavailable image preview while retaining the downloaded path (%#)', async body => {
      const result = await setup({ body }).call();
      expect(result.content).toHaveLength(1);
      const out = JSON.parse(result.content[0].text);
      expect(out.imageError).toEqual(expect.any(String));
      expect(readFileSync(out.localPath).equals(body)).toBe(true);
    },
  );

  it.each(['pdf', 'xlsx'])('preserves %s conversion and does not add an image', async ext => {
    const { call, registry } = setup({ filename: `doc.${ext}`, mimeType: 'application/octet-stream', body: Buffer.from('document') });
    registry.register({ fromExt: `.${ext}`, toExt: '.txt', convert: async input => {
      writeFileSync(`${input}.txt`, 'converted');
      return `${input}.txt`;
    } });
    const result = await call();
    expect(result.isError).toBeUndefined();
    expect(result.content).toHaveLength(1);
    const out = JSON.parse(result.content[0].text);
    expect(readFileSync(out.convertedPath, 'utf8')).toBe('converted');
    expect(out.error).toBeNull();
  });
});
