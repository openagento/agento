// Runs the real `syncConnector` (mcp_gateway) against the integration test database and a real MCP
// server (the toolbox test fixture). Input on stdin: {"steps": [...]}. A step is
//   {"state": {...}}            merge into the fixture state (tools, pageSize, mode, redirectTo)
//   {"point": id}               set mcp_connector.url of that row to the fixture URL
//   {"sync": id, "times": n}    run n syncs of that connector at once (default 1)
//   {"sync": id, "also": id2} run one sync of each at once
//   {"sync": id, "fault": "start"|"release"}  the pooled connection fails START TRANSACTION, or RELEASE_LOCK of
//                               mcp_tool_limit (as a dead link would); the result also says how many connections were destroyed
//   {"sync": id, "fetch": "twice_5mib"}  a fetch seam: the first attempt reads 5 MiB then dies, the second reads 5 MiB
//   {"test": id}              run the connector test (metadata only, no tool row)
//   {"free": "<lock name>"}     1 when no connection holds that named lock, else 0 (waits 1 s for a destroy to land)
//   {"sql": "...", "args": []}  run a statement (a test makes a concurrent change this way)
// Prints one result per step: the sync results (a list), or null.
import { createRequire, register } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../src/agento');
const load = (rel) => import(pathToFileURL(path.join(root, rel)).href);
const mysql = createRequire(path.join(root, 'toolbox/package.json'))('mysql2/promise');

// The module tree sits outside the toolbox package: retry its bare imports (the MCP SDK) from the toolbox.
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
const { syncConnector, testConnector } = await load('modules/mcp_gateway/toolbox/sync.js');
const { jsonSchemaToZod } = await load('toolbox/json-schema-zod.js');
const { startFixtureServer } = await load('toolbox/tests/fixtures/mcp-test-server/server.js');
const pool = mysql.createPool({
  host: process.env.TEST_MYSQL_HOST || 'localhost', port: Number(process.env.TEST_MYSQL_PORT || 3306),
  user: process.env.TEST_MYSQL_USER || 'root', password: process.env.TEST_MYSQL_PASSWORD ?? 'cronagent_root',
  database: process.env.TEST_MYSQL_DATABASE || 'cron_agent_test', connectionLimit: 20,
});
const destroyed = { count: 0 };
// A pool whose connections fail one statement on demand, and count `destroy()` calls.
function faulty(fault) {
  return {
    async getConnection() {
      const conn = await pool.getConnection();
      return new Proxy(conn, {
        get(target, prop) {
          if (prop === 'destroy') return () => { destroyed.count += 1; return target.destroy(); };
          if (prop === 'query') {
            return (sql, args) => {
              if (fault === 'start' && sql === 'START TRANSACTION') return Promise.reject(new Error('link lost'));
              if (fault === 'release' && /RELEASE_LOCK/.test(sql) && args?.[0] === 'mcp_tool_limit') {
                return Promise.reject(new Error('link lost'));
              }
              return target.query(sql, args);
            };
          }
          const value = Reflect.get(target, prop);
          return typeof value === 'function' ? value.bind(target) : value;
        },
      });
    },
  };
}
const MIB = 1024 * 1024;
// 5 MiB of blanks; the first call then fails like a cut connection (a TypeError, as undici does).
function twice5Mib() {
  let call = 0;
  return async () => {
    call += 1;
    const dies = call === 1;
    let sent = 0;
    return new Response(new ReadableStream({
      pull(c) {
        if (sent >= 5 * MIB) { if (dies) c.error(new TypeError('terminated')); else c.close(); return; }
        sent += 256 * 1024;
        c.enqueue(new Uint8Array(256 * 1024).fill(32));
      },
    }), { headers: { 'content-type': 'application/json' } });
  };
}

const fixture = await startFixtureServer();
const logs = [];
const out = [];
try {
  for (const step of steps) {
    if (step.state) {
      Object.assign(fixture.state, step.state);
      out.push(null);
    } else if (step.point) {
      await pool.query('UPDATE mcp_connector SET url = ? WHERE id = ?', [fixture.url, step.point]);
      out.push(null);
    } else if (step.sql) {
      await pool.query(step.sql, step.args ?? []);
      out.push(null);
    } else if (step.test) {
      out.push(await testConnector({
        pool, connectorId: step.test, decrypt, retryDelayMs: 0, fetchImpl: fetch, timeoutMs: step.timeoutMs ?? 2000,
        log: (...a) => logs.push(a.join(' ')),
      }));
    } else if (step.free) {
      let free = 0;
      for (let i = 0; i < 20 && free !== 1; i++) {
        [[{ free }]] = await pool.query('SELECT IS_FREE_LOCK(?) AS free', [step.free]);
        if (free !== 1) await new Promise((resolve) => setTimeout(resolve, 100));
      }
      out.push(free);
    } else {
      const ids = step.also ? [step.sync, step.also] : Array.from({ length: step.times ?? 1 }, () => step.sync);
      out.push(await Promise.all(ids.map((connectorId) => syncConnector({
        pool: step.fault ? faulty(step.fault) : pool, connectorId, decrypt, convert: jsonSchemaToZod, retryDelayMs: 0,
        // The fixture is on loopback, which the egress guard refuses by design: the test seam is the plain fetch.
        fetchImpl: step.fetch === 'twice_5mib' ? twice5Mib() : fetch, timeoutMs: step.timeoutMs ?? 2000,
        log: (...a) => logs.push(a.join(' ')),
      }))));
    }
  }
  process.stdout.write(`${JSON.stringify({ out, logs, requests: fixture.state.requests.map((r) => r.headers), destroyed: destroyed.count })}\n`);
} finally {
  await fixture.close();
  await pool.end();
}
