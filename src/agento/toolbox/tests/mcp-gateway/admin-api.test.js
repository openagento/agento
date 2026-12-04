import { describe, expect, it, vi } from 'vitest';
import { register } from '../../../modules/mcp_gateway/toolbox/admin-api.js';

function mount(context = {}) {
  const routes = new Map();
  const app = { post: (path, handler) => routes.set(path, handler) };
  register({}, {
    app, db: { getCronPool: () => ({}) }, decrypt: (t) => t, jsonSchemaToZod: () => ({}), log: vi.fn(),
    loadModuleConfigs: async () => ({ mcp_gateway: { 'network/allowed_private_hosts': '10.0.0.0/8' } }),
    ...context,
  });
  return routes;
}
const res = () => {
  const r = { status: vi.fn(() => r), json: vi.fn(() => r) };
  return r;
};
const VIEWLESS = { agent_view_id: null, subject_id: 'service:web:user:1' };

describe('mcp_gateway admin endpoints', () => {
  it('mounts test and sync, and nothing without an app (an MCP session)', () => {
    expect([...mount().keys()].sort()).toEqual(['/admin/mcp_gateway/sync', '/admin/mcp_gateway/test']);
    expect(mount({ app: undefined }).size).toBe(0);
  });

  it.each([
    ['an agent capability', { agent_view_id: 4, subject_id: 'x' }],
    ['no capability', undefined],
    ['no subject', { agent_view_id: null, subject_id: null }],
  ])('refuses %s with 403', async (_label, capability) => {
    const r = res();
    await mount().get('/admin/mcp_gateway/sync')({ capability, body: { connector_id: 1 } }, r);
    expect(r.status).toHaveBeenCalledWith(403);
  });

  it.each([[{}], [{ connector_id: '1' }], [{ connector_id: 0 }], [{ connector_id: 1.5 }]])('refuses the body %j with 400', async (body) => {
    const r = res();
    await mount().get('/admin/mcp_gateway/test')({ capability: VIEWLESS, body }, r);
    expect(r.status).toHaveBeenCalledWith(400);
  });

  it('answers 503 with no detail when the call fails', async () => {
    const r = res();
    await mount({ loadModuleConfigs: async () => { throw new Error('secret detail'); } })
      .get('/admin/mcp_gateway/test')({ capability: VIEWLESS, body: { connector_id: 1 } }, r);
    expect(r.status).toHaveBeenCalledWith(503);
    expect(JSON.stringify(r.json.mock.calls)).not.toContain('secret detail');
  });
});
