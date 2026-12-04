import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { errorCategory } from './log.js';
import { getCronPool } from './db.js';
import {
  AuthConfigError, computeAuthTtls, deriveAuthContext, ENDPOINT_TRANSPORT, SINGLE_USE_KINDS,
} from './auth-context.js';

export function tokenHash(token) {
  return createHash('sha256').update(String(token)).digest('hex');
}

// Authorization: Bearer <t> is preferred (never lands in a URL or a proxy access log).
// The ?cap=<t> query param exists because MCP clients configure a bare URL and cannot
// set headers; it is why `cap` must never be echoed into any log line.
export function extractToken(req) {
  const auth = req?.headers?.authorization;
  if (typeof auth === 'string') {
    const m = auth.match(/^Bearer\s+(\S+)$/i);
    if (m) return m[1];
  }
  const q = req?.query?.cap;
  return typeof q === 'string' && q.length > 0 ? q : null;
}

// CAST(... AS CHAR) in the SQL, not String() in JS: mysql2 has already rounded a BIGINT past
// 2^53 by the time the row reaches us, so stringifying afterwards preserves the WRONG number.
// The conversion has to happen in the database. Timestamps come back as epoch seconds, so the
// lifetime checks in deriveAuthContext compare two values from one clock.
const ROW_SQL =
  'SELECT CAST(c.id AS CHAR) AS id, c.kind, c.actor, c.subject_id, c.on_behalf_of, c.agent_view_id, ' +
  'c.workspace_id, CAST(c.job_id AS CHAR) AS job_id, c.execution_id, c.app_artifact_code, ' +
  'c.app_version_id, c.app_launch_id, c.tool_ceiling, c.allowed_transports, c.source_kind, c.source_id, c.test_config, ' +
  'c.test_config IS NULL AS test_is_null, ' +
  'UNIX_TIMESTAMP(c.created_at) AS created_at, UNIX_TIMESTAMP(c.expires_at) AS expires_at, ' +
  'av.workspace_id AS agent_view_workspace_id ' +
  'FROM toolbox_capability c LEFT JOIN agent_view av ON av.id = c.agent_view_id ' +
  'WHERE c.revoked_at IS NULL AND c.expires_at > NOW() AND ';

const SELECT_BY_HASH_SQL = `${ROW_SQL}c.token_hash = ? LIMIT 1`;
const SELECT_BY_ID_SQL = `${ROW_SQL}c.id = ? LIMIT 1`;

// mysql2 parses a JSON column by default, but a driver option or a fake can hand over the
// text; either way the derivation sees an array or a rejection, never a string.
function jsonColumn(v) {
  if (typeof v !== 'string') return v ?? null;
  try {
    return JSON.parse(v);
  } catch {
    return undefined;
  }
}

// The test policy twin of framework/test_run.py validate_stored_policy (fixture
// tests/fixtures/test_policies.json): a legacy `{stub, real}` object or a resolved v2 object.
export const MAX_STUBBED = 1000;
const MAX_KNOWN = 2000;
const MAX_LABELS = 200;
const LEGACY_KEYS = ['stub', 'real'];
const V2_LIST_BOUNDS = { stub: MAX_STUBBED, real: MAX_KNOWN, stub_labels: MAX_LABELS, unstub: MAX_KNOWN, known: MAX_KNOWN };
// `bound` is optional: a policy resolved before dynamic tools has none. Each entry is
// `<module>/<tool>@<module_tool.id>:<contract_hash>`, the declaration a dynamic tool resolved to (SEC-9).
const BOUND_KEY = 'bound';
const POLICY_ENVELOPE_TAG = 'agento-test-policy';

const isStringList = (v, max = Infinity) => Array.isArray(v) && v.length <= max && v.every(x => typeof x === 'string');
const isPlainObject = v => v !== null && typeof v === 'object' && !Array.isArray(v);
const disjoint = (a = [], b = []) => {
  const other = new Set(b);
  return !a.some(x => other.has(x));
};

function validLegacyPolicy(test) {
  return Object.keys(test).every(k => LEGACY_KEYS.includes(k))
    && LEGACY_KEYS.every(k => test[k] === undefined || isStringList(test[k]))
    && disjoint(test.stub, test.real);
}

function validV2Policy(test) {
  const keys = Object.keys(test);
  const listKeys = Object.keys(V2_LIST_BOUNDS);
  const hasBound = Object.hasOwn(test, BOUND_KEY);
  if (test.v !== 2 || keys.length !== listKeys.length + 1 + (hasBound ? 1 : 0)
    || !keys.every(k => k === 'v' || k === BOUND_KEY || listKeys.includes(k))) return false;
  if (!listKeys.every(k => isStringList(test[k], V2_LIST_BOUNDS[k]))) return false;
  if (hasBound && !isStringList(test[BOUND_KEY], MAX_KNOWN)) return false;
  const known = new Set(test.known);
  return disjoint(test.stub, test.real) && test.unstub.every(id => known.has(id));
}

export function validPolicy(test) {
  if (!isPlainObject(test)) return false;
  return Object.hasOwn(test, 'v') ? validV2Policy(test) : validLegacyPolicy(test);
}

export const isV2Policy = test => Object.hasOwn(test, 'v');

/**
 * The capability column's own decoder, stricter than the job column: SQL NULL (production),
 * a bare legacy object (minted before v2), or exactly `["agento-test-policy", 2, <v2>]`. The
 * envelope is an array so that a toolbox from before v2 refuses it (DECISIONS / plan
 * "Cutover and rollback"). JSON `null` is not SQL NULL: only `test_is_null` says production.
 */
export function decodeCapabilityPolicy(row) {
  if (Number(row.test_is_null) === 1) return { policy: null };
  const value = jsonColumn(row.test_config);
  if (isPlainObject(value) && !isV2Policy(value) && validLegacyPolicy(value)) return { policy: value };
  const isEnvelope = Array.isArray(value) && value.length === 3
    && value[0] === POLICY_ENVELOPE_TAG && value[1] === 2;
  if (isEnvelope && isPlainObject(value[2]) && validV2Policy(value[2])) return { policy: value[2] };
  return { invalid: true };
}

// What `derive` hands the dispatcher for a policy that does not decode: the session opens, and
// every call is refused and audited as `denied`.
export const INVALID_TEST_POLICY = Symbol('invalid test policy');

function intColumn(v) {
  if (v === null || v === undefined) return null;
  const n = typeof v === 'string' && /^-?[0-9]+$/.test(v) ? Number(v) : v;
  return typeof n === 'number' && Number.isSafeInteger(n) ? n : undefined;
}

function normalizeRow(row) {
  return {
    ...row,
    agent_view_id: intColumn(row.agent_view_id),
    workspace_id: intColumn(row.workspace_id),
    created_at: intColumn(row.created_at),
    expires_at: intColumn(row.expires_at),
    tool_ceiling: jsonColumn(row.tool_ceiling),
    allowed_transports: jsonColumn(row.allowed_transports),
  };
}

// The source checkers for user_session and miniapp, discovered once at startup (see
// registerAuthSources). Exposed only as a `lookup` closure: a frozen Map still answers
// `Map.prototype.set`, so the registry is never handed out as a Map at all. Until
// installAuthSources runs, the lookup answers nothing and every new-profile row is refused.
export const NO_AUTH_SOURCES = Object.freeze({ lookup: () => null });

export function createSourceLookup(entries) {
  const table = new Map(entries);
  return Object.freeze({ lookup: kind => (table.has(kind) ? table.get(kind) : null) });
}

// The role-grant rule of framework/access/accounts.py, parameter for parameter (fixture
// tests/fixtures/role_grant_v1.json). Framework mechanism: every auth source that bounds a
// capability by a user's grants gets it as `grants`, so no module owns a copy (PLC-4).
export const GRANTS_SQL =
  'SELECT DISTINCT name FROM role_grant WHERE role = ? AND grant_kind = ? AND (' +
  '(agent_view_id = ? AND workspace_id IS NULL) OR (agent_view_id IS NULL AND workspace_id = ?)) ' +
  'ORDER BY name';

/** `(role, kind) => names` for exactly this scope: an agent_view grant, or a workspace-wide one. */
export function grantsFor(query, workspaceId, agentViewId) {
  return async (role, kind) => {
    const [rows] = await query(GRANTS_SQL, [role, kind, agentViewId ?? null, workspaceId]);
    return rows.map(r => r.name);
  };
}

export function createVerifier(query, { sourceCheckers = NO_AUTH_SOURCES, resolveTtls } = {}) {
  const ttls = resolveTtls || (workspaceId => resolveAuthTtls(query, workspaceId));

  async function derive(row, endpoint) {
    if (!row) return null;
    const normalized = normalizeRow(row);
    let source = null;
    let ttlCaps = null;
    if (SINGLE_USE_KINDS.includes(normalized.kind)) {
      // Both the capability and its source are checked on every call: a checker that is
      // missing, or that no longer finds a live session/launch, rejects an unexpired token.
      const check = sourceCheckers.lookup(normalized.source_kind);
      if (typeof check !== 'function' || typeof normalized.source_id !== 'string') return null;
      // The row's scope and this verifier's query go to the checker, so it computes the
      // caller's grants FOR that scope — echoing the scope back does not trust it.
      source = await check(normalized.source_id, {
        capability_kind: normalized.kind,
        workspace_id: normalized.workspace_id,
        agent_view_id: normalized.agent_view_id,
        query,
        grants: grantsFor(query, normalized.workspace_id, normalized.agent_view_id),
      });
      if (!source) return null;
      ttlCaps = await ttls(normalized.workspace_id);
    }
    const derived = deriveAuthContext({
      row: normalized,
      agentViewWorkspaceId: intColumn(row.agent_view_workspace_id) ?? null,
      source,
      endpoint,
      ttlCaps,
    });
    if (!derived) return null;
    // Beside the auth context, not in it: a test run changes what a call does, never who may
    // make it.
    const decoded = decodeCapabilityPolicy(row);
    return { ...derived, test: decoded.invalid ? INVALID_TEST_POLICY : decoded.policy };
  }

  // `endpoint` names the route presenting the token; the per-kind table in auth-context.js
  // decides whether this kind, over this transport, may be presented there. A guard that
  // names no endpoint authenticates nothing.
  async function verifyCapability(token, { endpoint } = {}) {
    if (typeof token !== 'string' || token.length === 0) return null;
    if (!Object.hasOwn(ENDPOINT_TRANSPORT, endpoint)) return null;
    const [rows] = await query(SELECT_BY_HASH_SQL, [tokenHash(token)]);
    return derive(rows && rows[0], endpoint);
  }

  // The per-call re-verification the dispatcher runs: the same row, by id, through the same
  // derivation — so a revoke, an expiry or a withdrawn source lands on the next call.
  verifyCapability.reverify = async (capabilityId, { endpoint } = {}) => {
    if (typeof capabilityId !== 'string' || !/^[1-9][0-9]*$/.test(capabilityId)) return null;
    if (!Object.hasOwn(ENDPOINT_TRANSPORT, endpoint)) return null;
    const [rows] = await query(SELECT_BY_ID_SQL, [capabilityId]);
    return derive(rows && rows[0], endpoint);
  };

  return verifyCapability;
}

const coreConfigFile = () =>
  path.join(process.env.CORE_MODULES_DIR || '/app/modules/core', 'core', 'config.json');

// The three core/auth/* bounds for a workspace, strictly: a failed query throws (the guard
// answers 503) instead of reading as "unset", which would silently undo a narrowed TTL. Only
// default and workspace rows are read — never agent_view. Clamped in computeAuthTtls.
export async function resolveAuthTtls(query, workspaceId) {
  const layer = async (scope, scopeId) => {
    const [rows] = await query(
      "SELECT path, value, encrypted FROM core_config_data WHERE scope = ? AND scope_id = ? AND path LIKE 'core/auth/%'",
      [scope, scopeId]
    );
    const out = {};
    for (const row of rows) {
      if (row.encrypted) throw new AuthConfigError(`${row.path} must not be stored encrypted`);
      out[row.path] = row.value;
    }
    return out;
  };
  const defaultOverrides = await layer('default', 0);
  const workspaceOverrides = Number.isInteger(workspaceId) ? await layer('workspace', workspaceId) : {};
  let configDefaults = {};
  try {
    configDefaults = JSON.parse(fs.readFileSync(coreConfigFile(), 'utf8'));
  } catch {
    configDefaults = {};
  }
  return computeAuthTtls({ env: process.env, defaultOverrides, workspaceOverrides, configDefaults });
}

// Endpoints where a query-string token is refused outright — the header is the only source.
const HEADER_ONLY_ENDPOINTS = ['invoke', 'admin'];

export function createRequireCapability(verify, { endpoint }, log) {
  return async function requireCapability(req, res, next) {
    if (HEADER_ONLY_ENDPOINTS.includes(endpoint) && req?.query?.cap !== undefined) {
      log('auth', 'ERROR', `query capability refused for ${req.method} ${req.path || ''}`);
      return res.status(401).json({ error: 'capability must be sent in the Authorization header' });
    }
    const token = extractToken(req);
    if (!token) {
      log('auth', 'ERROR', `missing capability for ${req.method} ${req.path || ''}`);
      return res.status(401).json({ error: 'capability required' });
    }
    let derived = null;
    try {
      derived = await verify(token, { endpoint });
    } catch (err) {
      log('auth', 'ERROR', `capability verification failed: ${errorCategory(err)}`);
      return res.status(503).json({ error: 'capability verification unavailable' });
    }
    if (!derived) {
      log('auth', 'ERROR', `invalid capability for ${req.method} ${req.path || ''}`);
      return res.status(403).json({ error: 'invalid capability' });
    }
    req.capability = derived.context;
    return next();
  };
}

// Set ONCE, at startup, by installAuthSources — never from a request or session handler
// (RULES.md TBX-1). The default verifier reads it through a closure, so a lookup made before
// discovery completes answers nothing.
let installedAuthSources = NO_AUTH_SOURCES;

export function installAuthSources(lookup) {
  if (installedAuthSources !== NO_AUTH_SOURCES) throw new Error('auth sources are already installed');
  installedAuthSources = lookup;
}

const defaultSourceCheckers = Object.freeze({ lookup: kind => installedAuthSources.lookup(kind) });

// Process singleton, initialised ONCE at module load and never rebound. RULES.md TBX-1 —
// a module-level `let` written from a request/session handler cross-contaminates sessions.
// The pool lookup stays inside the query closure, so module load does not force a connection.
const defaultVerifier = createVerifier(
  (sql, params) => getCronPool().query(sql, params),
  { sourceCheckers: defaultSourceCheckers }
);

export function verifyCapability(token, opts) {
  return defaultVerifier(token, opts);
}

export function reverifyCapability(capabilityId, opts) {
  return defaultVerifier.reverify(capabilityId, opts);
}

export function requireCapability(opts, log) {
  return createRequireCapability((t, o) => verifyCapability(t, o), opts, log);
}

// A request body may still carry agent_view_id (older callers, and it keeps the log line
// readable), but it can only AGREE with the capability — never select the scope. Returns
// true when it already answered 400, so a caller that forgets the check still cannot widen
// its scope: the body value is not used for scoping anywhere.
export function rejectScopeMismatch(req, res, log, route) {
  // Body AND query string, independently: a caller-supplied scope is never USED (the
  // capability row is the only source), but silently ignoring one answers a different view
  // than the caller asked about. `body ?? query` would hide a query that disagrees behind a
  // body that agrees, so EVERY supplied value is compared and any disagreement is a 400.
  const scope = req.capability?.agent_view_id;
  const supplied = [req.body?.agent_view_id, req.query?.agent_view_id].filter(
    v => v !== null && v !== undefined
  );
  if (supplied.length === 0) return false;
  if (supplied.every(v => Number(v) === scope)) return false;
  log(route, 'ERROR', 'supplied agent_view_id disagrees with the capability');
  res.status(400).json({ error: 'agent_view_id does not match the capability' });
  return true;
}
