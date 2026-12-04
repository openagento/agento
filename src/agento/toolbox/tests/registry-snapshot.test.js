import fs from 'node:fs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tempModulesDir, writeModule } from './module-dir.js';

// TBX-2 (plan §1, "One consistent read"): a registry build reads the reservations, the rows and the
// overrides of one moment. The double has a live state (what the pool reads). A connection freezes a
// copy at its FIRST consistent read, as InnoDB does for a plain REPEATABLE READ transaction, or at
// START TRANSACTION WITH CONSISTENT SNAPSHOT; without REPEATABLE READ it reads live, as on a server
// whose default level is READ COMMITTED. A
// connector commits between two reads of the build; the native tool `gw` must never be listed under
// the connector's key.

const CONNECTOR = { rows: [{ tool_name: 'gw' }], config: { 'tools/gw/is_enabled': '1' } };
const NOTHING = { rows: [], config: {} };
const clone = (state) => JSON.parse(JSON.stringify(state));

// `on`: the commit fires after the first read that matches `commitAfter` on the build's borrowed
// connection ('snapshot') or on the pool ('pool').
function fakeDb(initial, { commitAfter, then, on = 'snapshot' }) {
  let live = clone(initial);
  let committed = false;
  const answer = (state, sql) => {
    if (sql.includes('FROM module_tool')) return [state.rows];
    if (sql.includes('FROM agent_view av')) {
      return [[{ id: 7, workspace_id: 2, label: 'v', agent_view_code: 'v', workspace_code: 'w' }]];
    }
    if (sql.includes("scope = 'default'")) {
      return [Object.entries(state.config).map(([path, value]) => ({ path, value, encrypted: 0 }))];
    }
    return [[]];
  };
  const read = (state, where, sql) => {
    const result = answer(state, sql);
    if (!committed && where === on && sql.includes(commitAfter)) {
      committed = true;
      live = clone(then);
    }
    return result;
  };
  const pool = {
    query: async (sql) => read(live, 'pool', sql),
    getConnection: async () => {
      let repeatable = false;
      let frozen = null;
      const conn = { release() {}, destroy() {} };
      conn.query = async (sql) => {
        if (sql === 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ') repeatable = true;
        else if (sql.startsWith('START TRANSACTION')) {
          if (repeatable && sql.includes('WITH CONSISTENT SNAPSHOT')) frozen = clone(live);
        } else if (sql === 'ROLLBACK') {
          repeatable = false;
          frozen = null;
        } else {
          if (repeatable && frozen === null) frozen = clone(live);  // the first read pins the snapshot
          return read(frozen ?? live, 'snapshot', sql);
        }
        return [[]];
      };
      return conn;
    },
  };
  return { getCronPool: () => pool };
}

describe('a registry build reads ownership and enablement from one snapshot', () => {
  let tmpDir;

  beforeEach(() => {
    tmpDir = tempModulesDir('snapshot');
    writeModule(tmpDir, 'core', {
      'module.json': { name: 'core', tools: [{ type: 'mcp', name: 'gw', description: 'd', toolset: 'core' }] },
      'toolbox/gw.js': `export function register(server, ctx) {
        if (ctx.isToolEnabled('gw')) server.tool('gw', 'd', {}, async () => ({}));
      }`,
    });
    process.env.CORE_MODULES_DIR = tmpDir;
    process.env.USER_MODULES_DIR = `${tmpDir}/_none_`;
  });

  afterEach(() => {
    delete process.env.CORE_MODULES_DIR;
    delete process.env.USER_MODULES_DIR;
    fs.rmSync(tmpDir, { recursive: true, force: true });
    vi.resetModules();
  });

  // The unscoped /health build reads the overrides after the reservations; an MCP session's scope
  // loader read them before.
  const health = async () => (await (await import('../health-registration.js')).createHealthRegistration(null, {})).tools;
  const session = async () => (await (await import('../tool-registration.js')).buildRegistration(
    { tool: vi.fn() }, { agent_view_id: 7, job_id: null }, { context: { log: vi.fn() }, dbQuery: vi.fn() },
  )).toolNames;

  it.each([
    // A connector takes the name and sets its key after the reservation read of the snapshot.
    ['a connector created after the reservation read (/health)', NOTHING, 'FROM module_tool WHERE', CONNECTOR, health, 'snapshot'],
    ['a connector created after the reservation read (MCP session)', NOTHING, 'FROM module_tool WHERE', CONNECTOR, session, 'snapshot'],
    // The session's preliminary scope read sees the key on; the gate uses the snapshot's overrides only.
    ['a connector deleted after the preliminary scope read', CONNECTOR, "scope = 'default'", NOTHING, session, 'pool'],
  ])('never lists the native tool under the key of %s', async (_label, initial, commitAfter, then, build, on) => {
    vi.doMock('../db.js', () => fakeDb(initial, { commitAfter, then, on }));
    vi.resetModules();
    expect(await build()).toEqual([]);
  });

  it('lists the native tool when its own key is on and no connector holds it', async () => {
    vi.doMock('../db.js', () => fakeDb({ rows: [], config: { 'tools/gw/is_enabled': '1' } }, { commitAfter: 'never' }));
    vi.resetModules();
    expect(await health()).toEqual(['gw']);
    expect(await session()).toEqual(['gw']);
  });
});
