import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { startFixtureServer } from '../fixtures/mcp-test-server/server.js';
import { jsonSchemaToZod, jsonSchemaToZodShape } from '../../json-schema-zod.js';
import {
  dynamicToolGate, inflightSize, MAX_SESSION_CLIENTS, register,
} from '../../../modules/mcp_gateway/toolbox/gateway.js';

// The own-interface deny list holds the loopback of this machine, where the fixture listens: the test
// gives the egress an empty interface list (the seam egress.test.js uses), and nothing else.
vi.mock('../../../modules/mcp_gateway/toolbox/egress.js', async (importOriginal) => {
  const original = await importOriginal();
  return { ...original, createEgress: (options) => original.createEgress({ ...options, interfaces: [] }) };
});

const SCHEMA = { type: 'object', properties: { q: { type: 'string' } } };
const waitFor = async (check, ms = 3000) => {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (await check()) return true; await new Promise((r) => setTimeout(r, 20)); }
  return check();
};

describe('gateway call path', () => {
  let fixture;
  const config = (extra = {}) => ({
    mcp_gateway: {
      'network/allowed_private_hosts': '127.0.0.0/8', 'limits/max_concurrent_per_connector': 10, ...extra,
    },
  });
  const gateOf = (extra = {}) => ({
    connectorId: 1, configRevision: 1, url: fixture.url, authType: 'none', publicHeaders: {}, secretHeaders: null,
    remoteName: 'echo', ...extra,
  });
  /** One agent session: its own server (with `.server`), as the toolbox builds one per session. */
  function session({ cfg = config(), rows, withServer = true, loadModuleConfigs } = {}) {
    const handlers = new Map();
    const options = new Map();
    const server = { tool: (name, _d, _s, handler, opts) => { handlers.set(name, handler); options.set(name, opts); } };
    if (withServer) server.server = {};
    register(server, {
      moduleConfigs: cfg, loadModuleConfigs, jsonSchemaToZod, jsonSchemaToZodShape, decrypt: (t) => t, isToolEnabled: () => true, log: vi.fn(),
      dynamicTools: rows ?? [{ module: 'mcp_gateway', tool_name: 'gw__echo', description: 'echo', input_schema: SCHEMA, requires: 'gw' }],
    });
    return {
      server, handlers, options,
      call: (gate = gateOf(), args = { q: 'x' }, name = 'gw__echo') => handlers.get(name)(args, { dynamicGate: gate }),
      close: () => server.server.onclose(),
    };
  }
  const text = (result) => result.content[0].text;

  beforeEach(async () => { fixture = await startFixtureServer(); });
  afterEach(async () => { await fixture.close(); });

  it('sends the arguments once and passes the result through', async () => {
    const s = session();
    const result = await s.call();
    expect(result).toEqual({ content: [{ type: 'text', text: '{"q":"x"}' }] });
    expect(fixture.state.calls).toEqual([{ name: 'echo', arguments: { q: 'x' } }]);
    await s.close();
  });

  it('reuses one client per session and connector, and opens a new one for a new revision', async () => {
    const s = session();
    await s.call();
    await s.call();
    const inits = () => fixture.state.requests.filter((r) => r.method === 'initialize').length;
    expect(inits()).toBe(1);
    await s.call(gateOf({ configRevision: 2 }));
    expect(inits()).toBe(2);
    await s.close();
  });

  it('reads the egress policy on every call: a revoked allow-list ends an open session (SEC-9)', async () => {
    let current = config();
    const s = session({ loadModuleConfigs: async () => current });
    expect(text(await s.call())).toBe('{"q":"x"}');
    current = config({ 'network/allowed_private_hosts': '' });
    const refused = await s.call();
    expect(refused.isError).toBe(true);
    expect(fixture.state.calls).toHaveLength(1);
    // The old client is closed, not kept: its sockets end.
    expect(await waitFor(() => fixture.openSockets() === 0)).toBe(true);
    await s.close();
  });

  it('a policy change during a pending init supersedes that client: none is left outside the session', async () => {
    fixture.state.initDelayMs = 150;
    let current = config();
    const s = session({ loadModuleConfigs: async () => current });
    const first = s.call();
    await new Promise((r) => setTimeout(r, 40));            // the first init is pending
    current = config({ 'limits/max_result_bytes': 2048 });   // the policy key changes
    const [a, b] = await Promise.all([first, s.call()]);
    expect(text(a)).toBe('{"q":"x"}');
    expect(text(b)).toBe('{"q":"x"}');
    expect(fixture.state.requests.filter((r) => r.method === 'initialize')).toHaveLength(2);
    s.close();                                               // closeAll reaches every client: no socket stays open
    expect(await waitFor(() => fixture.openSockets() === 0)).toBe(true);
  });

  it('closes the session while a superseded client still has an active call: no client stays open', async () => {
    fixture.state.onCall = async (params) => {
      if (params.arguments.q === 'slow') await new Promise((r) => setTimeout(r, 1500));
      return { content: [{ type: 'text', text: 'done' }] };
    };
    let current = config();
    const s = session({ loadModuleConfigs: async () => current });
    const slow = s.call(gateOf(), { q: 'slow' });                       // client 1 holds an active call
    expect(await waitFor(() => fixture.state.inFlight === 1)).toBe(true);
    current = config({ 'limits/max_result_bytes': 2048 });             // client 2 supersedes it
    expect(text(await s.call(gateOf(), { q: 'fast' }))).toBe('done');
    expect(fixture.state.requests.filter((r) => r.method === 'initialize')).toHaveLength(2);
    s.close();                                                          // while client 1 is still in its call
    expect(await waitFor(() => fixture.openSockets() === 0, 800)).toBe(true);
    await slow;
  });

  it('fails closed when the policy cannot be read', async () => {
    const s = session({ loadModuleConfigs: async () => { throw new Error('db down'); } });
    expect(text(await s.call())).toBe('connector_unavailable');
    expect(fixture.state.calls).toHaveLength(0);
    await s.close();
  });

  it('opens a new client when only the result limit changes', async () => {
    let current = config();
    const s = session({ loadModuleConfigs: async () => current });
    await s.call();
    current = config({ 'limits/max_result_bytes': 2048 });
    await s.call();
    expect(fixture.state.requests.filter((r) => r.method === 'initialize')).toHaveLength(2);
    await s.close();
  });

  it('hands the dispatcher the full schema of the tool, root rules kept', () => {
    const rows = [{
      module: 'mcp_gateway', tool_name: 'gw__strict', description: 'd', requires: 'gw',
      input_schema: { type: 'object', properties: { q: { type: 'string' } }, additionalProperties: false },
    }];
    const s = session({ rows });
    const { argumentSchema } = s.options.get('gw__strict');
    expect(argumentSchema.safeParse({ q: 'a' }).success).toBe(true);
    expect(argumentSchema.safeParse({ q: 'a', x: 1 }).success).toBe(false);
  });

  it('closes a root that says nothing about additionalProperties, as the discovery does', () => {
    const rows = [{
      module: 'mcp_gateway', tool_name: 'gw__plain', description: 'd', requires: 'gw',
      input_schema: { type: 'object', properties: { q: { type: 'string' } } },
    }];
    const { argumentSchema } = session({ rows }).options.get('gw__plain');
    expect(argumentSchema.safeParse({ q: 'a' }).success).toBe(true);
    expect(argumentSchema.safeParse({ q: 'a', x: 1 }).success).toBe(false);
  });

  it('does not register a tool whose root schema the converter refuses', () => {
    const rows = [{
      module: 'mcp_gateway', tool_name: 'gw__odd', description: 'd', requires: 'gw',
      input_schema: { type: 'object', const: { a: 1 } },
    }];
    expect(session({ rows }).handlers.size).toBe(0);
  });

  it('closes its client and sockets when the session closes', async () => {
    const s = session();
    await s.call();
    expect(fixture.openSockets()).toBeGreaterThan(0);
    s.close();
    expect(await waitFor(() => fixture.openSockets() === 0)).toBe(true);
  });

  it('closes the client after the call when there is no session (invoke route)', async () => {
    const s = session({ withServer: false });
    await s.call();
    expect(await waitFor(() => fixture.openSockets() === 0)).toBe(true);
  });

  it('never retries tools/call: a 500 is one request and connector_unavailable', async () => {
    fixture.state.callStatus = 500;
    const s = session();
    expect(text(await s.call())).toBe('connector_unavailable');
    expect(fixture.state.calls).toHaveLength(1);
    await s.close();
  });

  it.each([[401, 'connector_auth_failed'], [429, 'connector_rate_limited: retry after 7 s']])('maps %s', async (status, expected) => {
    fixture.state.callStatus = status;
    const s = session();
    const result = await s.call();
    expect(result.isError).toBe(true);
    expect(text(result)).toBe(expected);
    await s.close();
  });

  it('cuts a result over the limit while it streams', async () => {
    fixture.state.onCall = async () => ({ content: [{ type: 'text', text: 'x'.repeat(5000) }] });
    const s = session({ cfg: config({ 'limits/max_result_bytes': 1024 }) });
    const result = await s.call();
    expect(result).toEqual({ content: [{ type: 'text', text: 'result too large' }], isError: true, reason: 'result_too_large' });
    await s.close();
  });

  it('keeps an upstream isError and structuredContent', async () => {
    fixture.state.onCall = async () => ({ content: [{ type: 'text', text: 'bad' }], isError: true });
    const s = session();
    expect(await s.call()).toEqual({ content: [{ type: 'text', text: 'bad' }], isError: true });
    await s.close();
  });

  it('answers connector_busy at once when the connector is full, and frees the place', async () => {
    fixture.state.callDelayMs = 300;
    const s = session({ cfg: config({ 'limits/max_concurrent_per_connector': 1 }) });
    const [a, b] = await Promise.all([s.call(), s.call()]);
    expect([text(a), text(b)].sort()).toEqual(['{"q":"x"}', 'connector_busy'].sort());
    expect(inflightSize()).toBe(0);
    await s.close();
  });

  it('allows 8 clients per session; the 9th connector gets connector_busy', async () => {
    const s = session();
    for (let id = 1; id <= MAX_SESSION_CLIENTS; id++) expect((await s.call(gateOf({ connectorId: id }))).isError).toBeUndefined();
    expect(text(await s.call(gateOf({ connectorId: 99 })))).toBe('connector_busy');
    await s.close();
  });

  it('refuses a call with no gate result', async () => {
    const s = session();
    expect(text(await s.handlers.get('gw__echo')({}, {}))).toBe('connector_unavailable');
  });

  it('does not register a tool whose schema the converter cannot convert, nor a master row', async () => {
    const s = session({ rows: [
      { module: 'mcp_gateway', tool_name: 'gw', description: 'm', input_schema: { type: 'object' }, requires: null },
      { module: 'mcp_gateway', tool_name: 'gw__bad', description: 'b', input_schema: { type: 'object', properties: { a: { $ref: '#/x' } } }, requires: 'gw' },
      { module: 'mcp_gateway', tool_name: 'gw__ok', description: 'o', input_schema: SCHEMA, requires: 'gw' },
    ] });
    expect([...s.handlers.keys()]).toEqual(['gw__ok']);
  });

  it('serves 100 parallel sessions with bounded clients, sockets and map size', async () => {
    const cfg = config({ 'limits/max_concurrent_per_connector': 100 });
    const sessions = Array.from({ length: 100 }, () => session({ cfg }));
    const results = await Promise.all(sessions.map((s) => s.call()));
    expect(results.every((r) => r.isError === undefined)).toBe(true);
    expect(fixture.state.requests.filter((r) => r.method === 'initialize')).toHaveLength(100);
    expect(inflightSize()).toBe(0);
    // At most two sockets per client: the SDK sends the initialized notification beside the first call.
    expect(fixture.openSockets()).toBeLessThanOrEqual(200);
    sessions.forEach((s) => s.close());
    expect(await waitFor(() => fixture.openSockets() === 0, 5000)).toBe(true);
  });
});

describe('dynamicToolGate', () => {
  const connector = (extra = {}) => ({
    id: 7, config_revision: 3, synced_revision: 3, url: 'https://x.test/mcp', auth_type: 'none', public_headers: '{"x-a":"1"}',
    secret_headers: null, remote_name: 'echo', ...extra,
  });
  const queryOf = (rows) => vi.fn(async () => [rows]);

  it('returns what the handler needs for a synced connector', async () => {
    const gate = await dynamicToolGate({ id: 5, tool_name: 'gw__echo', requires: 'gw' }, queryOf([connector()]));
    expect(gate).toEqual({
      connectorId: 7, configRevision: 3, url: 'https://x.test/mcp', authType: 'none', publicHeaders: { 'x-a': '1' },
      secretHeaders: null, remoteName: 'echo',
    });
  });

  it.each([
    ['not synced', { synced_revision: null }],
    ['an older sync', { synced_revision: 2 }],
    ['no remote name for a callable row', { remote_name: null }],
  ])('refuses %s', async (_label, extra) => {
    expect(await dynamicToolGate({ id: 5, tool_name: 'gw__echo', requires: 'gw' }, queryOf([connector(extra)]))).toBeNull();
  });

  it('refuses when the connector is gone, and accepts a synced master row with no remote name', async () => {
    expect(await dynamicToolGate({ id: 5, tool_name: 'gw__echo', requires: 'gw' }, queryOf([]))).toBeNull();
    expect(await dynamicToolGate({ id: 4, tool_name: 'gw', requires: null }, queryOf([connector({ remote_name: null })]))).not.toBeNull();
  });

  it('decides a batch with two reads, however many tools', async () => {
    const rows = Array.from({ length: 500 }, (_, i) => ({ id: i + 1, tool_name: `gw__t${i}`, requires: 'gw' }));
    const query = vi.fn(async (sql) => (sql.includes('FROM mcp_connector WHERE')
      ? [[{ identifier: 'gw' }]] : [rows.slice(0, 499).map((r) => ({ module_tool_id: r.id, identifier: 'gw' }))]));
    const accepted = await dynamicToolGate.many(rows, query);
    expect(query).toHaveBeenCalledTimes(2);
    expect(accepted.size).toBe(499);
    expect(accepted.has('gw__t499')).toBe(false);
  });

  it('refuses a tool bound to another connector than its `requires` names, as the per-call gate does', async () => {
    const rows = [{ id: 1, tool_name: 'gw__a', requires: 'gw' }, { id: 2, tool_name: 'gw__b', requires: 'gw' }];
    const query = vi.fn(async (sql) => (sql.includes('FROM mcp_connector WHERE')
      ? [[{ identifier: 'gw' }, { identifier: 'other' }]]
      : [[{ module_tool_id: 1, identifier: 'gw' }, { module_tool_id: 2, identifier: 'other' }]]));
    expect([...await dynamicToolGate.many(rows, query)]).toEqual(['gw__a']);
    // The per-call join finds no binding of tool 2 on connector `gw`: it has no remote name, so it is refused.
    const perCall = async () => [[{ id: 7, config_revision: 1, synced_revision: 1, url: 'u', auth_type: 'none',
      public_headers: '{}', secret_headers: null, remote_name: null }]];
    expect(await dynamicToolGate({ id: 2, tool_name: 'gw__b', requires: 'gw' }, perCall)).toBeNull();
  });
});
