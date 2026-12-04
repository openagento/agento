import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { startFixtureServer, tool } from '../fixtures/mcp-test-server/server.js';
import {
  classifyError, connectorHeaders, containsSecret, redact, redactDeep, listUpstreamTools, MAX_PAGES, MAX_PAYLOAD_BYTES, MAX_TOOLS, UpstreamError,
} from '../../../modules/mcp_gateway/toolbox/upstream.js';

describe('listUpstreamTools against a real MCP server', () => {
  let fixture;
  beforeEach(async () => { fixture = await startFixtureServer({ tools: [tool('a'), tool('b'), tool('c')], pageSize: 2 }); });
  afterEach(async () => { await fixture.close(); });

  it('reads every page and the server identity', async () => {
    const found = await listUpstreamTools(fixture.url, { 'x-key': 'k' }, { fetchImpl: fetch });
    expect(found.tools.map((t) => t.name)).toEqual(['a', 'b', 'c']);
    expect(found.serverInfo).toEqual({ name: 'fixture', version: '1.2.3' });
    expect(found.protocolVersion).toBeTruthy();
    expect(fixture.state.requests.every((r) => r.headers['x-key'] === 'k')).toBe(true);
  });

  it.each([
    ['401', 'connector_auth_failed'], ['429', 'connector_rate_limited'], ['500', 'connector_unavailable'],
    ['redirect', 'connector_redirect_refused'],
  ])('maps mode %s to %s and never follows a redirect', async (mode, code) => {
    fixture.state.mode = mode;
    fixture.state.redirectTo = 'http://127.0.0.1:1/other';
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: fetch })).rejects.toMatchObject({ code });
    expect(fixture.state.requests).toHaveLength(1);
  });

  it('refuses a 3xx on the optional SSE GET too, and discovery fails with it', async () => {
    fixture.state.mode = 'get_redirect';
    fixture.state.redirectTo = 'http://127.0.0.1:1/other';
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: fetch })).rejects.toMatchObject({ code: 'connector_redirect_refused' });
    expect(fixture.state.requests.some((r) => r.method === 'GET')).toBe(true);
  });

  it('fails discovery when the optional GET passes the byte budget, though the POSTs are fine', async () => {
    fixture.state.mode = 'get_big';
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: fetch })).rejects.toMatchObject({ code: 'connector_bound_exceeded' });
  });

  it('does not reconnect the optional GET again and again', async () => {
    fixture.state.mode = 'get_close';
    const found = await listUpstreamTools(fixture.url, {}, { fetchImpl: fetch });
    expect(found.tools).toHaveLength(3);
    await new Promise((r) => setTimeout(r, 1500));
    expect(fixture.state.requests.filter((r) => r.method === 'GET').length).toBeLessThanOrEqual(2);
  });

  it('applies the deadline to the optional GET: a GET that never answers does not hold discovery open', async () => {
    fixture.state.mode = 'get_hang';
    const started = Date.now();
    const found = await listUpstreamTools(fixture.url, {}, { fetchImpl: fetch, timeoutMs: 600 });
    expect(found.tools.map((t) => t.name)).toEqual(['a', 'b', 'c']);
    expect(Date.now() - started).toBeLessThan(1500);
    expect(fixture.state.requests.some((r) => r.method === 'GET')).toBe(true);
  });

  it('times out on a server that never answers', async () => {
    fixture.state.mode = 'hang';
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: fetch, timeoutMs: 200 })).rejects.toMatchObject({ code: 'connector_unavailable' });
  });

  it('fails on a refused connection', async () => {
    await fixture.close();
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: fetch })).rejects.toMatchObject({ code: 'connector_unavailable' });
    fixture = await startFixtureServer();
  });

  it('refuses a url that is not http(s)', async () => {
    await expect(listUpstreamTools('file:///etc/passwd', {}, { fetchImpl: fetch })).rejects.toMatchObject({ code: 'connector_config_invalid' });
    await expect(listUpstreamTools('nonsense', {}, { fetchImpl: fetch })).rejects.toMatchObject({ code: 'connector_config_invalid' });
  });

  it('cuts one response over the byte bound while it streams', async () => {
    // 450 tools of 20 KB each: under the tool bound, one response of about 9 MB.
    fixture.state.tools = Array.from({ length: 450 }, (_, i) => tool(`t${i}`, { description: 'x'.repeat(20 * 1024) }));
    fixture.state.pageSize = 500;
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: fetch })).rejects.toMatchObject({ code: 'connector_bound_exceeded' });
  });

  it('refuses a Content-Length over the bound before it reads a byte', async () => {
    let read = false;
    const fetchImpl = async () => new Response(new ReadableStream({ pull(c) { read = true; c.close(); } }, { highWaterMark: 0 }),
      { headers: { 'content-length': String(MAX_PAYLOAD_BYTES + 1), 'content-type': 'application/json' } });
    await expect(listUpstreamTools('http://127.0.0.1:1/mcp', {}, { fetchImpl })).rejects.toMatchObject({ code: 'connector_bound_exceeded' });
    expect(read).toBe(false);
  });

  it('stops a body with no end and no Content-Length at the bound', async () => {
    let sent = 0;
    const chunk = new Uint8Array(256 * 1024).fill(32);
    const fetchImpl = async () => new Response(new ReadableStream({
      pull(c) { sent += chunk.byteLength; c.enqueue(chunk); },
    }), { headers: { 'content-type': 'application/json' } });
    await expect(listUpstreamTools('http://127.0.0.1:1/mcp', {}, { fetchImpl, timeoutMs: 10_000 }))
      .rejects.toMatchObject({ code: 'connector_bound_exceeded' });
    expect(sent).toBeLessThan(MAX_PAYLOAD_BYTES + 4 * 1024 * 1024);
  });

  it('fails past the page bound and the tool bound', async () => {
    fixture.state.tools = Array.from({ length: MAX_TOOLS + 1 }, (_, i) => tool(`t${i}`));
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: fetch })).rejects.toMatchObject({ code: 'connector_bound_exceeded' });
    fixture.state.tools = Array.from({ length: MAX_PAGES + 1 }, (_, i) => tool(`t${i}`));
    fixture.state.pageSize = 1;
    await expect(listUpstreamTools(fixture.url, {}, { fetchImpl: fetch })).rejects.toMatchObject({ code: 'connector_bound_exceeded' });
  });
});

describe('containsSecret', () => {
  const secrets = ['tok-123', Buffer.from('tok-123').toString('base64')];
  it.each([
    ['a value', { d: 'echo tok-123 here' }],
    ['a key', { 'tok-123': 1 }],
    ['a nested array', { a: [{ b: ['x', 'y tok-123'] }] }],
    ['a base64 form', { d: Buffer.from('tok-123').toString('base64') }],
  ])('finds a secret in %s', (_label, payload) => { expect(containsSecret(payload, secrets)).toBe(true); });

  it('finds nothing in a clean payload or with no secret', () => {
    expect(containsSecret({ d: 'clean', n: 3, a: [null] }, secrets)).toBe(false);
    expect(containsSecret({ d: 'tok-123' }, [])).toBe(false);
  });
});

describe('classifyError', () => {
  it('keeps a code and never reads a message', () => {
    expect(classifyError(new UpstreamError('connector_auth_failed'))).toBe('connector_auth_failed');
    expect(classifyError(Object.assign(new Error('secret body'), { code: 403 }))).toBe('connector_auth_failed');
    expect(classifyError(new Error('anything'))).toBe('connector_protocol_error');
  });
});

describe('connectorHeaders and prototype names', () => {
  it('lets a header named like an Object.prototype key through as plain data', () => {
    const out = connectorHeaders({ auth_type: 'headers', public_headers: { constructor: 'a' }, secret_headers: 'enc:{"valueof":"s"}' },
      (t) => t.replace(/^enc:/, ''));
    expect(out.headers).toEqual({ constructor: 'a', valueof: 's' });
  });
  it('does not take a prototype name for a header present in both sets', () => {
    expect(() => connectorHeaders({ auth_type: 'headers', public_headers: {}, secret_headers: 'enc:{"constructor":"s"}' },
      (t) => t.replace(/^enc:/, ''))).not.toThrow();
  });
});

describe('connectorHeaders and the value fetch sends', () => {
  const decrypt = (text) => text.replace(/^enc:/, '');
  it('keeps the trimmed value, as fetch sends it, and derives every echo form from it', () => {
    const out = connectorHeaders({ auth_type: 'bearer', public_headers: {}, secret_headers: 'enc:{"authorization":"  Bearer tok-1  "}' }, decrypt);
    expect(out.headers.authorization).toBe('Bearer tok-1');
    expect(out.secrets).toContain('Bearer tok-1');
    expect(out.secrets).toContain('tok-1');
    expect(out.secrets.every((s) => s === s.trim())).toBe(true);
  });
  it('cuts only ASCII spaces at the ends', () => {
    const out = connectorHeaders({ auth_type: 'headers', public_headers: { 'x-p': '  a b  ' }, secret_headers: 'enc:{"x-key":" s "}' }, decrypt);
    expect(out.headers).toEqual({ 'x-p': 'a b', 'x-key': 's' });
  });
  it('finds an echo of the sent value in base64 of its bytes (ASCII: UTF-8 and Latin-1 agree)', () => {
    const out = connectorHeaders({ auth_type: 'headers', public_headers: {}, secret_headers: 'enc:{"x-key":" tok-9 "}' }, decrypt);
    for (const encoding of ['utf8', 'latin1']) {
      expect(containsSecret({ d: Buffer.from('tok-9', encoding).toString('base64') }, out.secrets)).toBe(true);
    }
  });
  it.each(['a\tb', 'a\u0001b', 'a\u007fb', 'a\u20acb', 'caf\u00e9', '\u00a0tok', 'tok\u00a0', '\u00a0tok\u00a0', '\u0080', 'a\r\nb', 'a\u0000b'])('refuses the value %j', (value) => {
    expect(() => connectorHeaders({ auth_type: 'headers', public_headers: {}, secret_headers: `enc:${JSON.stringify({ 'x-key': value })}` }, decrypt))
      .toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
    expect(() => connectorHeaders({ auth_type: 'headers', public_headers: { 'x-p': value }, secret_headers: 'enc:{"x-key":"s"}' }, decrypt))
      .toThrow(expect.objectContaining({ code: 'connector_config_invalid' }));
  });
});

describe('one byte budget over two calls', () => {
  it('counts the bytes of an earlier attempt', async () => {
    const budget = { used: MAX_PAYLOAD_BYTES - 10, exceeded: false };
    const fetchImpl = async () => new Response(new Uint8Array(100), { headers: { 'content-type': 'application/json' } });
    await expect(listUpstreamTools('http://127.0.0.1:1/mcp', {}, { fetchImpl, budget })).rejects.toMatchObject({ code: 'connector_bound_exceeded' });
    expect(budget.exceeded).toBe(true);
  });
});

describe('connectorHeaders', () => {
  const decrypt = (text) => text.replace(/^enc:/, '');
  const row = (extra) => ({ auth_type: 'headers', public_headers: {}, secret_headers: null, ...extra });

  it('merges public and decrypted secret headers and lists the secret forms', () => {
    const out = connectorHeaders(row({ public_headers: { 'X-Team': 'a' }, secret_headers: 'enc:{"x-key":"s3"}' }), decrypt);
    expect(out.headers).toEqual({ 'x-team': 'a', 'x-key': 's3' });
    expect(out.secrets).toContain('s3');
  });

  it.each([
    ['no decryptor', row({ secret_headers: 'enc:{}' }), undefined, 'connector_secret_unreadable'],
    ['unreadable text', row({ secret_headers: 'enc:not json' }), decrypt, 'connector_secret_unreadable'],
    ['a decryptor that throws', row({ secret_headers: 'x' }), () => { throw new Error('bad key'); }, 'connector_secret_unreadable'],
    ['a name in both sets', row({ public_headers: { a: '1' }, secret_headers: 'enc:{"a":"2"}' }), decrypt, 'connector_config_invalid'],
    ['a reserved name', row({ public_headers: { host: 'x' } }), decrypt, 'connector_config_invalid'],
    ['authorization on a non-bearer connector', row({ public_headers: { authorization: 'x' } }), decrypt, 'connector_config_invalid'],
    ['a header with a newline', row({ public_headers: { a: 'x\ny' } }), decrypt, 'connector_config_invalid'],
    ['a bearer with no token', { auth_type: 'bearer', public_headers: {}, secret_headers: null }, decrypt, 'connector_config_invalid'],
    ['an empty bearer', { auth_type: 'bearer', public_headers: {}, secret_headers: 'enc:{"authorization":""}' }, decrypt, 'connector_config_invalid'],
    ['a bare Bearer', { auth_type: 'bearer', public_headers: {}, secret_headers: 'enc:{"authorization":"Bearer "}' }, decrypt, 'connector_config_invalid'],
    ['a bearer of blanks', { auth_type: 'bearer', public_headers: {}, secret_headers: 'enc:{"authorization":"Bearer    "}' }, decrypt, 'connector_config_invalid'],
    ['a bearer that is no Bearer', { auth_type: 'bearer', public_headers: {}, secret_headers: 'enc:{"authorization":"Basic abc"}' }, decrypt, 'connector_config_invalid'],
    ['a bearer with another secret', { auth_type: 'bearer', public_headers: {}, secret_headers: 'enc:{"authorization":"Bearer a","x-k":"b"}' }, decrypt, 'connector_config_invalid'],
    ['an empty secret header', row({ secret_headers: 'enc:{"x-key":" "}' }), decrypt, 'connector_config_invalid'],
    ['headers with no secret', row(), decrypt, 'connector_config_invalid'],
    ['none with a secret', { auth_type: 'none', public_headers: {}, secret_headers: 'enc:{"x-key":"s"}' }, decrypt, 'connector_config_invalid'],
    ['a secret that is an array', row({ secret_headers: 'enc:["x"]' }), decrypt, 'connector_config_invalid'],
    ['a secret that is null', row({ secret_headers: 'enc:null' }), decrypt, 'connector_config_invalid'],
    ['a secret that is a string', row({ secret_headers: 'enc:"abc"' }), decrypt, 'connector_config_invalid'],
    ['a secret value that is no string', row({ secret_headers: 'enc:{"x-key":5}' }), decrypt, 'connector_config_invalid'],
    ['public headers that are an array', row({ public_headers: ['a'], secret_headers: 'enc:{"x-key":"s"}' }), decrypt, 'connector_config_invalid'],
    ['public headers that are a string', row({ public_headers: 'abc', secret_headers: 'enc:{"x-key":"s"}' }), decrypt, 'connector_config_invalid'],
    ['a header name with a bad char', row({ public_headers: { 'a b': 'x' }, secret_headers: 'enc:{"x-key":"s"}' }), decrypt, 'connector_config_invalid'],
    ['the same name in two cases', row({ public_headers: { A: '1', a: '2' }, secret_headers: 'enc:{"x-key":"s"}' }), decrypt, 'connector_config_invalid'],
  ])('fails closed on %s', (_l, r, dec, code) => {
    expect(() => connectorHeaders(r, dec)).toThrow(expect.objectContaining({ code }));
  });
});

describe('redact', () => {
  it('masks a secret that holds another one whole, and every occurrence', () => {
    expect(redact('a tok b tok-long c', ['tok', 'tok-long'])).toBe('a [redacted] b [redacted] c');
  });

  it('never searches a marker again: a secret that is part of the marker leaves it whole', () => {
    expect(redact('tok and act', ['tok', 'act'])).toBe('[redacted] and [redacted]');
    expect(redact('xx', ['x', '[redacted]'])).toBe('[redacted][redacted]');
  });

  it('checks every scalar by its text: a number or a boolean cannot echo a secret', () => {
    expect(redactDeep({ n: 123456, m: [1234, 99], t: true, z: null, 5678: 1 }, ['1234', 'true', '5678']))
      .toEqual({ n: '[redacted]', m: ['[redacted]', 99], t: '[redacted]', z: null, '[redacted]': 1 });
    expect(containsSecret({ n: 123456 }, ['1234'])).toBe(true);
    expect(containsSecret([false, null, 7], ['1234'])).toBe(false);
    expect(containsSecret({ a: [true] }, ['true'])).toBe(true);
  });

  it('treats a secret as text, never as a pattern', () => {
    expect(redact('a.c abc', ['a.c'])).toBe('[redacted] abc');
    expect(redact('1+1 11', ['1+1', '('])).toBe('[redacted] 11');
  });

  it('masks keys and values at any depth, and replaces a value nested past the bound', () => {
    expect(redactDeep({ tok: ['x tok', { n: 'tok' }], k: 1, ok: null }, ['tok']))
      .toEqual({ '[redacted]': ['x [redacted]', { n: '[redacted]' }], k: 1, ok: null });
    let deep = 'tok';
    for (let i = 0; i < 200; i++) deep = { d: deep };
    expect(JSON.stringify(redactDeep(deep, ['tok']))).not.toContain('tok');
  });

  it('keeps an own __proto__ key as data, never as a prototype', () => {
    const input = JSON.parse('{"__proto__": {"polluted": "tok"}}');
    const out = redactDeep(input, ['tok']);
    expect(Object.getPrototypeOf(out)).toBe(Object.prototype);
    expect(Object.hasOwn(out, '__proto__')).toBe(true);
    expect(out.polluted).toBeUndefined();
  });
});
