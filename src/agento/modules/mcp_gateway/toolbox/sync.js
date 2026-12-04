import { createHash } from 'node:crypto';
import { canonical, contractHash, describeTool, plainText, WORST_CASE_LABELS } from './discovery.js';
import { deriveToolName } from './names.js';
import { createEgress } from './egress.js';
import { connectorHeaders, containsSecret, classifyError, listUpstreamTools, UpstreamError } from './upstream.js';

const MODULE = 'mcp_gateway';
const SOURCE = `module:${MODULE}`;
// Bounds (plan §6, CODE-8, SCL-1): present tools of all connectors, and absent rows of one connector.
export const MAX_PRESENT_TOOLS = 500;
export const MAX_ABSENT_TOOLS = 500;
// One named lock orders every write that counts the shared tool limit; the sync of one connector
// holds it only from its transaction start to its commit. Waiting is bounded (SCL-1).
const LIMIT_LOCK = 'mcp_tool_limit';
const LIMIT_LOCK_WAIT_S = 30;
const MAX_LAST_ERROR = 500;
const TRANSIENT = new Set(['connector_unavailable']);

const sha1 = (text) => createHash('sha1').update(text, 'utf8').digest('hex');
const byteOrder = (a, b) => Buffer.compare(Buffer.from(a, 'utf8'), Buffer.from(b, 'utf8'));
const json = (value) => (value === null || value === undefined ? null : JSON.stringify(value));
const asJson = (value) => (typeof value === 'string' ? JSON.parse(value) : value);

class SyncFailure extends Error {
  constructor(code, detail = null) {
    super(code);
    this.code = code;
    this.detail = detail;
  }
}

/** The master switch row of a connector (plan §2): a declaration with no handler. */
function masterDefinition(connector) {
  const description = `${connector.name} connector master switch`;
  const inputSchema = { type: 'object' };
  return { description, inputSchema, contractHash: contractHash({ description, title: null, inputSchema }) };
}

/**
 * What `last_error` says after a sync that registered every tool it could: the tools it left out and why,
 * as counts and plain names only (SEC-6).
 */
function summarize(skipped) {
  if (!skipped.length) return null;
  const byReason = new Map();
  for (const { remoteName, reason } of skipped) {
    byReason.set(reason, [...(byReason.get(reason) ?? []), remoteName]);
  }
  const text = [...byReason].map(([reason, names]) => `${plainText(reason)}: ${names.slice(0, 3).map((n) => plainText(n)).join(', ')}${
    names.length > 3 ? ` (+${names.length - 3})` : ''}`).join('; ');
  return `unsupported: ${text}`.slice(0, MAX_LAST_ERROR);
}

/**
 * Turn what the upstream offers into the rows of this sync (plan §3, §4). Pure but for `taken`, the
 * set of tool names that rows of other tools hold.
 */
export function planSync(connector, offered, existing, taken, convert) {
  const known = new Map(existing.map((row) => [row.remote_name, row]));
  const skipped = [];
  const seen = new Set();
  const wanted = [];
  // Deterministic: the exact upstream names in byte order, so a collision always has one loser.
  for (const raw of offered) {
    const tool = describeTool(raw, convert);
    if (tool.reason) skipped.push(tool);
    else if (seen.has(tool.remoteName)) skipped.push({ remoteName: tool.remoteName, reason: 'duplicate' });
    else {
      seen.add(tool.remoteName);
      wanted.push(tool);
    }
  }
  wanted.sort((a, b) => byteOrder(a.remoteName, b.remoteName));
  const claimed = new Set(existing.map((row) => row.tool_name));
  const tools = [];
  for (const tool of wanted) {
    const row = known.get(tool.remoteName);
    if (row) {
      tools.push({ ...tool, toolName: row.tool_name, row });
      continue;
    }
    const toolName = deriveToolName(connector.identifier, tool.remoteName);
    if (claimed.has(toolName) || taken.has(toolName)) {
      skipped.push({ remoteName: tool.remoteName, reason: 'collision' });
      continue;
    }
    claimed.add(toolName);
    tools.push({ ...tool, toolName, row: null });
  }
  const offeredNames = new Set(tools.map((t) => t.remoteName));
  const gone = existing.filter((row) => row.present && !offeredNames.has(row.remote_name));
  return { tools, skipped, gone };
}

async function readConnector(conn, id) {
  const [[row]] = await conn.query(
    'SELECT id, identifier, name, url, auth_type, config_revision, synced_revision, public_headers, secret_headers, last_synced_at '
    + 'FROM mcp_connector WHERE id = ?', [id]);
  return row ? { ...row, public_headers: asJson(row.public_headers) } : null;
}

async function recordFailure(conn, connector, code) {
  // Only the revision this sync read may take the status: a newer config owns the row (plan §4).
  const status = connector.last_synced_at && TRANSIENT.has(code) ? 'degraded' : 'error';
  await conn.query(
    'UPDATE mcp_connector SET status = ?, last_error = ? WHERE id = ? AND config_revision = ?',
    [status, code, connector.id, connector.config_revision]);
}

async function discover(connector, { listTools, fetchImpl, egressConfig, timeoutMs, retryDelayMs, decrypt }) {
  const { headers, secrets } = connectorHeaders(connector, decrypt);
  const budget = { used: 0, exceeded: false };      // one byte budget for both attempts (CODE-8)
  // The guarded fetch (plan §6): built from the config unless a caller passes its own seam (a test).
  // With neither, `listTools` has no fetch and refuses: there is no unguarded default.
  const egress = fetchImpl || !egressConfig ? null : createEgress({
    ...egressConfig,
    hasCredential: connector.auth_type !== 'none' || Boolean(connector.secret_headers),
  });
  const useFetch = fetchImpl ?? egress?.fetch;
  let lastCode = 'connector_unavailable';
  try {
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const found = await listTools(connector.url, headers, { fetchImpl: useFetch, timeoutMs, budget });
        // The whole decoded payload, before normalization, persistence or logging (plan §6, SEC-1).
        if (containsSecret(found, secrets)) throw new UpstreamError('connector_snapshot_rejected');
        return found;
      } catch (err) {
        lastCode = classifyError(err);
        if (!TRANSIENT.has(lastCode) || attempt === 1) break;
        await new Promise((resolve) => setTimeout(resolve, retryDelayMs));
      }
    }
  } finally {
    await egress?.close();
  }
  throw new SyncFailure(lastCode);
}

/** The rows one sync writes, in one transaction. The caller holds `LIMIT_LOCK`, so no other sync counts the shared limit meanwhile. */
async function persist(conn, connector, found, plan, now, convert) {
  // The target row, by id: its lock stops a config write, whatever the number of connectors.
  const [[live]] = await conn.query('SELECT config_revision FROM mcp_connector WHERE id = ? FOR UPDATE', [connector.id]);
  if (!live || live.config_revision !== connector.config_revision) throw new SyncFailure('connector_changed');

  const master = masterDefinition(connector);
  const [rows] = await conn.query(
    'SELECT mt.id, mt.tool_name, mt.contract_hash, mt.present, ct.remote_name, ct.annotations '
    + 'FROM module_tool mt LEFT JOIN mcp_connector_tool ct ON ct.module_tool_id = mt.id '
    + 'WHERE mt.module = ? AND (mt.tool_name = ? OR ct.connector_id = ?) ORDER BY mt.id FOR UPDATE',
    [MODULE, connector.identifier, connector.id]);
  const masterRow = rows.find((r) => r.tool_name === connector.identifier && r.remote_name === null) ?? null;
  const existing = rows.filter((r) => r !== masterRow);

  // Plan on the locked rows: they, not the unlocked read, decide what is new. The names a new tool
  // wants are read under lock, so a collision with another row is decided on the same snapshot.
  const wanted = planSync(connector, plan.offered, existing, new Set(), convert).tools.filter((t) => !t.row).map((t) => t.toolName);
  const [taken] = wanted.length
    ? await conn.query('SELECT tool_name FROM module_tool WHERE tool_name IN (?) FOR UPDATE', [wanted])
    : [[]];
  const final = planSync(connector, plan.offered, existing, new Set(taken.map((r) => r.tool_name)), convert);

  const [[{ other }]] = await conn.query(
    'SELECT COUNT(*) AS other FROM module_tool mt JOIN mcp_connector_tool ct ON ct.module_tool_id = mt.id '
    + 'WHERE mt.present = 1 AND ct.connector_id <> ?', [connector.id]);
  if (other + final.tools.length > MAX_PRESENT_TOOLS) throw new SyncFailure('connector_tool_limit');
  const absentAfter = existing.filter((r) => !r.present).length + final.gone.length
    - final.tools.filter((t) => t.row && !t.row.present).length;
  if (absentAfter > MAX_ABSENT_TOOLS) throw new SyncFailure('connector_absent_limit');

  const [catalog] = await conn.query(
    'SELECT tool_name, contract_hash, reviewed_hash, present FROM tool_catalog WHERE source = ? AND tool_name IN (?) FOR UPDATE',
    [SOURCE, [connector.identifier, ...existing.map((r) => r.tool_name), ...final.tools.map((t) => t.toolName)]]);
  const catalogOf = new Map(catalog.map((c) => [c.tool_name, c]));
  const toolset = `connector_${connector.identifier}`;
  const labels = JSON.stringify(WORST_CASE_LABELS);

  // The master switch: no handler, so no review (its catalog row is always approved).
  let masterId = masterRow?.id;
  if (!masterRow) {
    try {
      const [res] = await conn.query(
        'INSERT INTO module_tool (module, tool_name, toolset, description, input_schema, requires, default_labels, present, contract_hash) '
        + "VALUES (?, ?, ?, ?, ?, NULL, '[]', 1, ?)",
        [MODULE, connector.identifier, toolset, master.description, JSON.stringify(master.inputSchema), master.contractHash]);
      masterId = res.insertId;
    } catch (err) {
      if (err?.code === 'ER_DUP_ENTRY') throw new SyncFailure('connector_name_conflict');
      throw err;
    }
  } else if (masterRow.contract_hash !== master.contractHash || !masterRow.present) {
    await conn.query('UPDATE module_tool SET description = ?, contract_hash = ?, present = 1 WHERE id = ?',
      [master.description, master.contractHash, masterId]);
  }
  await upsertCatalog(conn, catalogOf.get(connector.identifier), {
    toolName: connector.identifier, toolset, description: master.description, labels: '[]',
    hash: master.contractHash, present: 1, review: 'approve',
  });

  const seenAt = now;
  for (const tool of final.tools) {
    const { row } = tool;
    const cat = catalogOf.get(tool.toolName);
    let id = row?.id;
    let review;
    if (!row) {
      const [res] = await conn.query(
        'INSERT INTO module_tool (module, tool_name, toolset, description, input_schema, requires, default_labels, present, contract_hash) '
        + 'VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)',
        [MODULE, tool.toolName, toolset, tool.description, JSON.stringify(tool.inputSchema), connector.identifier, labels, tool.contractHash]);
      id = res.insertId;
      review = 'approve';           // first discovery counts as reviewed (S27)
      await conn.query(
        'INSERT INTO mcp_connector_tool (module_tool_id, connector_id, remote_name, title, output_schema, annotations, first_seen_at, last_seen_at) '
        + 'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        [id, connector.id, tool.remoteName, tool.title, json(tool.outputSchema), json(tool.annotations), seenAt, seenAt]);
    } else {
      const changed = row.contract_hash !== tool.contractHash;
      // A missing catalog row of a known tool is repaired closed: never approved by a repair.
      // `synced_revision` NULL: the origin changed and no sync from the new origin has succeeded yet. An approval
      // given meanwhile covered the old origin's definition, so it is revoked even if the definition is equal (S11).
      review = changed || connector.synced_revision === null ? 'revoke' : (cat ? 'keep' : 'revoke');
      await conn.query(
        'UPDATE module_tool SET description = ?, input_schema = ?, contract_hash = ?, present = 1 WHERE id = ?',
        [tool.description, JSON.stringify(tool.inputSchema), tool.contractHash, id]);
      const before = row.annotations === null ? null : canonical(asJson(row.annotations));
      const annotationsChanged = before !== (tool.annotations === null ? null : canonical(tool.annotations));
      await conn.query(
        'UPDATE mcp_connector_tool SET title = ?, output_schema = ?, annotations = ?, last_seen_at = ?, '
        + 'annotations_changed_at = IF(?, ?, annotations_changed_at) WHERE module_tool_id = ?',
        [tool.title, json(tool.outputSchema), json(tool.annotations), seenAt, annotationsChanged ? 1 : 0, seenAt, id]);
    }
    await upsertCatalog(conn, cat, {
      toolName: tool.toolName, toolset, description: tool.description, labels, hash: tool.contractHash, present: 1, review,
    });
  }
  if (final.gone.length) {
    const ids = final.gone.map((r) => r.id);
    await conn.query('UPDATE module_tool SET present = 0 WHERE id IN (?)', [ids]);
    await conn.query('UPDATE tool_catalog SET present = 0 WHERE source = ? AND tool_name IN (?)',
      [SOURCE, final.gone.map((r) => r.tool_name)]);
  }
  await conn.query(
    'UPDATE mcp_connector SET status = ?, last_error = ?, synced_revision = ?, server_info = ?, protocol_version = ?, '
    + 'last_connected_at = ?, last_synced_at = ? WHERE id = ?',
    ['connected', summarize(final.skipped), connector.config_revision, json(found.serverInfo),
      found.protocolVersion, now, now, connector.id]);
  return final;
}

/**
 * One catalog row beside a `module_tool` row, in the same transaction (plan §4). `review`: `approve`
 * sets `reviewed_hash` to the live hash, `revoke` clears it and bumps `revision` (a form opened on the
 * old contract gets the 409), `keep` leaves it. The label overrides are rows of another table: they stay.
 */
async function upsertCatalog(conn, current, { toolName, toolset, description, labels, hash, present, review }) {
  if (!current) {
    await conn.query(
      'INSERT INTO tool_catalog (source, tool_name, alias, toolset, description, default_labels, contract_hash, reviewed_hash, revision, present) '
      + 'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)',
      [SOURCE, toolName, toolName, toolset, description, labels, hash, review === 'approve' ? hash : null, present]);
    return;
  }
  const reviewed = review === 'approve' ? hash : (review === 'revoke' ? null : current.reviewed_hash);
  const bump = review === 'revoke' || current.contract_hash !== hash ? 1 : 0;
  await conn.query(
    'UPDATE tool_catalog SET alias = ?, toolset = ?, description = ?, default_labels = ?, contract_hash = ?, '
    + 'reviewed_hash = ?, revision = revision + ?, present = ? WHERE source = ? AND tool_name = ?',
    [toolName, toolset, description, labels, hash, reviewed, bump, present, SOURCE, toolName]);
}

/**
 * Read the upstream tools of one connector and write them as `module_tool` rows (plan §4, §6). Returns
 * `{ ok: true, added, changed, gone, skipped }` or `{ ok: false, code }`. A failed sync changes no tool
 * row (the last snapshot stays) and records a code on the connector. Neither the result nor `log`
 * holds a header value.
 *
 * Egress: `egressConfig` (`{ allowedPrivateHosts, connectTimeoutMs }`) builds the guarded
 * fetch; `fetchImpl` replaces it (a test seam only). With neither, the sync fails closed.
 * `convert` is the toolbox's schema converter: with none, every tool is `unsupported: converter` (fail closed).
 * Seams: `listTools`, `fetchImpl`, `decrypt` (the toolbox's
 * decryptor; none means no secret can be read), `now`.
 */
export async function syncConnector({
  pool, connectorId, listTools = listUpstreamTools, fetchImpl, egressConfig, decrypt, convert, timeoutMs, retryDelayMs = 1000,
  now = () => new Date(), log = () => {},
}) {
  const conn = await pool.getConnection();
  const held = new Set();     // the named locks this connection holds
  let broken = false;         // a lock that cannot be released: the connection must not go back to the pool
  const acquire = async (name, waitS) => {
    const [[{ got }]] = await conn.query('SELECT GET_LOCK(?, ?) AS got', [name, waitS]);
    if (got === 1) held.add(name);
    return got === 1;
  };
  // Named locks are per connection and stay on it. A release that fails leaves the lock on a pooled
  // connection that other syncs would wait for, so that connection is destroyed (its end frees the lock).
  const release = async (name) => {
    if (!held.has(name)) return;
    try {
      const [[{ freed }]] = await conn.query('SELECT RELEASE_LOCK(?) AS freed', [name]);
      if (freed !== 1) broken = true;
    } catch {
      broken = true;
    }
    held.delete(name);
  };
  let connector = null;
  try {
    if (!(await acquire(`mcp_sync:${connectorId}`, 0))) return { ok: false, code: 'sync_in_progress' };
    connector = await readConnector(conn, connectorId);
    if (!connector) return { ok: false, code: 'connector_not_found' };
    try {
      const found = await discover(connector, { listTools, fetchImpl, egressConfig, timeoutMs, retryDelayMs, decrypt });
      if (!(await acquire(LIMIT_LOCK, LIMIT_LOCK_WAIT_S))) throw new SyncFailure('sync_in_progress');
      let final;
      try {
        await conn.query('START TRANSACTION');
        final = await persist(conn, connector, found, { offered: found.tools }, now(), convert);
        await conn.query('COMMIT');
      } catch (err) {
        await conn.query('ROLLBACK').catch(() => {});
        throw err;
      } finally {
        await release(LIMIT_LOCK);
      }
      log('sync', 'OK', `connector ${connector.identifier} synced`);
      return {
        ok: true,
        added: final.tools.filter((t) => !t.row).length,
        changed: final.tools.filter((t) => t.row && t.row.contract_hash !== t.contractHash).length,
        gone: final.gone.length,
        skipped: final.skipped.map(({ remoteName, reason }) => ({ remoteName, reason })),
      };
    } catch (err) {
      const code = err instanceof SyncFailure ? err.code : classifyError(err);
      // A newer config owns the row: its own sync will record the outcome.
      if (code !== 'connector_changed' && code !== 'sync_in_progress') await recordFailure(conn, connector, code);
      log('sync', 'ERROR', `connector ${connector.identifier} sync failed: ${code}`);
      return { ok: false, code };
    }
  } finally {
    for (const name of [...held]) await release(name);
    if (broken) conn.destroy();
    else conn.release();
  }
}

/**
 * The connector `test` (plan §6): initialize and read `tools/list`, write the status and the server identity, and
 * return metadata only: no tool is stored. A header value is never in the result or in a log. Returns
 * `{ ok: true, toolCount, serverInfo, protocolVersion }` or `{ ok: false, code }`.
 */
export async function testConnector({
  pool, connectorId, listTools = listUpstreamTools, fetchImpl, egressConfig, decrypt, timeoutMs, retryDelayMs = 1000,
  now = () => new Date(), log = () => {},
}) {
  const conn = await pool.getConnection();
  let connector = null;
  try {
    connector = await readConnector(conn, connectorId);
    if (!connector) return { ok: false, code: 'connector_not_found' };
    try {
      const found = await discover(connector, { listTools, fetchImpl, egressConfig, timeoutMs, retryDelayMs, decrypt });
      // Only the revision this test read may take the status: a newer config owns the row.
      await conn.query(
        // A good test clears a failure, never the sync's note on skipped tools (a connected row's `last_error`).
        // MySQL assigns left to right: `last_error` reads the old `status`, so it comes first.
        'UPDATE mcp_connector SET last_error = IF(status = \'connected\', last_error, NULL), status = ?, server_info = ?, '
        + 'protocol_version = ?, last_connected_at = ? '
        + 'WHERE id = ? AND config_revision = ?',
        ['connected', json(found.serverInfo), found.protocolVersion, now(), connector.id, connector.config_revision]);
      return { ok: true, toolCount: found.tools.length, serverInfo: found.serverInfo, protocolVersion: found.protocolVersion };
    } catch (err) {
      const code = err instanceof SyncFailure ? err.code : classifyError(err);
      await recordFailure(conn, connector, code);
      log('test', 'ERROR', `connector ${connector.identifier} test failed: ${code}`);
      return { ok: false, code };
    }
  } finally {
    conn.release();
  }
}
