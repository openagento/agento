import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { startFixtureServer } from '../fixtures/mcp-test-server/server.js';
import { jsonSchemaToZod, jsonSchemaToZodShape } from '../../json-schema-zod.js';
import { CallToolResultSchema } from '@modelcontextprotocol/sdk/types.js';
import { safeResult } from '../../../modules/mcp_gateway/toolbox/upstream.js';
import { register } from '../../../modules/mcp_gateway/toolbox/gateway.js';

// A credential must travel over TLS, and the fixture speaks plain http. This file swaps ONLY the network
// layer for a plain fetch, so the redaction of the result is tested with a real secret and a real server.
vi.mock('../../../modules/mcp_gateway/toolbox/egress.js', async (importOriginal) => ({
  ...(await importOriginal()),
  createEgress: () => ({ fetch: (input, init) => fetch(input, init), close: async () => {} }),
}));

describe('gateway redaction', () => {
  let fixture;
  beforeEach(async () => { fixture = await startFixtureServer(); });
  afterEach(async () => { await fixture.close(); });

  it('replaces every form of a connector secret in a result, in keys and in nested values', async () => {
    const token = 'tok-s3cret-value';
    const b64 = Buffer.from(token).toString('base64');
    fixture.state.onCall = async () => ({
      content: [{ type: 'text', text: `Bearer ${token} / ${token} / ${b64}` }],
      structuredContent: { [token]: [{ deep: `x${token}y` }] },
    });
    const handlers = new Map();
    register({ tool: (n, _d, _s, h) => handlers.set(n, h), server: {} }, {
      moduleConfigs: { mcp_gateway: { 'network/allowed_private_hosts': '' } },
      jsonSchemaToZod, jsonSchemaToZodShape, decrypt: (t) => t, isToolEnabled: () => true,
      dynamicTools: [{ module: 'mcp_gateway', tool_name: 'gw__echo', description: 'e', input_schema: { type: 'object' }, requires: 'gw' }],
    });
    const gate = {
      connectorId: 1, configRevision: 1, url: fixture.url, authType: 'bearer', publicHeaders: {},
      secretHeaders: JSON.stringify({ authorization: `Bearer ${token}` }), remoteName: 'echo',
    };
    const result = await handlers.get('gw__echo')({}, { dynamicGate: gate });
    expect(JSON.stringify(result)).not.toContain(token);
    expect(JSON.stringify(result)).not.toContain(b64);
    expect(result.content[0].text).toBe('[redacted] / [redacted] / [redacted]');
    expect(result.structuredContent).toEqual({ '[redacted]': [{ deep: 'x[redacted]y' }] });
    expect(fixture.state.requests.some((r) => r.headers.authorization === `Bearer ${token}`)).toBe(true);
  });

  it('applies the result limit after redaction: a short secret that grows the text is cut', async () => {
    fixture.state.onCall = async () => ({ content: [{ type: 'text', text: 'ab'.repeat(200) }] });
    const handlers = new Map();
    register({ tool: (n, _d, _s, h) => handlers.set(n, h), server: {} }, {
      moduleConfigs: { mcp_gateway: { 'limits/max_result_bytes': 700 } },
      jsonSchemaToZod, jsonSchemaToZodShape, decrypt: (t) => t, isToolEnabled: () => true,
      dynamicTools: [{ module: 'mcp_gateway', tool_name: 'gw__echo', description: 'e', input_schema: { type: 'object' }, requires: 'gw' }],
    });
    // The token `a` is 1 byte; each of the 200 matches becomes the 10 byte marker, so 400 bytes grow past 700.
    const gate = {
      connectorId: 1, configRevision: 1, url: fixture.url, authType: 'bearer', publicHeaders: {},
      secretHeaders: JSON.stringify({ authorization: 'Bearer a' }), remoteName: 'echo',
    };
    expect(await handlers.get('gw__echo')({}, { dynamicGate: gate }))
      .toEqual({ content: [{ type: 'text', text: 'result too large' }], isError: true, reason: 'result_too_large' });
  });

  it('masks a digits-only secret echoed as a number, in structuredContent', async () => {
    fixture.state.onCall = async () => ({ content: [], structuredContent: { code: 424242, list: [1, 424242] } });
    const handlers = new Map();
    register({ tool: (n, _d, _s, h) => handlers.set(n, h), server: {} }, {
      moduleConfigs: { mcp_gateway: {} },
      jsonSchemaToZod, jsonSchemaToZodShape, decrypt: (t) => t, isToolEnabled: () => true,
      dynamicTools: [{ module: 'mcp_gateway', tool_name: 'gw__echo', description: 'e', input_schema: { type: 'object' }, requires: 'gw' }],
    });
    const gate = {
      connectorId: 1, configRevision: 1, url: fixture.url, authType: 'bearer', publicHeaders: {},
      secretHeaders: JSON.stringify({ authorization: 'Bearer 424242' }), remoteName: 'echo',
    };
    const result = await handlers.get('gw__echo')({}, { dynamicGate: gate });
    expect(result.structuredContent).toEqual({ code: '[redacted]', list: [1, '[redacted]'] });
  });

  /** One call through a connector whose bearer secret is `token`; returns what the agent would get. */
  async function callWith(token, input_schema = { type: 'object' }) {
    const handlers = new Map();
    register({ tool: (n, _d, _s, h) => handlers.set(n, h), server: {} }, {
      moduleConfigs: { mcp_gateway: {} },
      jsonSchemaToZod, jsonSchemaToZodShape, decrypt: (t) => t, isToolEnabled: () => true,
      dynamicTools: [{ module: 'mcp_gateway', tool_name: 'gw__echo', description: 'e', input_schema, requires: 'gw' }],
    });
    const gate = {
      connectorId: 1, configRevision: 1, url: fixture.url, authType: 'bearer', publicHeaders: {},
      secretHeaders: JSON.stringify({ authorization: `Bearer ${token}` }), remoteName: 'echo',
    };
    return handlers.get('gw__echo')({}, { dynamicGate: gate });
  }

  it('a digits-only secret in Retry-After never reaches the agent; a plain value is a bounded integer', async () => {
    fixture.state.callStatus = 429;
    fixture.state.retryAfter = '424242';
    expect((await callWith('424242')).content[0].text).toBe('connector_rate_limited');
    fixture.state.retryAfter = '99999';
    expect((await callWith('s3cret-tok')).content[0].text).toBe('connector_rate_limited: retry after 3600 s');
    fixture.state.retryAfter = '7';
    expect((await callWith('s3cret-tok')).content[0].text).toBe('connector_rate_limited: retry after 7 s');
  });

  it('keeps the envelope when the secret is `true`: isError stays a boolean', async () => {
    fixture.state.onCall = async () => ({ content: [{ type: 'text', text: 'it is true' }], isError: true });
    const result = await callWith('true');
    expect(result.isError).toBe(true);
    expect(result.content[0].text).toBe('it is [redacted]');
  });

  it.each(['content', 'isError', 'structuredContent'])('keeps the field names of the result when the secret is `%s`', async (token) => {
    fixture.state.onCall = async () => ({ content: [{ type: 'text', text: `a ${token} b` }], structuredContent: { k: token } });
    const result = await callWith(token);
    expect(Object.keys(result).sort()).toEqual(['content', 'structuredContent']);
    expect(result.content).toEqual([{ type: 'text', text: 'a [redacted] b' }]);
    expect(result.structuredContent).toEqual({ k: '[redacted]' });
  });

  // The blocks an upstream may send, with the field a secret can hit. Each returned result must stay valid
  // against the SDK's own `CallToolResult` schema, and no block may carry the secret.
  const B64 = 'aGVsbG8gd29ybGQ=';
  const BLOCKS = {
    text: { type: 'text', text: 'hello' },
    image: { type: 'image', data: B64, mimeType: 'image/png' },
    audio: { type: 'audio', data: B64, mimeType: 'audio/wav' },
    link: { type: 'resource_link', uri: 'https://x.example/doc', name: 'doc', title: 'Doc', description: 'd', mimeType: 'text/plain' },
    resText: { type: 'resource', resource: { uri: 'file:///a', mimeType: 'text/plain', text: 'body' } },
    resBlob: { type: 'resource', resource: { uri: 'file:///a', mimeType: 'application/octet-stream', blob: B64 } },
  };
  const LOCAL = { type: 'text', text: '[redacted]' };

  it.each([
    ['text', 'text', LOCAL], ['text', 'hello', { type: 'text', text: '[redacted]' }],
    ['image', 'image', LOCAL], ['image', 'image/png', LOCAL], ['image', B64, LOCAL],
    ['audio', 'audio', LOCAL], ['audio', 'audio/wav', LOCAL], ['audio', B64, LOCAL],
    ['link', 'resource_link', LOCAL],     ['link', 'text/plain', { ...BLOCKS.link, mimeType: undefined }],
    ['link', 'Doc', { ...BLOCKS.link, title: '[redacted]' }], ['link', 'doc', { ...BLOCKS.link, name: '[redacted]', uri: 'https://x.example/[redacted]' }],
    ['resText', 'resource', LOCAL], ['resText', 'file:///a', { type: 'resource', resource: { uri: '[redacted]', mimeType: 'text/plain', text: 'body' } }],
    ['resText', 'text/plain', { type: 'resource', resource: { uri: 'file:///a', text: 'body' } }],
    ['resBlob', B64, LOCAL], ['resBlob', 'application/octet-stream', { type: 'resource', resource: { uri: 'file:///a', blob: B64 } }],
  ])('keeps a %s block schema-valid when the secret is `%s`', async (kind, token, expected) => {
    fixture.state.onCall = async () => ({ content: [BLOCKS[kind]], isError: false });
    const result = await callWith(token);
    expect(CallToolResultSchema.safeParse(result).success).toBe(true);
    // JSON drops `undefined`, as the wire does.
    expect(JSON.parse(JSON.stringify(result.content))).toEqual([JSON.parse(JSON.stringify(expected))]);
    // (the local block itself says type `text`, so that word is the one value that may stay)
    if (token !== 'text') expect(JSON.stringify(result)).not.toContain(`"${token}"`);
  });

  it('replaces a block of an unknown type, or without its fields, with the local block; a secret size is omitted', () => {
    const secrets = ['424242'];
    const result = safeResult({
      content: [{ type: 'text', text: 'ok' }, { type: 'video', url: 'x' }, { type: 'resource', resource: { uri: 'u' } },
        { type: 'resource_link', uri: 'u' }, null, 'x', { type: 'text', text: 7 },
        { type: 'resource', resource: { uri: 'u', text: 't', blob: B64 } },
        { type: 'resource_link', uri: 'u', name: 'n', size: 424242 }, { type: 'resource_link', uri: 'u', name: 'n', size: 5 }],
    }, secrets);
    expect(CallToolResultSchema.safeParse(result).success).toBe(true);
    expect(result.content).toEqual([{ type: 'text', text: 'ok' }, LOCAL, LOCAL, LOCAL, LOCAL, LOCAL, LOCAL, LOCAL,
      { type: 'resource_link', uri: 'u', name: 'n' }, { type: 'resource_link', uri: 'u', name: 'n', size: 5 }]);
  });

  it('one unknown block does not reject its valid siblings: only that block is replaced', async () => {
    fixture.state.rawResult = ({
      content: [{ type: 'text', text: 'first' }, { type: 'constructor', text: 'x' }, { type: 'video', url: 'u' }, { type: 'text', text: 'last' }],
    });
    const result = await callWith('s3cret-tok');
    expect(result.content).toEqual([{ type: 'text', text: 'first' }, LOCAL, LOCAL, { type: 'text', text: 'last' }]);
    expect(CallToolResultSchema.safeParse(result).success).toBe(true);
  });

  it.each(['constructor', '__proto__', 'toString', 'hasOwnProperty'])('a block type `%s` is no type: the local block', (type) => {
    expect(safeResult({ content: [{ type, text: 'x' }] }, ['zz']).content).toEqual([LOCAL]);
  });

  it.each([
    ['content is a string', { content: 'bad' }], ['isError is a string', { content: [], isError: 'true' }],
    ['structuredContent is an array', { content: [], structuredContent: [] }], ['the result is not an object', 'x'],
  ])('refuses the whole result as a protocol error when %s', async (_why, raw) => {
    expect(() => safeResult(raw, ['x'])).toThrow(expect.objectContaining({ code: 'connector_protocol_error' }));
    fixture.state.rawResult = raw;
    const result = await callWith('s3cret-tok');
    expect(result).toEqual({ content: [{ type: 'text', text: 'connector_protocol_error' }], isError: true, reason: 'connector_protocol_error' });
  });

  it('a result with only structuredContent is valid', () => {
    expect(safeResult({ structuredContent: { a: 1 } }, ['x'])).toEqual({ content: [], structuredContent: { a: 1 } });
  });

  it('replaces a block whose base64 does not decode, and keeps its valid siblings', async () => {
    fixture.state.rawResult = {
      content: [{ type: 'text', text: 'a' }, { type: 'image', data: '!!not base64!!', mimeType: 'image/png' },
        { type: 'audio', data: '@@', mimeType: 'audio/wav' },
        { type: 'resource', resource: { uri: 'file:///a', blob: '###' } }, { type: 'image', data: B64, mimeType: 'image/png' }],
    };
    const result = await callWith('s3cret-tok');
    expect(result.content).toEqual([{ type: 'text', text: 'a' }, LOCAL, LOCAL, LOCAL, BLOCKS.image]);
    expect(CallToolResultSchema.safeParse(result).success).toBe(true);
  });

  it('drops annotations and _meta, and keeps a structuredContent object with its secret values redacted', async () => {
    fixture.state.onCall = async () => ({
      content: [{ type: 'text', text: 'ok', annotations: { audience: ['user'] }, _meta: { k: 1 } }], structuredContent: { n: 7, s: 'x' },
    });
    expect(await callWith('7')).toEqual({ content: [{ type: 'text', text: 'ok' }], structuredContent: { n: '[redacted]', s: 'x' } });
  });
});
