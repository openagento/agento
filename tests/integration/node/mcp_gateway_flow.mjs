// Runs the REAL dispatcher path of the toolbox for a connector tool, against the integration test database
// and a real MCP server (the toolbox test fixture): `buildRegistration` (the registry of a session),
// `executeTool` (audit row, capability re-check, per-call dynamic check, stub decision, handler), and
// `syncConnector`. Input on stdin: {"token": "...", "steps": [...]}. A step is
//   {"state": {...}}                       merge into the fixture state
//   {"point": id}                          set mcp_connector.url of that row to the fixture URL
//   {"sync": id}                           run one sync of that connector
//   {"open": "<session>", "token": t}     build a session (one registry, one set of upstream clients) for a capability
//   {"call": "<session>", "tool": name, "args": {...}}   one tool call through executeTool
//   {"close": "<session>"}                 close the session (its upstream clients)
//   {"sql": "...", "args": []}             run a statement (a test changes the world this way)
// Prints {out, calls, initializes}: one result per step, the count of tool calls the fixture served, and the
// count of upstream sessions it saw opened (one `initialize` each).
import { createRequire, register } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../src/agento');
// The fixture is on loopback, which the egress guard refuses by design (own interface). The test gives the
// guard an empty interface list; the allow-list below opens the private range, nothing else changes.
os.networkInterfaces = () => ({});
// The toolbox pool below may run as a restricted user (TEST_MYSQL_USER, the least-privilege test); the steps that
// change the world (`point`, `sql`) always use the setup user.
const setupUser = {
  user: process.env.TEST_SETUP_MYSQL_USER || process.env.TEST_MYSQL_USER || 'root',
  password: process.env.TEST_SETUP_MYSQL_PASSWORD ?? process.env.TEST_MYSQL_PASSWORD ?? 'cronagent_root',
};
process.env.CRONDB_HOST = process.env.TEST_MYSQL_HOST || 'localhost';
process.env.CRONDB_PORT = process.env.TEST_MYSQL_PORT || '3306';
process.env.CRONDB_USER = process.env.TEST_MYSQL_USER || 'root';
process.env.CRONDB_PASSWORD = process.env.TEST_MYSQL_PASSWORD ?? 'cronagent_root';
process.env.CRONDB_DATABASE = process.env.TEST_MYSQL_DATABASE || 'cron_agent_test';
process.env.CORE_MODULES_DIR = path.join(root, 'modules');
process.env.USER_MODULES_DIR = '/nonexistent-user-modules';
process.env.APP_ETC_DIR = '/nonexistent-etc';

const load = (rel) => import(pathToFileURL(path.join(root, rel)).href);
const mysql = createRequire(path.join(root, 'toolbox/package.json'))('mysql2/promise');
const toolboxUrl = pathToFileURL(path.join(root, 'toolbox/package.json')).href;
register(`data:text/javascript,${encodeURIComponent(`export async function resolve(s, c, next) {
  try { return await next(s, c); } catch (e) {
    if (e.code !== 'ERR_MODULE_NOT_FOUND' || /^[./]|^[a-z]+:/.test(s)) throw e;
    return next(s, { ...c, parentURL: ${JSON.stringify(toolboxUrl)} });
  }
}`)}`);

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const { steps } = JSON.parse(Buffer.concat(chunks).toString('utf8'));

const { decrypt } = await load('toolbox/crypto.js');
const { syncConnector } = await load('modules/mcp_gateway/toolbox/sync.js');
const { jsonSchemaToZod } = await load('toolbox/json-schema-zod.js');
const { startFixtureServer } = await load('toolbox/tests/fixtures/mcp-test-server/server.js');
const { buildRegistration } = await load('toolbox/tool-registration.js');
const { executeTool, createAuditStore, createConsumer } = await load('toolbox/dispatcher.js');
const { createDynamicCheck } = await load('toolbox/dynamic-tools.js');
const { verifyCapability, reverifyCapability } = await load('toolbox/capability.js');
const { loadScopedDbOverridesStrict } = await load('toolbox/config-loader.js');
const db = await load('toolbox/db.js');

const pool = mysql.createPool({
  host: process.env.CRONDB_HOST, port: Number(process.env.CRONDB_PORT), user: process.env.CRONDB_USER,
  password: process.env.CRONDB_PASSWORD, database: process.env.CRONDB_DATABASE, connectionLimit: 10,
});
const setupPool = mysql.createPool({
  host: process.env.CRONDB_HOST, port: Number(process.env.CRONDB_PORT), ...setupUser,
  database: process.env.CRONDB_DATABASE, connectionLimit: 2,
});
const dbQuery = (sql, params) => db.getCronPool().query(sql, params);
const deps = {
  audit: createAuditStore(dbQuery), consume: createConsumer(dbQuery), reverify: reverifyCapability,
  checkDynamic: createDynamicCheck(),
  loadOverrides: async (ctx) => (await loadScopedDbOverridesStrict(ctx.agent_view_id)).overrides,
  log: () => {}, endpoint: 'mcp',
};
// The gateway reads its limits from the module config: the private range opens for the fixture.
const baseContext = {
  log: () => {}, db,
  playwright: { getClient: async () => null, getTools: async () => [], getState: () => ({}), getViewport: () => ({}) },
};

const sessions = new Map();
const fixture = await startFixtureServer();
const out = [];
try {
  for (const step of steps) {
    if (step.state) {
      Object.assign(fixture.state, step.state);
      out.push(null);
    } else if (step.point) {
      await setupPool.query('UPDATE mcp_connector SET url = ? WHERE id = ?', [fixture.url, step.point]);
      out.push(null);
    } else if (step.sql) {
      await setupPool.query(step.sql, step.args ?? []);
      out.push(null);
    } else if (step.sync) {
      out.push(await syncConnector({
        pool, connectorId: step.sync, decrypt, convert: jsonSchemaToZod, retryDelayMs: 0, fetchImpl: fetch,
        timeoutMs: 2000, log: () => {},
      }));
    } else if (step.open) {
      const authContext = (await verifyCapability(step.token, { endpoint: 'mcp' }))?.context;
      const server = { server: {}, tool: () => {}, registerTool: () => {} };
      const registration = await buildRegistration(server, authContext, { context: baseContext, dbQuery });
      sessions.set(step.open, { authContext, server, registration });
      out.push(authContext ? `open ${[...registration.tools.keys()].join(',')}` : 'refused');
    } else if (step.call) {
      const s = sessions.get(step.call);
      const result = await executeTool(s.authContext, step.tool, step.args ?? {}, {
        ...deps, loadRegistry: async () => s.registration,
      });
      out.push({ ok: result.ok, code: result.error?.code ?? null, message: result.error?.message ?? null,
        text: result.result?.content?.[0]?.text ?? null });
    } else if (step.close) {
      await sessions.get(step.close).server.server.onclose?.();
      out.push(null);
    }
  }
  process.stdout.write(`${JSON.stringify({
    out, calls: fixture.state.calls.length, initializes: fixture.state.requests.filter((r) => r.method === 'initialize').length,
  })}\n`);
} finally {
  await fixture.close();
  await pool.end();
  await setupPool.end();
  await db.getCronPool().end();
}
