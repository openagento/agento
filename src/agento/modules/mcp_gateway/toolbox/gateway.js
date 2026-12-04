// The call path of the gateway (plan §6): one tool of a connector is one `module_tool` row, and a call
// goes to the remote server through a per-session client. The dispatcher has already checked the
// capability, the enablement, the ceiling, the review and `dynamicToolGate` for this call, so the handler
// trusts only what the gate returned (`extra.dynamicGate`), never an argument.
import { AsyncLocalStorage } from 'node:async_hooks';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { ResultSchema } from '@modelcontextprotocol/sdk/types.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import { boundedFetch, createEgress } from './egress.js';
import { UpstreamError } from './errors.js';
import { closedRoot } from './discovery.js';
import { classifyError, connectorHeaders, containsSecret, safeResult } from './upstream.js';

const MODULE = 'mcp_gateway';
// At most this many upstream clients per agent session (plan §6, SCL-1): the next one gets `connector_busy`.
export const MAX_SESSION_CLIENTS = 8;
const MAX_CONNECT_ATTEMPTS = 2;

// ---- the gate (plan §1) -----------------------------------------------------------------------

const CONNECTOR_SQL =
  'SELECT c.id, c.config_revision, c.synced_revision, c.url, c.auth_type, c.public_headers, c.secret_headers, t.remote_name '
  + 'FROM mcp_connector c LEFT JOIN mcp_connector_tool t ON t.connector_id = c.id AND t.module_tool_id = ? '
  + 'WHERE c.identifier = ? LIMIT 2';

const asJson = (value) => (typeof value === 'string' ? JSON.parse(value) : value);

/**
 * The module's per-call gate. A tool is usable only while its connector exists and its last sync is of the
 * current config (`synced_revision = config_revision`). Returns what the handler needs, read in the same
 * snapshot as the review, or `null`. A master row (no `__`) has no remote name.
 */
export async function dynamicToolGate(row, query) {
  const callable = row.tool_name.includes('__');
  const [rows] = await query(CONNECTOR_SQL, [row.id, row.requires ?? row.tool_name]);
  if (rows.length !== 1) return null;
  const c = rows[0];
  if (c.synced_revision === null || Number(c.synced_revision) !== Number(c.config_revision)) return null;
  if (callable && typeof c.remote_name !== 'string') return null;
  return {
    connectorId: Number(c.id), configRevision: Number(c.config_revision), url: c.url, authType: c.auth_type,
    publicHeaders: asJson(c.public_headers) ?? {}, secretHeaders: c.secret_headers ?? null, remoteName: c.remote_name ?? null,
  };
}

/**
 * The same rule for a batch: two reads however many tools, so a registry build does not grow with the
 * tool count (SCL-1). Returns the set of accepted tool names.
 */
dynamicToolGate.many = async (rows, query) => {
  if (!rows.length) return new Set();
  const [live] = await query('SELECT identifier FROM mcp_connector WHERE synced_revision = config_revision');
  const synced = new Set(live.map((r) => r.identifier));
  const ids = rows.filter((r) => r.tool_name.includes('__')).map((r) => r.id);
  // A tool is bound to ONE connector: the binding must be the connector its `requires` names, as the per-call join says.
  const bound = new Map();
  if (ids.length) {
    const [found] = await query(
      'SELECT t.module_tool_id, c.identifier FROM mcp_connector_tool t JOIN mcp_connector c ON c.id = t.connector_id '
      + 'WHERE t.module_tool_id IN (?)', [ids]);
    for (const r of found) bound.set(Number(r.module_tool_id), r.identifier);
  }
  return new Set(rows
    .filter((r) => {
      const owner = r.requires ?? r.tool_name;
      return synced.has(owner) && (!r.tool_name.includes('__') || bound.get(Number(r.id)) === owner);
    })
    .map((r) => r.tool_name));
};

// ---- limits -----------------------------------------------------------------------------------

const positive = (value, fallback) => (Number.isInteger(Number(value)) && Number(value) > 0 ? Number(value) : fallback);

/** The limits of this call, read from the module config the toolbox resolved (plan §6). */
export function readLimits(config = {}) {
  return {
    connectMs: positive(config['limits/connect_timeout_s'], 10) * 1000,
    callMs: positive(config['limits/call_timeout_s'], 60) * 1000,
    maxConcurrent: positive(config['limits/max_concurrent_per_connector'], 10),
    maxResultBytes: positive(config['limits/max_result_bytes'], 1_048_576),
    allowedPrivateHosts: typeof config['network/allowed_private_hosts'] === 'string' ? config['network/allowed_private_hosts'] : '',
  };
}

/** What the discovery and the test need to build their guarded fetch, from the same limits (plan §6). */
export function egressConfigOf(config = {}) {
  const limits = readLimits(config);
  return {
    egressConfig: {
      allowedPrivateHosts: limits.allowedPrivateHosts,
      connectTimeoutMs: limits.connectMs,
    },
    timeoutMs: positive(config['limits/discovery_timeout_s'], 30) * 1000,
  };
}

// Calls in flight per connector, process wide (plan §6). An entry exists only while a call runs, so the
// map never holds more than the calls in flight.
const inflight = new Map();

/** Take a place, or `false` when the connector is full. No queue. */
function acquire(connectorId, max) {
  const n = inflight.get(connectorId) ?? 0;
  if (n >= max) return false;
  inflight.set(connectorId, n + 1);
  return true;
}

function release(connectorId) {
  const n = (inflight.get(connectorId) ?? 1) - 1;
  if (n <= 0) inflight.delete(connectorId);
  else inflight.set(connectorId, n);
}

/** For tests: the number of connectors with a call in flight. */
export const inflightSize = () => inflight.size;

// ---- one upstream client ----------------------------------------------------------------------

// The byte budget of the call that runs in this async context. `boundedFetch` reads it per request.
const callBudget = new AsyncLocalStorage();

/**
 * Open a client for one connector. It owns one egress (its own pooled sockets), so closing the entry frees
 * every socket. The optional SSE GET is answered 405 locally: no long-lived stream per client (CODE-8).
 */
async function openEntry(gate, limits, decrypt) {
  const { headers, secrets } = connectorHeaders({
    public_headers: gate.publicHeaders, secret_headers: gate.secretHeaders, auth_type: gate.authType,
  }, decrypt);
  const egress = createEgress({
    allowedPrivateHosts: limits.allowedPrivateHosts,
    hasCredential: gate.authType !== 'none' || Boolean(gate.secretHeaders),
    connectTimeoutMs: limits.connectMs,
  });
  const bounded = boundedFetch(egress.fetch, () => callBudget.getStore() ?? { used: 0, exceeded: false }, limits.maxResultBytes);
  let target;
  try { target = new URL(gate.url); } catch { await egress.close(); throw new UpstreamError('connector_config_invalid'); }
  const transport = new StreamableHTTPClientTransport(target, {
    requestInit: { headers, redirect: 'manual' },
    reconnectionOptions: { maxRetries: 0, initialReconnectionDelay: 1000, maxReconnectionDelay: 1000, reconnectionDelayGrowFactor: 1 },
    fetch: (input, init) => {
      if (String(init?.method ?? 'GET').toUpperCase() === 'GET') return Promise.resolve(new Response(null, { status: 405 }));
      return bounded(input, { ...init, redirect: 'manual' });
    },
  });
  const client = new Client({ name: 'agento-gateway', version: '1.0.0' });
  try {
    await callBudget.run({ used: 0, exceeded: false }, () => client.connect(transport, { signal: AbortSignal.timeout(limits.connectMs) }));
  } catch (err) {
    await client.close().catch(() => {});
    await egress.close();
    throw err;
  }
  return { client, egress, secrets, revision: gate.configRevision, policy: policyKey(limits), users: 0, retired: false, closed: false };
}

/**
 * The settings a client was opened with and that decide what it may reach or return (SEC-9): the egress policy
 * and the limits it bakes in. A client is reused only while this key and the connector revision are unchanged.
 */
const policyKey = (limits) => JSON.stringify([
  limits.allowedPrivateHosts, limits.connectMs, limits.maxResultBytes,
]);

const closeEntry = async (entry) => {
  if (entry.closed) return;
  entry.closed = true;
  await entry.client.close().catch(() => {});
  await entry.egress.close();
};

const MAX_RETRY_AFTER_S = 3600;

/**
 * The 429 text. `Retry-After` is upstream text (SEC-1): it is parsed to a bounded integer and printed from the
 * number, and a number that is a form of a secret (a digits-only credential) is left out.
 */
function withRetryAfter(code, header, secrets) {
  if (typeof header !== 'string' || !/^\d{1,6}$/.test(header)) return code;
  const seconds = Math.min(Number(header), MAX_RETRY_AFTER_S);
  return containsSecret(String(seconds), secrets) || containsSecret(header, secrets) ? code : `${code}: retry after ${seconds} s`;
}

// `reason` is the fixed code an invoke caller gets (the REST route drops the body, which can carry more text).
const failure = (text, reason = text) => ({ content: [{ type: 'text', text }], isError: true, reason });
const TOO_LARGE = 'result_too_large';

/** `register` runs once per agent session (a new `McpServer` each), so the client map lives in this closure. */
export function register(server, context) {
  const { moduleConfigs, jsonSchemaToZod, jsonSchemaToZodShape, loadModuleConfigs, decrypt, isToolEnabled, log } = context;
  const rows = (context.dynamicTools ?? []).filter((r) => r.module === MODULE && r.tool_name.includes('__'));
  if (!rows.length) return;

  // connector id -> { entry } | { opening: Promise }
  const sessions = new Map();
  // EVERY client of this session, active or superseded, until it is closed: `closeAll` must reach each one.
  const all = new Set();
  const close = async (entry) => { all.delete(entry); await closeEntry(entry); };
  let closed = false;
  // A session-less server (the invoke route builds a stub with no `.server`): close the client after the call.
  const ephemeral = !server.server;

  async function closeAll() {
    closed = true;
    const slots = [...sessions.values()];
    sessions.clear();
    // A client still opening joins `all` when it is open: wait for it, then close the whole set.
    await Promise.all(slots.map((slot) => slot.opening?.catch(() => null)));
    await Promise.all([...all].map(close));
  }
  if (server.server) {
    const previous = server.server.onclose;
    server.server.onclose = () => {
      previous?.();
      closeAll().catch(() => {});
    };
  }

  /**
   * The client of this gate: reused while the revision and the policy key are the same, otherwise opened again.
   * The slot is read again after every await and replaced in the same tick it is read, so a client that a
   * concurrent call opened (or a policy that changed while it opened) is closed, never left outside the map.
   */
  async function clientFor(gate, limits) {
    return findClient(gate, limits);
  }

  // A client is taken in the same tick it is chosen: a supersede then waits for the call that holds it.
  const take = (entry) => { entry.users++; return entry; };

  /** A superseded client closes at once when no call uses it, else when its last call ends. */
  async function retire(entry) {
    entry.retired = true;
    if (entry.users === 0) await close(entry);
  }

  async function findClient(gate, limits) {
    const policy = policyKey(limits);
    const fits = (entry) => !entry.retired && entry.revision === gate.configRevision && entry.policy === policy;
    for (;;) {
      if (closed) throw new UpstreamError('connector_unavailable');
      const slot = sessions.get(gate.connectorId);
      if (slot?.entry && fits(slot.entry)) return take(slot.entry);
      if (slot?.opening) {
        const entry = await slot.opening;   // a failed opening throws to every waiter
        if (fits(entry)) return take(entry);
        continue;                           // read the slot again: it now holds that entry, which is superseded
      }
      if (!slot && sessions.size >= MAX_SESSION_CLIENTS) throw new UpstreamError('connector_busy');
      // The session is reopened once, and only here, before any request of the call was sent (plan §6).
      const opening = (async () => {
        let lastErr;
        for (let attempt = 0; attempt < MAX_CONNECT_ATTEMPTS; attempt++) {
          try { const opened = await openEntry(gate, limits, decrypt); all.add(opened); return opened; } catch (err) {
            lastErr = err;
            if (classifyError(err) !== 'connector_unavailable') break;
          }
        }
        throw lastErr;
      })();
      opening.catch(() => {});   // the failure is thrown below; closing the old client must not leave it unhandled
      const placeholder = { opening };
      sessions.set(gate.connectorId, placeholder);   // in the tick of the read: no second opener can slip in
      if (slot?.entry) await retire(slot.entry);
      try {
        const entry = await opening;
        if (closed) { await close(entry); throw new UpstreamError('connector_unavailable'); }
        if (sessions.get(gate.connectorId) === placeholder) sessions.set(gate.connectorId, { entry });
        else { await retire(entry); continue; }   // superseded while it opened: close it and start over
        return take(entry);
      } catch (err) {
        if (sessions.get(gate.connectorId) === placeholder) sessions.delete(gate.connectorId);
        throw err;
      }
    }
  }

  async function dropEntry(gate, entry) {
    const slot = sessions.get(gate.connectorId);
    if (slot?.entry === entry) sessions.delete(gate.connectorId);
    await close(entry);
  }

  async function call(gate, args, limits) {
    const entry = await clientFor(gate, limits);
    try {
      return await callOn(entry, gate, args, limits);
    } finally {
      entry.users--;
      if (entry.retired && entry.users === 0) await close(entry);
    }
  }

  async function callOn(entry, gate, args, limits) {
    const budget = { used: 0, exceeded: false, redirected: false, retryAfter: null };
    try {
      // `tools/call` is sent once and never retried (plan §6): the remote tool may have run.
      // The loose `ResultSchema`, not `CallToolResultSchema`: the SDK would reject the WHOLE result for one unknown block.
      // `safeResult` then checks every block and replaces only the bad one.
      const result = await callBudget.run(budget, () => entry.client.request(
        { method: 'tools/call', params: { name: gate.remoteName, arguments: args } }, ResultSchema,
        { signal: AbortSignal.timeout(limits.callMs), timeout: limits.callMs },
      ));
      if (budget.exceeded) { await dropEntry(gate, entry); return failure('result too large', TOO_LARGE); }
      const safe = safeResult(result, entry.secrets);
      // Redaction can grow a result (a short secret becomes the longer marker): the limit holds for what is returned.
      if (Buffer.byteLength(JSON.stringify(safe)) > limits.maxResultBytes) return failure('result too large', TOO_LARGE);
      return safe;
    } catch (err) {
      await dropEntry(gate, entry);
      if (budget.exceeded) return failure('result too large', TOO_LARGE);
      const code = budget.redirected ? 'connector_redirect_refused' : classifyError(err);
      return failure(code === 'connector_rate_limited' ? withRetryAfter(code, budget.retryAfter, entry.secrets) : code, code);
    }
  }

  for (const row of rows) {
    if (isToolEnabled && !isToolEnabled(row.tool_name)) continue;
    // ONE schema path: the dispatcher validates with `argumentSchema` (root rules kept); the listing uses the
    // shape of the same schema. A schema the converter cannot enforce is not registered (SEC-9).
    let shape;
    let argumentSchema;
    try {
      const schema = closedRoot(row.input_schema);
      argumentSchema = jsonSchemaToZod(schema);
      shape = jsonSchemaToZodShape(schema);
    } catch {
      log?.(row.tool_name, 'WARN', 'input schema is not supported; the tool is not registered');
      continue;
    }
    server.tool(row.tool_name, row.description, shape, async (args, extra) => {
      const gate = extra?.dynamicGate;
      if (!gate?.remoteName) return failure('connector_unavailable');
      // The policy is read again on EVERY call: a revoked allow-list entry or approval ends the next call (SEC-9).
      let current;
      try { current = loadModuleConfigs ? await loadModuleConfigs() : moduleConfigs; } catch { return failure('connector_unavailable'); }
      const limits = readLimits(current?.[MODULE]);
      if (!acquire(gate.connectorId, limits.maxConcurrent)) return failure('connector_busy');
      try {
        return await call(gate, args, limits);
      } catch (err) {
        return failure(classifyError(err));
      } finally {
        release(gate.connectorId);
        if (ephemeral) await closeAll();
      }
    }, { argumentSchema });
  }
}
