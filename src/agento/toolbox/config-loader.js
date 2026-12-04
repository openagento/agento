import fs from 'node:fs';
import path from 'node:path';
import { z } from 'zod';
import { getCronPool } from './db.js';
import { decrypt, hasEncryptionKey } from './crypto.js';
import { jsonSchemaToZod, jsonSchemaToZodShape } from './json-schema-zod.js';
import { registerAdapterTools } from './adapters/index.js';
import { wrapHandler } from './adapters/large-result.js';
import { FileManager, ConverterRegistry } from './file-manager.js';
import { logToolboxRest, errorCategory } from './log.js';
import { rejectScopeMismatch } from './capability.js';
import { matchesWhitelist } from './email-match.js';
import { sanitizeHealthError } from './health-run.js';
import { enqueueJob } from './job-enqueue.js';

// The helpers a module's toolbox/ code may use. A module tree and the toolbox tree are mounted at
// UNRELATED container paths (/app/modules/core/<m>/toolbox vs the toolbox package root), so a
// module CANNOT reach framework code by a relative import — the specifier that resolves in the
// repo checkout resolves to nothing in the container and the whole file fails to load. Framework
// code reaches a module only through the registration context, so shared helpers travel that way.
// `errorCategory` is wrapped rather than referenced: this object is built at module load, and a
// test that partially mocks log.js would fail on the read before any of its own code runs.
const TOOLBOX_HELPERS = {
  matchesWhitelist, sanitizeHealthError, enqueueJob, errorCategory: err => errorCategory(err),
  // The shared schema converter, and the decryptor of an encrypted DB value (a module that stores a
  // secret column reads it here; the key never leaves the toolbox).
  jsonSchemaToZod, jsonSchemaToZodShape, decrypt: (text) => decrypt(text),
  // A module that gates on a security setting reads it again on each call, never from the registry build (SEC-9).
  loadModuleConfigs: (...args) => loadModuleConfigs(...args),
};

const CORE_MODULES_DIR = process.env.CORE_MODULES_DIR || '/app/modules/core';
const USER_MODULES_DIR = process.env.USER_MODULES_DIR || '/app/modules/user';

/**
 * Scan a single modules directory and return parsed module manifests.
 */
function scanDir(dir) {
  if (!fs.existsSync(dir)) return [];

  const entries = fs.readdirSync(dir, { withFileTypes: true });
  const modules = [];

  for (const entry of entries) {
    if (!entry.isDirectory() || entry.name.startsWith('_')) continue;

    const manifestPath = path.join(dir, entry.name, 'module.json');
    if (!fs.existsSync(manifestPath)) continue;

    try {
      const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf-8'));
      manifest._path = path.join(dir, entry.name);
      modules.push(manifest);
    } catch (err) {
      console.error(`[config-loader] Failed to load ${manifestPath}: ${err.message}`);
    }
  }

  return modules;
}

/**
 * The modules `module:disable` turned off, from `app/etc/modules.json` — the file the Python
 * side writes (framework/module_status.py). Only an explicit `false` disables: an absent file,
 * an absent key or an unparseable file mean enabled, exactly as `module_status.is_enabled`.
 * Read on every call, so a disable applies to the next MCP session without a restart.
 */
function disabledModules() {
  try {
    const status = JSON.parse(fs.readFileSync(path.join(process.env.APP_ETC_DIR || '/app/etc', 'modules.json'), 'utf-8'));
    return new Set(Object.keys(status ?? {}).filter((name) => status[name] === false));
  } catch {
    return new Set();
  }
}

/**
 * Scan all module directories (core + user) and return the parsed manifests of the enabled
 * modules. Every toolbox path (tools, auth sources, REST routes, config) starts here, so a
 * disabled module contributes nothing to the toolbox.
 */
export function scanModules() {
  const off = disabledModules();
  return [...scanDir(CORE_MODULES_DIR), ...scanDir(USER_MODULES_DIR)].filter((mod) => !off.has(mod.name));
}

/**
 * Read config.json defaults for a module.
 */
export function readConfigDefaults(modulePath) {
  const configPath = path.join(modulePath, 'config.json');
  if (!fs.existsSync(configPath)) return {};

  try {
    return JSON.parse(fs.readFileSync(configPath, 'utf-8'));
  } catch (err) {
    console.warn(`[config-loader] Failed to read ${configPath}: ${err.message}`);
    return {};
  }
}

/**
 * Load all core_config_data overrides from DB into a map.
 * Returns { 'path': { value, encrypted } }
 */
const poolQuery = (sql, params) => getCronPool().query(sql, params);

async function loadDbOverridesOrThrow(query = poolQuery) {
  const overrides = {};
  const [rows] = await query(
    "SELECT path, value, encrypted FROM core_config_data WHERE scope = 'default' AND scope_id = 0"
  );
  return layerRows(overrides, rows, { scoped: false });
}

/**
 * Put DB rows over `overrides`. A row of a narrower scope keeps the default-scope entry it hides
 * as `defaultEntry`: a global-only key (a connector master switch, TBX-2) is read from it.
 */
function layerRows(overrides, rows, { scoped }) {
  for (const row of rows) {
    const entry = { value: row.value, encrypted: !!row.encrypted };
    if (scoped) {
      const hidden = overrides[row.path];
      entry.defaultEntry = hidden && 'defaultEntry' in hidden ? hidden.defaultEntry : hidden;
    }
    overrides[row.path] = entry;
  }
  return overrides;
}

/** `dbOverrides` for one global-only key: the default-scope entry only, never a scoped one. */
function defaultScopeOnly(dbOverrides, key) {
  const entry = dbOverrides[key];
  return entry && 'defaultEntry' in entry ? { [key]: entry.defaultEntry } : dbOverrides;
}

export async function loadDbOverrides(query = poolQuery) {
  try {
    return await loadDbOverridesOrThrow(query);
  } catch (err) {
    console.warn(`[config-loader] Failed to load core_config_data: ${errorCategory(err)}`);
    return {};
  }
}

/**
 * Scoped overrides for a caller that must not be lied to.
 *
 * `loadDbOverrides` / `loadScopedDbOverrides` are deliberately lenient: an MCP
 * session with a degraded DB is better than no session, so a failed query warns
 * and the agent runs on whatever config was readable. A CONFIG TEST cannot
 * inherit that. Its whole purpose is to answer "is the credential at THIS scope
 * good", and a silently-dropped scoped query answers it about a different
 * credential — `ok` for a view whose own override was never read. Same class as
 * the incident this feature exists to end, one layer down.
 *
 * So this variant THROWS where the lenient pair warns: a DB error, or an
 * agent_view id that does not exist. `runConfigTest` turns that into
 * `error [CONFIG_UNAVAILABLE]` — "could not check", never a verdict.
 */
export async function loadStrictScopedOverrides(agentViewId) {
  const pool = getCronPool();
  const overrides = {};
  const layer = async (sql, params, scoped = true) => {
    const [rows] = await pool.query(sql, params);
    layerRows(overrides, rows, { scoped });
  };

  await layer("SELECT path, value, encrypted FROM core_config_data WHERE scope = 'default' AND scope_id = 0", undefined, false);
  if (!agentViewId) return overrides;

  const [avRows] = await pool.query(
    'SELECT id, workspace_id FROM agent_view WHERE id = ?',
    [agentViewId]
  );
  if (avRows.length === 0) {
    const e = new Error(`agent_view_id=${agentViewId} does not exist`);
    e.name = 'UnknownAgentView';
    throw e;
  }
  await layer(
    "SELECT path, value, encrypted FROM core_config_data WHERE scope = 'workspace' AND scope_id = ?",
    [avRows[0].workspace_id]
  );
  await layer(
    "SELECT path, value, encrypted FROM core_config_data WHERE scope = 'agent_view' AND scope_id = ?",
    [agentViewId]
  );
  return overrides;
}

/**
 * Load DB overrides with scoped fallback: global → workspace → agent_view.
 * Returns { overrides, agentViewMeta }.
 */
export async function loadScopedDbOverrides(agentViewId, query = poolQuery) {
  const overrides = await loadDbOverrides(query);

  if (!agentViewId) return { overrides, agentViewMeta: null };

  try {
    const result = await layerScopedOverrides(agentViewId, overrides, query);
    if (!result.agentViewMeta) {
      console.warn(`[config-loader] agent_view_id=${agentViewId} not found, using global config`);
    }
    return result;
  } catch (err) {
    console.warn(`[config-loader] Failed to load scoped overrides: ${errorCategory(err)}`);
    return { overrides, agentViewMeta: null };
  }
}

async function layerWorkspaceOverrides(workspaceId, overrides, query = poolQuery) {
  const [wsRows] = await query(
    "SELECT path, value, encrypted FROM core_config_data WHERE scope = 'workspace' AND scope_id = ?",
    [workspaceId]
  );
  return layerRows(overrides, wsRows, { scoped: true });
}

/**
 * STRICT default + workspace overrides for a call that is not view-scoped (a user_session
 * at invoke). Same failure contract as loadScopedDbOverridesStrict: a query failure throws
 * ScopeUnavailableError and never answers with a narrower or wider layer.
 */
export async function loadWorkspaceOverridesStrict(workspaceId, query = poolQuery) {
  try {
    const overrides = await loadDbOverridesOrThrow(query);
    return workspaceId ? await layerWorkspaceOverrides(workspaceId, overrides, query) : overrides;
  } catch (err) {
    throw new ScopeUnavailableError(`scope lookup failed: ${errorCategory(err)}`);
  }
}

/**
 * Layer workspace + agent_view overrides on top of `overrides`. Throws on a DB failure and
 * reports a missing view as `agentViewMeta: null` — the callers decide what that means.
 */
async function layerScopedOverrides(agentViewId, overrides, query = poolQuery) {
  let agentViewMeta = null;

  const [avRows] = await query(
    `SELECT av.id, av.workspace_id, av.label, av.code AS agent_view_code, w.code AS workspace_code
     FROM agent_view av
     JOIN workspace w ON w.id = av.workspace_id
     WHERE av.id = ?`,
    [agentViewId]
  );
  if (avRows.length === 0) {
    return { overrides, agentViewMeta: null };
  }

  const av = avRows[0];
  agentViewMeta = {
    id: av.id,
    label: av.label,
    workspaceId: av.workspace_id,
    workspaceCode: av.workspace_code,
    agentViewCode: av.agent_view_code,
  };

  await layerWorkspaceOverrides(av.workspace_id, overrides, query);

  // Layer agent_view overrides (highest priority)
  const [avConfigRows] = await query(
    "SELECT path, value, encrypted FROM core_config_data WHERE scope = 'agent_view' AND scope_id = ?",
    [agentViewId]
  );
  layerRows(overrides, avConfigRows, { scoped: true });
  return { overrides, agentViewMeta };
}

/**
 * Raised when a capability names a scope the toolbox cannot resolve. Distinct from a DB
 * failure so the caller can answer 403 (the view is gone) rather than 503 (try again).
 */
export class ScopeResolutionError extends Error {
  constructor(message) {
    super(message);
    this.name = 'ScopeResolutionError';
  }
}

/**
 * Raised when the scope could not be resolved at all (a DB failure). Separate from
 * ScopeResolutionError so the caller answers 503 (transient) rather than 403 (the view is gone).
 */
export class ScopeUnavailableError extends Error {
  constructor(message) {
    super(message);
    this.name = 'ScopeUnavailableError';
  }
}

/**
 * STRICT sibling of loadScopedDbOverrides for capability-authenticated callers. The lenient
 * version answers with GLOBAL overrides when a view is missing or the lookup throws — a
 * silent scope WIDENING, which is exactly what a capability exists to prevent. This one
 * throws; the caller answers 403/503 and no session is created.
 */
export async function loadScopedDbOverridesStrict(agentViewId, query = poolQuery) {
  if (!Number.isInteger(agentViewId) || agentViewId <= 0) {
    throw new ScopeResolutionError('capability carries no usable agent_view');
  }
  let result;
  try {
    const overrides = await loadDbOverridesOrThrow(query);
    result = await layerScopedOverrides(agentViewId, overrides, query);
  } catch (err) {
    // Category, never the driver's message: a mysql2 failure names the host and user it
    // dialled, and this message is both logged and handed to the 503 responder.
    throw new ScopeUnavailableError(`scope lookup failed: ${errorCategory(err)}`);
  }
  if (!result.agentViewMeta) {
    throw new ScopeResolutionError(`agent_view_id=${agentViewId} not found`);
  }
  return result;
}

/**
 * Express 4 does not forward an async handler's rejection to the error middleware, so a module
 * route that throws would simply hang. Every module route is registered through this wrapper —
 * one place, no per-module opt-in — which turns a rejection into the right status code:
 * a scope that no longer exists is 403, a lookup that failed is 503, anything else is 500.
 */
export function createModuleRouteApp(app, log) {
  const sendRouteError = (err, res, route) => {
    if (res.headersSent) return undefined;
    if (err instanceof ScopeResolutionError) {
      log(route, 'ERROR', `capability scope unresolvable: ${err.message}`);
      return res.status(403).json({ error: 'capability scope unresolvable' });
    }
    if (err instanceof ScopeUnavailableError) {
      log(route, 'ERROR', `scope resolution failed: ${err.message}`);
      return res.status(503).json({ error: 'scope resolution unavailable' });
    }
    log(route, 'ERROR', `unhandled route error: ${errorCategory(err)}`);
    return res.status(500).json({ error: 'Internal error' });
  };
  const wrap = (handler, route) => {
    if (typeof handler !== 'function' || handler.length >= 4) return handler;
    return (req, res, next) => {
      let out;
      try {
        out = handler(req, res, next);
      } catch (err) {
        return sendRouteError(err, res, route);
      }
      if (out && typeof out.then === 'function') {
        return out.catch(err => sendRouteError(err, res, route));
      }
      return out;
    };
  };
  // The conflicting-claim check runs HERE, once, for every module route — not in each handler.
  // A module cannot forget it, and a new module gets it with no code of its own. It guards the
  // LAST handler only: the earlier ones are body parsers, and a check that ran before
  // express.json() would see no body to compare.
  const guard = (handler, route) => {
    if (typeof handler !== 'function' || handler.length >= 4) return handler;
    return (req, res, next) => {
      if (rejectScopeMismatch(req, res, log, route)) return undefined;
      return handler(req, res, next);
    };
  };
  const api = {};
  for (const method of ['get', 'post', 'put', 'patch', 'delete', 'all']) {
    api[method] = (route, ...handlers) => {
      const last = handlers.length - 1;
      return app[method](route, ...handlers.map((h, i) => wrap(i === last ? guard(h, route) : h, route)));
    };
  }
  api.use = (...args) => app.use(...args);
  return api;
}

/**
 * List the ids of all active agent_views (view AND its workspace active), id order.
 * The JS mirror of Python's get_active_agent_views — used by the Outlook channel to
 * auto-derive the fleet mailbox set. Swallows DB errors (warns + returns []) so callers
 * fail safe, matching loadDbOverrides / loadScopedDbOverrides.
 */
export async function listActiveAgentViewIds() {
  try {
    const pool = getCronPool();
    const [rows] = await pool.query(
      `SELECT av.id FROM agent_view av
       JOIN workspace w ON w.id = av.workspace_id
       WHERE av.is_active = 1 AND w.is_active = 1
       ORDER BY av.id`
    );
    return rows.map((r) => r.id);
  } catch (err) {
    console.warn(`[config-loader] Failed to list active agent_views: ${errorCategory(err)}`);
    return [];
  }
}

/**
 * Resolve a single config value by raw path through the standard fallback:
 * 1. ENV var: CONFIG__{PATH_WITH___} (slash -> __, dash -> _, uppercased)
 * 2. DB: core_config_data merged across the scope chain (decrypt-aware)
 * 3. config.json defaults (merged across modules, keyed by literal path)
 *
 * This is the toolbox's single config-resolution entrypoint for raw paths —
 * the mirror of Python's ScopedConfigService.get(). Callers must NOT index
 * dbOverrides directly, so ENV and config.json fallbacks always apply.
 *
 * `fieldSchema` is optional and carries the same meaning as in resolveModuleField:
 * `allowEnv: false` refuses the ENV source, leaving the DB as the only one. Today's
 * only caller is the tool gate, which resolves no restricted field — the parameter is
 * here so the NEXT raw-path caller inherits the restriction instead of silently
 * bypassing it. Both entrypoints must enforce it, or one of them is a way around it.
 */
/** The ENV variable of a config path, as `path_to_env_key` in config_resolver.py. */
export function configEnvKey(configPath) {
  return `CONFIG__${configPath.replace(/\//g, '__')}`.toUpperCase().replace(/-/g, '_');
}

/**
 * The identity of `tools/<name>/is_enabled`, as `key_identity` in declared_tools.py: two names with one
 * identity share one switch (`GW` and `gw`, `g-w` and `g_w`), so a name check of a switch compares
 * identities, never spellings (TBX-2).
 */
export function keyIdentity(toolName) {
  return configEnvKey(`tools/${toolName}/is_enabled`);
}

export function resolveConfigValue(configPath, dbOverrides = {}, configDefaults = {}, fieldSchema = {}) {
  // 1. ENV var (highest priority), unless the field opted out of the ENV source
  if (fieldSchema?.allowEnv !== false) {
    const envKey = configEnvKey(configPath);
    if (process.env[envKey] !== undefined) return process.env[envKey];
  }

  // 2. DB override (merged scope chain)
  const override = dbOverrides[configPath];
  if (override) {
    if (override.encrypted) {
      if (!hasEncryptionKey()) {
        console.warn(`[config-loader] Cannot decrypt ${configPath}: AGENTO_ENCRYPTION_KEY not set`);
        return null;
      }
      try {
        return decrypt(override.value);
      } catch (err) {
        console.error(`[config-loader] Failed to decrypt ${configPath}: ${err.message}`);
        return null;
      }
    }
    return override.value;
  }

  // 3. config.json default
  const def = configDefaults?.[configPath];
  return def !== undefined ? String(def) : null;
}

/**
 * Merge every module's config.json into one path-keyed defaults map.
 * Tool names are globally unique, so first-class defaults like
 * `tools/email_send/is_enabled` declared in a module's config.json resolve
 * without needing to know the owning module.
 */
export function loadConfigDefaults() {
  const merged = {};
  for (const mod of scanModules()) {
    Object.assign(merged, readConfigDefaults(mod._path));
  }
  return merged;
}

/**
 * Check if a tool is enabled via the `tools/{toolName}/is_enabled` config path.
 * Opt-in: enabled only when the resolved value is explicitly '1'. Resolution
 * goes through resolveConfigValue (ENV -> DB -> config.json), so a module may
 * ship a first-class tool enabled-by-default in its config.json while a missing
 * value (and explicit '0') both mean disabled. The scope chain is already merged
 * into dbOverrides, so an agent_view '0' overriding an inherited '1' resolves to
 * disabled.
 */
export function isToolEnabled(toolName, dbOverrides, configDefaults = {}) {
  return resolveConfigValue(`tools/${toolName}/is_enabled`, dbOverrides, configDefaults) === '1';
}

/**
 * Resolve one field and say WHY it is empty.
 *
 * `resolveModuleField` returns `null` for "unset" and for "stored but
 * undecryptable" alike, which is the JS twin of the Python defect this feature
 * exists to catch: a value that is there and unreadable must not report as
 * absent. A config test is a diagnostic, so it needs the two apart.
 *
 * 1. ENV var: CONFIG__{MODULE}__{FIELD} — skipped when the field declares `allowEnv: false`
 * 2. DB: core_config_data at path {module}/{field}
 * 3. config.json defaults (top-level)
 *
 * `fieldSchema` is the field's system.json entry. `allowEnv: false` says the value must not
 * come from the process environment (readable by every child process, and it lands in crash
 * dumps and `ps` output) — the DB is then the only source. `access: "toolbox_only"` is
 * deliberately a NO-OP here: the toolbox is the intended owner of those values.
 */
export function resolveModuleFieldStrict(moduleName, fieldName, configDefaults, dbOverrides, fieldSchema = {}) {
  // 1. ENV var (highest priority), unless the field opted out of the ENV source.
  // `/` -> `__`, matching `config_resolver.py:130` and the documented
  // `CONFIG__APP_MONITOR__ALERTS__SMTP_PASSWORD`. The lenient resolver omitted
  // this, so a NESTED field (every app_monitor SMTP field is `alerts/…`) built
  // an env name containing a slash and could never match.
  if (fieldSchema?.allowEnv !== false) {
    const envKey = `CONFIG__${moduleName}__${fieldName}`
      .toUpperCase()
      .replace(/-/g, '_')
      .replace(/\//g, '__');
    if (process.env[envKey] !== undefined) {
      return { value: process.env[envKey], state: 'set' };
    }
  }

  const dbPath = `${moduleName}/${fieldName}`.replace(/-/g, '_');
  const override = dbOverrides[dbPath];
  if (override) {
    if (!override.encrypted) return { value: override.value, state: 'set' };
    if (!hasEncryptionKey()) return { value: null, state: 'undecryptable' };
    try {
      return { value: decrypt(override.value), state: 'set' };
    } catch {
      return { value: null, state: 'undecryptable' };
    }
  }

  const defaultValue = configDefaults?.[fieldName];
  if (defaultValue !== undefined) return { value: defaultValue, state: 'set' };
  return { value: null, state: 'unset' };
}

export function resolveModuleField(moduleName, fieldName, configDefaults, dbOverrides, fieldSchema = {}) {
  const { value, state } = resolveModuleFieldStrict(moduleName, fieldName, configDefaults, dbOverrides, fieldSchema);
  if (state === 'undecryptable') {
    // The lenient callers rely on this being visible somewhere, and they still
    // receive `null`.
    console.error(`[config-loader] Failed to decrypt ${moduleName}/${fieldName}`);
  }
  return value;
}

/**
 * Resolve a single tool field value using 3-level fallback:
 * 1. ENV var: CONFIG__{MODULE}__TOOLS__{TOOL}__{FIELD}
 * 2. DB: core_config_data (explicit overrides)
 * 3. config.json defaults
 */
function resolveField(moduleName, toolName, fieldName, configDefaults, dbOverrides) {
  // 1. ENV var (highest priority)
  const envKey = `CONFIG__${moduleName}__TOOLS__${toolName}__${fieldName}`
    .toUpperCase()
    .replace(/-/g, '_');
  if (process.env[envKey] !== undefined) {
    return process.env[envKey];
  }

  // 2. DB override
  const dbPath = `${moduleName}/tools/${toolName}/${fieldName}`.replace(/-/g, '_');
  const override = dbOverrides[dbPath];
  if (override) {
    if (override.encrypted) {
      if (!hasEncryptionKey()) {
        console.warn(`[config-loader] Cannot decrypt ${dbPath}: AGENTO_ENCRYPTION_KEY not set`);
        return null;
      }
      try {
        return decrypt(override.value);
      } catch (err) {
        console.error(`[config-loader] Failed to decrypt ${dbPath}: ${err.message}`);
        return null;
      }
    }
    return override.value;
  }

  // 3. config.json default
  const defaultValue = configDefaults?.tools?.[toolName]?.[fieldName];
  if (defaultValue !== undefined) return defaultValue;

  return null;
}

// Per-tool SQL limits are configurable even when module.json does not declare them as fields.
const SQL_TOOL_TYPES = new Set(['mysql', 'mysql_root', 'mssql']);
const SQL_TOOL_IMPLICIT_FIELDS = [
  'client_connection_pool_max_per_tool',
  'statement_timeout_seconds',
  'lock_wait_timeout_seconds',
];

/**
 * Load all tools from all modules with resolved config.
 * Each tool has: { name, type, description, module, config: { host, port, user, pass, database } }
 */
export async function loadTools(dbOverrides = null) {
  const modules = scanModules();
  if (!dbOverrides) dbOverrides = await loadDbOverrides();
  const tools = [];

  for (const mod of modules) {
    const configDefaults = readConfigDefaults(mod._path);

    for (const tool of mod.tools || []) {
      const config = {};
      for (const fieldName of Object.keys(tool.fields || {})) {
        config[fieldName] = resolveField(mod.name, tool.name, fieldName, configDefaults, dbOverrides);
      }
      if (SQL_TOOL_TYPES.has(tool.type)) {
        for (const fieldName of SQL_TOOL_IMPLICIT_FIELDS) {
          if (config[fieldName] === undefined) {
            config[fieldName] = resolveField(mod.name, tool.name, fieldName, configDefaults, dbOverrides);
          }
        }
      }

      tools.push({
        name: tool.name,
        type: tool.type,
        description: tool.description,
        module: mod.name,
        config,
      });
    }
  }

  return tools;
}

/**
 * Get tool adapter types registered across all modules.
 */
export function getModuleToolTypes() {
  const modules = scanModules();
  const types = new Set();
  for (const mod of modules) {
    for (const tool of mod.tools || []) {
      types.add(tool.type);
    }
  }
  return types;
}

/**
 * Discover toolbox/*.js files in a module directory.
 * Convention-based: any .js file in toolbox/ is auto-discovered.
 */
export function discoverToolboxFiles(modulePath) {
  const toolboxDir = path.join(modulePath, 'toolbox');
  if (!fs.existsSync(toolboxDir)) return [];

  return fs.readdirSync(toolboxDir)
    .filter(f => f.endsWith('.js'))
    .map(f => path.join(toolboxDir, f));
}

/**
 * Register all tools:
 * 1. Config-driven adapter tools (mysql, mssql, opensearch) from module.json
 * 2. Convention-discovered JS tools from module toolbox/ directories
 *
 * @param {object} server - MCP server instance
 * @param {object} context - Shared context { app, log, db, playwright }
 * @returns {string[]} All registered tool names (adapter tools only; module tools are self-registering)
 */
/** Replace every known secret in `text` with `***`. Longest-first, so a secret
 *  containing another is masked whole. */
export function redactSecrets(text, secrets) {
  if (typeof text !== 'string' || !text) return text;
  let out = text;
  for (const secret of [...secrets].sort((a, b) => b.length - a.length)) {
    if (secret) out = out.split(secret).join('***');
  }
  return out;
}

/**
 * Resolve module-level config for all modules that have system.json.
 * Returns { moduleName: { field: resolvedValue } }
 */
export async function loadModuleConfigs(dbOverrides = null) {
  const modules = scanModules();
  if (!dbOverrides) dbOverrides = await loadDbOverrides();
  const moduleConfigs = {};

  for (const mod of modules) {
    const systemPath = path.join(mod._path, 'system.json');
    if (!fs.existsSync(systemPath)) continue;

    let system;
    try {
      system = JSON.parse(fs.readFileSync(systemPath, 'utf-8'));
    } catch {
      continue;
    }
    if (!system || Object.keys(system).length === 0) continue;

    const configDefaults = readConfigDefaults(mod._path);
    const resolved = {};
    for (const fieldName of Object.keys(system)) {
      resolved[fieldName] = resolveModuleField(
        mod.name, fieldName, configDefaults, dbOverrides, system[fieldName],
      );
    }
    moduleConfigs[mod.name] = resolved;
  }

  return moduleConfigs;
}

/**
 * Create a FileManager instance from module configs.
 * Parses allowed extensions and max file size from core config.
 */
function createFileManager(moduleConfigs, log) {
  const coreConfig = moduleConfigs.core || {};
  const extString = coreConfig['toolbox/file_manager/allowed_extensions']
    || '.pdf,.xlsx,.xls,.csv,.txt,.md,.json,.xml,.html,.png,.jpg,.jpeg,.gif,.svg,.webp';
  const allowedExtensions = new Set(extString.split(',').map(e => e.trim().toLowerCase()));
  const maxFileSize = parseInt(coreConfig['toolbox/file_manager/max_file_size'], 10) || 524288000;

  const converterRegistry = new ConverterRegistry();
  return new FileManager({ converterRegistry, allowedExtensions, maxFileSize, log });
}

/**
 * Collect the source checkers modules export as `authSources = [[sourceKind, check], ...]`
 * (E2 sessions, E6 launches). Run once at startup. A source kind two modules claim is
 * dropped with an ERROR — neither checker could be trusted to be the right one, and a
 * missing checker fails closed.
 */
/** One named export from each enabled module's toolbox files, as `[moduleName, value]`. */
async function collectExports(name) {
  const out = [];
  for (const mod of scanModules()) {
    for (const file of discoverToolboxFiles(mod._path)) {
      let toolModule;
      try {
        toolModule = await import(file);
      } catch (err) {
        logToolboxRest('discovery', 'ERROR', `${mod.name}: failed to load ${path.basename(file)}: ${errorCategory(err)}`);
        continue;
      }
      if (Array.isArray(toolModule[name])) out.push([mod.name, toolModule[name]]);
    }
  }
  return out;
}

export async function discoverAuthSources() {
  const found = new Map();
  const contested = new Set();
  for (const [modName, entries] of await collectExports('authSources')) {
    for (const [kind, check] of entries) {
      if (typeof kind !== 'string' || typeof check !== 'function') {
        logToolboxRest('discovery', 'ERROR', `${modName} exports a malformed authSources entry`);
        continue;
      }
      if (found.has(kind)) contested.add(kind);
      found.set(kind, check);
    }
  }
  for (const kind of contested) {
    found.delete(kind);
    logToolboxRest('discovery', 'ERROR', `auth source '${kind}' is claimed by more than one module; refusing it`);
  }
  return [...found.entries()];
}

/**
 * Collect the SQL that modules export as `retentionPins = [sql, ...]`: each selects the
 * `version_id`s of one artifact (one `artifact_code` parameter) that the versioned_artifacts
 * prune must keep. A disabled module's pins are gone with it.
 */
export async function discoverRetentionPins() {
  const pins = [];
  for (const [modName, entries] of await collectExports('retentionPins')) {
    for (const sql of entries) {
      if (typeof sql === 'string' && sql) pins.push(sql);
      else logToolboxRest('discovery', 'ERROR', `${modName} exports a malformed retentionPins entry`);
    }
  }
  return pins;
}

/**
 * Register module REST API routes on the Express app at startup.
 * This ensures endpoints like /api/jira/request are available before any
 * MCP session connects (needed by setup:upgrade onboarding).
 */
export async function registerModuleRestApis(context) {
  const modules = scanModules();
  const dbOverrides = await loadDbOverrides();
  const moduleConfigs = await loadModuleConfigs(dbOverrides);
  const fileManager = createFileManager(moduleConfigs, context.log);
  const enrichedContext = {
    ...TOOLBOX_HELPERS,
    ...context,
    app: context.app ? createModuleRouteApp(context.app, context.log) : context.app,
    moduleConfigs,
    loadModuleConfigs,
    loadScopedDbOverridesStrict,
    listActiveAgentViewIds,
    fileManager,
    retentionPins: await discoverRetentionPins(),
  };

  const sorted = [...modules].sort((a, b) => (a.order || 100) - (b.order || 100));

  for (const mod of sorted) {
    const files = discoverToolboxFiles(mod._path);
    for (const file of files) {
      try {
        const toolModule = await import(file);
        if (Array.isArray(toolModule.converters)) {
          for (const conv of toolModule.converters) {
            fileManager.converterRegistry.register(conv);
          }
          logToolboxRest('discovery', 'OK', `Registered ${toolModule.converters.length} converter(s) from ${mod.name}/toolbox/${path.basename(file)}`);
        }
        if (typeof toolModule.register === 'function') {
          // Pass a stub server — only Express routes matter at startup
          const stubServer = { tool: () => {} };
          await toolModule.register(stubServer, enrichedContext);
          logToolboxRest('startup', 'OK', `Registered REST APIs from ${mod.name}/toolbox/${path.basename(file)}`);
        }
      } catch (err) {
        logToolboxRest('startup', 'ERROR', `Failed to load ${file}: ${err.message}`);
      }
    }
  }
}

/**
 * The one is_enabled/requires rule, shared by registration and by the per-call dispatcher:
 * a tool is available only if it AND every tool up its `requires` chain is declared and
 * resolves '1'. Returns 'enabled', 'disabled' or 'undeclared' (a name in the chain nobody
 * declares); a cycle is 'disabled'. A `globalOnly` name (a connector master switch) is read at
 * the default scope only, so a view or workspace value cannot turn it on (TBX-2, S24).
 */
export function toolChainState(toolName, {
  declared, requiresByTool, dbOverrides, configDefaults, reserved = new Set(), globalOnly = new Set(),
}) {
  const seen = new Set();
  let current = toolName;
  while (current) {
    if (seen.has(current)) return 'disabled';   // cycle: fail closed
    seen.add(current);
    if (!declared.has(current)) return 'undeclared';
    if (reserved.has(current)) return 'disabled';
    const overrides = globalOnly.has(current)
      ? defaultScopeOnly(dbOverrides, `tools/${current}/is_enabled`) : dbOverrides;
    if (!isToolEnabled(current, overrides, configDefaults)) return 'disabled';
    current = requiresByTool.get(current) || null;
  }
  return 'enabled';
}

/**
 * The framework's budget (SCL-1), equal to MAX_DECLARED_TOOLS in declared_tools.py: the native tools
 * plus the present rows of one read. It is the test policy's MAX_STUBBED (capability.js): a discovered
 * tool defaults to `stub-in-test`, so a registry this read accepts can always get a test policy.
 */
export const MAX_DECLARED_TOOLS = 1000;

/**
 * A stored `module_tool` row. mysql2 already decodes a JSON column, so a JSON string value stays a
 * string and fails here, as `JSON_TYPE` refuses it in declared_tools.py (one rule in both languages).
 * `reviewed`: the catalog approved this exact hash. As in declared_tools.py, the hash is 40 hex chars
 * (an empty hash is no approval, SEC-9). The master link of a callable row is checked in parseDynamicRows.
 */
const DynamicToolRow = z.object({
  id: z.number().int(),
  module: z.string(),
  tool_name: z.string(),
  toolset: z.string(),
  description: z.string(),
  input_schema: z.record(z.unknown()),
  requires: z.string().nullable(),
  default_labels: z.array(z.string()),
  contract_hash: z.string().regex(/^[0-9a-f]{40}$/),
  reviewed: z.unknown().transform((v) => Number(v) === 1),
});

/**
 * The present `module_tool` rows of the modules that opted in with `"dynamic_tools": true`, read
 * fresh per call, each with its catalog review state. A read that fails or passes the budget
 * throws, so no registry is built (SEC-9).
 */
async function loadDynamicToolRows(query, moduleNames, nativeCount) {
  if (!moduleNames.length) return [];
  const budget = Math.max(MAX_DECLARED_TOOLS - nativeCount, 0);
  const [rows] = await queryModuleTool(query,
    'SELECT mt.id, mt.module, mt.tool_name, mt.toolset, mt.description, mt.input_schema, mt.requires, ' +
    'mt.default_labels, mt.contract_hash, ' +
    // SEC-9, as APPROVED_SQL in declared_tools.py: byte for byte, never by the column collation,
    // under which a case or accent variant of a hex hash is equal.
    '(CAST(c.contract_hash AS BINARY) = CAST(mt.contract_hash AS BINARY) ' +
    'AND CAST(c.reviewed_hash AS BINARY) = CAST(mt.contract_hash AS BINARY)) AS reviewed ' +
    'FROM module_tool mt LEFT JOIN tool_catalog c ' +
    "ON c.source = CONCAT('module:', mt.module) AND c.tool_name = mt.tool_name " +
    'WHERE mt.present = 1 AND mt.module IN (?) ORDER BY mt.id LIMIT ?',
    [moduleNames, budget + 1],
  );
  if (rows.length > budget) throw new Error(`more than ${MAX_DECLARED_TOOLS} declared tools with the module_tool rows`);
  return rows;
}

// Rows a reservation read may return: one per stored spelling of a wanted key.
const RESERVED_LIMIT = 1000;

/**
 * The manifest tool names whose key (`keyIdentity`) a `module_tool` row of ANY module holds, present or
 * not. A connector owns its master name until its rows are deleted, also while its module is disabled,
 * so a native tool with that key never inherits the connector's key (TBX-2). The column is `ascii_bin`,
 * so a stored `GW` never equals `gw`: the indexed `tool_key` column holds the stored name folded. The
 * column pads, so `gw ` matches `gw`: the query returns every matching raw row (no `DISTINCT`) and the
 * identities are compared here, byte by byte, as `reserved_names` in declared_tools.py. A failed read throws (SEC-9).
 */
async function loadReservedNames(query, manifestToolNames) {
  if (!manifestToolNames.size) return new Set();
  const wanted = new Set([...manifestToolNames].map((n) => keyIdentity(n)
    .slice('CONFIG__TOOLS__'.length, -'__IS_ENABLED'.length).toLowerCase()));
  const [rows] = await queryModuleTool(query,
    'SELECT tool_name FROM module_tool WHERE tool_key IN (?) LIMIT ?', [[...wanted], RESERVED_LIMIT + 1]);
  // A cut read could omit a reservation: fail closed (SEC-9, SCL-1).
  if (rows.length > RESERVED_LIMIT) throw new Error(`more than ${RESERVED_LIMIT} module_tool names share a wanted key`);
  const held = new Set(rows.map((r) => keyIdentity(r.tool_name)));
  return new Set([...manifestToolNames].filter((n) => held.has(keyIdentity(n))));
}

// The toolbox DB user has table grants only (db_grants.py), so MySQL answers a table it may not read
// with "denied", never "missing": it does not tell a user what exists.
const NOT_READABLE = new Set(['ER_NO_SUCH_TABLE', 'ER_TABLEACCESS_DENIED_ERROR']);

/**
 * A `module_tool` read. Before migration 064 runs (an upgrade: the toolbox starts before cron runs
 * `setup:upgrade`, and cron waits for a healthy toolbox) the table is missing or not granted yet, and the
 * answer is "no rows":
 * - `schema_migration` has no 064 row: a pre-migration database holds no row and no reservation.
 * - `schema_migration` is denied too: the grants predate 064, because the grants that `setup:upgrade`
 *   writes after migration 064 always include it. The migration has not run.
 * A missing table after 064 ran is schema loss (a restore without it): its reservations are unknown, so
 * the read throws (SEC-9). So does every other error.
 */
async function queryModuleTool(query, sql, params) {
  try {
    return await query(sql, params);
  } catch (err) {
    if (!NOT_READABLE.has(err?.code)) throw err;
    let applied;
    try {
      [applied] = await query(
        "SELECT version FROM schema_migration WHERE version = '064_module_tool' AND module = 'framework'",
      );
    } catch (stateErr) {
      if (stateErr?.code === 'ER_TABLEACCESS_DENIED_ERROR') return [[]];
      throw stateErr;
    }
    if (applied.length) throw err;
    return [[]];
  }
}

/**
 * The names of a `module_tool` row, as `_CONNECTOR`/`_TOOL_PART` in declared_tools.py. A master switch
 * is a connector identifier (plan §2). A callable row is `<requires>__<tool part>`: the tool part is a
 * normalized remote name (plan §3), so it never starts with `_`, and `requires` alone names the
 * connector (`gw___search` is a tool of `gw_`, never of `gw`). A full name has <= 50 chars.
 */
const CONNECTOR = /^(?!.*__)[a-z][a-z0-9_]{1,15}$/;
const TOOL_PART = /^[a-z0-9][a-z0-9_]*$/;
const MAX_TOOL_NAME = 50;

/**
 * The rows that parse. A row with a wrong shape is skipped, so it cannot stop every module's registry.
 * TBX-2, SEC-9, as `_valid` in declared_tools.py: a master row is a connector identifier, and a callable
 * row is `<c>__<t>` with `requires === <c>`, a master row of its own module (among the rows read). No
 * other link counts: a native or another connector's master would open the row by a key that is not its
 * connector's switch.
 */
function parseDynamicRows(rows) {
  const skip = (name) => logToolboxRest('drift', 'WARN', `module_tool row '${name}' is skipped: a column has a wrong shape`);
  const parsed = rows.flatMap((r) => {
    const result = DynamicToolRow.safeParse(r);
    if (result.success) return [result.data];
    skip(r.tool_name);
    return [];
  });
  // PLN-3: a master counts only after its own row parsed and was approved, so a child of a malformed or
  // pending master is no declaration and never reaches context.dynamicTools.
  const masters = new Set(parsed.filter((r) => r.reviewed && CONNECTOR.test(r.tool_name)).map((r) => `${r.module}/${r.tool_name}`));
  const ownMaster = ({ tool_name: name, requires, module }) => (!name.includes('__') ? CONNECTOR.test(name)
    : typeof requires === 'string' && name.length <= MAX_TOOL_NAME && name.startsWith(`${requires}__`)
      && TOOL_PART.test(name.slice(requires.length + 2)) && masters.has(`${module}/${requires}`));
  return parsed.filter((r) => ownMaster(r) || (skip(r.tool_name), false));
}

/**
 * A manifest tool named like a connector row is a master-name collision (TBX-2). The whole connector
 * group is blocked: that row and the rows that require it. A valid callable row requires its own
 * connector, so `requires` is its group (PLN-3: never a name prefix, which would sweep `gw___search` of
 * `gw_` into the group of `gw`). The manifest tool keeps its name but is `reserved`: it never inherits
 * the enablement key the connector holds.
 */
function withoutCollidedRows(rows, reserved) {
  const reservedKeys = new Set([...reserved].map(keyIdentity));
  return rows.filter((r) => !reservedKeys.has(keyIdentity(String(r.tool_name)))
    && !(typeof r.requires === 'string' && reservedKeys.has(keyIdentity(r.requires))));
}

/**
 * Run `read(query)` on one connection, inside one REPEATABLE READ, read-only transaction WITH
 * CONSISTENT SNAPSHOT (plan §1, "One consistent read"): every statement of `read` sees one moment.
 * The connection is held only for the reads, so `read` must use `query`, never the pool (its limit
 * is small: a pool read inside would wait for the connection this one holds). A connection whose
 * ROLLBACK fails is destroyed, never pooled with an open snapshot. A snapshot that cannot open is
 * a DB failure (503), as for the strict scope loaders.
 */
export async function withConsistentSnapshot(read) {
  let conn;
  try {
    conn = await getCronPool().getConnection();
    await conn.query('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ');
    await conn.query('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY');
  } catch (err) {
    conn?.destroy();
    throw new ScopeUnavailableError(`registry snapshot failed: ${errorCategory(err)}`);
  }
  try {
    return await read((sql, params) => conn.query(sql, params));
  } finally {
    try {
      await conn.query('ROLLBACK');
      conn.release();
    } catch {
      conn.destroy();
    }
  }
}

/**
 * Does a connector's name collide with a native tool name now (TBX-2)? The per-call check uses it on
 * the live snapshot, so a native tool declared after a session opened still blocks the group.
 */
export async function dynamicRowCollides(query, row, manifestToolNames) {
  const reserved = await loadReservedNames(query, manifestToolNames);
  return withoutCollidedRows([row], reserved).length === 0;
}

/**
 * The `dynamicToolGate` of each module that opted in (plan §1): the module's own check of its own state,
 * exported next to `register()`. It is loaded before any session, so the registry build can run its
 * batch form inside the snapshot. A file that fails to load has no gate; the module then fails to load in
 * the registration loop below, and its rows are unavailable there.
 */
async function loadDynamicGates(modules) {
  const gates = new Map();
  for (const mod of modules) {
    if (mod.dynamic_tools !== true) continue;
    for (const file of discoverToolboxFiles(mod._path)) {
      try {
        const loaded = await import(file);
        if (typeof loaded.dynamicToolGate === 'function') gates.set(mod.name, loaded.dynamicToolGate);
      } catch {
        // reported by the registration loop
      }
    }
  }
  return gates;
}

/**
 * The names of the rows a module's gate accepts, with ONE batch call per module on the registry's
 * snapshot, so the query count does not grow with the number of tools. A module with no gate accepts
 * all (the generic checks still apply). A gate that throws (its tables are missing, a failed read) accepts
 * none: that module lists nothing, and the others are not affected (SEC-9).
 */
async function gateAccepted(gates, rawRows, query) {
  const byModule = new Map();
  for (const r of rawRows) byModule.set(r.module, [...(byModule.get(r.module) ?? []), r]);
  const accepted = new Set();
  for (const [module, rows] of byModule) {
    const gate = gates.get(module);
    if (!gate) { for (const r of rows) accepted.add(r.tool_name); continue; }
    try {
      const names = typeof gate.many === 'function'
        ? await gate.many(rows, query)
        : new Set((await Promise.all(rows.map(async (r) => ((await gate(r, query)) ? r.tool_name : null)))).filter(Boolean));
      for (const name of names) accepted.add(name);
    } catch (err) {
      logToolboxRest('drift', 'WARN', `module '${module}' dynamic tool gate failed: ${errorCategory(err)}; its rows are not listed`);
    }
  }
  return accepted;
}

/**
 * `loadOverrides(query)`: the caller's scope loader, `{ overrides, agentViewMeta }`. It runs inside
 * the registry's snapshot, with the reservations and the rows (TBX-2: a key and its owner are read
 * from one moment). Without one, the lenient scoped loader of `agentViewId` runs.
 */
export async function registerTools(server, context, agentViewId = null, loadOverrides = null) {
  const modules = scanModules();
  const manifestTools = modules.flatMap((m) => (m.tools || []).map((t) => t.name));
  const manifestToolNames = new Set(manifestTools);
  const gates = await loadDynamicGates(modules);
  const { reserved, rawRows, accepted, overrides: dbOverrides, agentViewMeta } = await withConsistentSnapshot(async (query) => {
    // The reservation is read first: a cut reservation fails the registry before any row is read.
    const held = await loadReservedNames(query, manifestToolNames);
    const rows = await loadDynamicToolRows(
      query, modules.filter((m) => m.dynamic_tools === true).map((m) => m.name), manifestTools.length,
    );
    return {
      reserved: held,
      rawRows: rows,
      // The module's own gate, on the same snapshot as the rows and the approval (plan §1).
      accepted: await gateAccepted(gates, rows, query),
      ...(loadOverrides ? await loadOverrides(query) : await loadScopedDbOverrides(agentViewId, query)),
    };
  });
  for (const name of reserved) {
    logToolboxRest('drift', 'WARN', `module_tool connector '${name}' is blocked: a module.json declares that tool`);
  }
  // S23, TBX-2: only a row whose live hash the catalog approved is declared at all. A pending,
  // malformed or collided row is no name the gate, a module's register() or a session can use.
  const dynamicRows = parseDynamicRows(withoutCollidedRows(rawRows.filter((r) => accepted.has(r.tool_name)), reserved))
    .filter((r) => r.reviewed);
  const registrable = new Set(dynamicRows.map((r) => r.tool_name));
  const dynamicNames = new Set(rawRows.map((r) => r.tool_name));
  const globalOnly = new Set(dynamicRows.filter((r) => !r.tool_name.includes('__')).map((r) => r.tool_name));

  // Resolve module-level config (system.json fields) — passed to JS tools via context
  const moduleConfigs = await loadModuleConfigs(dbOverrides);
  const configDefaults = loadConfigDefaults();
  // `requires` on a module.json tools[] entry declares a toolset-master relationship: the tool
  // is available only if it AND every tool up its requires chain resolve '1'. Declaring it beats
  // a hand-written module-level early-return, which was invisible to Python (the admin Tools
  // screen would show a child enabled while the runtime denied it) and made per-tool keys dead.
  const requiresByTool = new Map();
  const declaredToolNames = new Set();          // union: used by the unscoped adapter/startup gate
  const declaredByModule = new Map();           // per module: used while a module's register() runs
  // A name two modules declare gets the union: an extra `stub-in-test` only stubs or refuses.
  const labelsByTool = new Map();
  for (const mod of modules) {
    const owned = new Set();
    for (const t of mod.tools || []) {
      if (t.name) { declaredToolNames.add(t.name); owned.add(t.name); }
      if (t.requires) requiresByTool.set(t.name, t.requires);
      if (t.name && Array.isArray(t.labels)) {
        const labels = labelsByTool.get(t.name) || new Set();
        for (const label of t.labels) if (typeof label === 'string') labels.add(label);
        labelsByTool.set(t.name, labels);
      }
    }
    for (const r of dynamicRows) {
      if (r.module !== mod.name) continue;
      declaredToolNames.add(r.tool_name); owned.add(r.tool_name);
      if (r.requires) requiresByTool.set(r.tool_name, r.requires);
      labelsByTool.set(r.tool_name, new Set(r.default_labels));
    }
    declaredByModule.set(mod.name, owned);
  }
  // Set while a module's register() runs, so both the gate and the server.tool wrapper can
  // attribute what they see to the module responsible.
  let currentModule = null;
  // Names a module ASKED about but nobody declares. A well-behaved module consults the gate and
  // skips registration, so it never reaches the server.tool wrapper below — without recording the
  // lookup, drift in a computed-name group (the browser passthrough) would be invisible: exactly
  // the case the runtime WARN exists for.
  const undeclaredLookups = [];

  // Declaration is REQUIRED, not just a display concern: `tool:enable` accepts any snake_case
  // name, so without this an operator could enable `browser_something_new` and a passthrough
  // loop would register a tool no manifest declares — invisible in admin.
  //
  // The declaration must belong to the module ASKING. Against the union, a module could compute
  // a name another module declares and enables, pass the gate, and register its own handler under
  // that module's grant — the per-module drift WARN only reports it afterwards, too late. Outside
  // a module's register() (`currentModule === null`: adapter tools, the startup REST pass) the
  // union is correct, since those names come from manifests by construction.
  const enabledCheck = (toolName) => {
    const owned = currentModule ? declaredByModule.get(currentModule) : declaredToolNames;
    const state = toolChainState(toolName, {
      declared: owned || new Set(), requiresByTool, dbOverrides, configDefaults, reserved, globalOnly,
    });
    if (state === 'undeclared' && currentModule) undeclaredLookups.push({ name: toolName, module: currentModule });
    return state === 'enabled';
  };
  const fileManager = createFileManager(moduleConfigs, context.log);
  const enrichedContext = {
    ...TOOLBOX_HELPERS,
    ...context,
    app: undefined,
    moduleConfigs,
    isToolEnabled: enabledCheck,
    fileManager,
    agentViewId,
    retentionPins: await discoverRetentionPins(),
  };

  // Build offload config for the result offload middleware
  const offloadConfig = {
    artifactsDir: context.artifactsDir,
    threshold: parseInt(moduleConfigs?.core?.['toolbox/result_offload/threshold'] || '20000', 10),
    sampleRows: parseInt(moduleConfigs?.core?.['toolbox/result_offload/sample_rows'] || '5', 10),
    textPreviewChars: parseInt(moduleConfigs?.core?.['toolbox/result_offload/text_preview_chars'] || '200', 10),
  };

  // Track all tool names registered on the server (adapter + JS module tools). currentModule is
  // set only while a module's register() runs, so a name is attributed to the module that
  // actually registered it — a name declared by a DIFFERENT module must not excuse it.
  const allToolNames = [];
  const registeredBy = [];
  // The dispatcher's registry: what executeTool runs, on both transports.
  const tools = new Map();
  const failedModules = new Set();
  const allTools = await loadTools(dbOverrides);
  const enabledTools = allTools.filter(t => enabledCheck(t.name));
  // An adapter tool registers outside any module's register(); its manifest names the module.
  const adapterModuleByName = new Map(enabledTools.map(t => [t.name, t.module]));
  const originalTool = server.tool.bind(server);
  server.tool = (name, desc, schema, handler, options = {}) => {
    // TBX-2: a name a connector holds is never a handler. A reserved native name stays the connector's
    // while its rows exist (also when its module is off), and a master switch has no handler (plan §2).
    if (reserved.has(name) || globalOnly.has(name)) {
      logToolboxRest('drift', 'WARN', `Module '${currentModule}' tried to register '${name}', a name a module_tool connector holds: refused`);
      return undefined;
    }
    // A dynamic name (a `module_tool` row, or `__` that no manifest name may hold) registers only if
    // its row is declared above: a module cannot list a tool that waits for review (TBX-2, S23).
    if (dynamicNames.has(name) || name.includes('__')) {
      if (!registrable.has(name)) {
        logToolboxRest('drift', 'WARN', `Module '${currentModule}' tried to register '${name}', which is not an approved module_tool row: refused`);
        return undefined;
      }
      // The module's own key and requires chain, also when the module did not ask the gate first.
      if (!enabledCheck(name)) return undefined;
    }
    allToolNames.push(name);
    if (currentModule) registeredBy.push({ name, module: currentModule });
    const strategy = options.resultStrategy !== undefined ? options.resultStrategy : 'text';
    const wrapped = wrapHandler(handler, name, strategy, offloadConfig);
    // `options.argumentSchema` is the full validator of a tool whose input is a JSON Schema (root rules kept).
    tools.set(name, {
      schema, argumentSchema: options.argumentSchema, handler: wrapped,
      module: currentModule ?? adapterModuleByName.get(name) ?? null,
    });
    return originalTool(name, desc, schema, wrapped);
  };

  // 1. Register config-driven adapter tools (filtered by is_enabled)
  const moduleToolTypes = getModuleToolTypes();
  const { healthchecks: adapterHealthchecks } = registerAdapterTools(
    server,
    enabledTools,
    moduleToolTypes,
    moduleConfigs,
    { sqlPoolRegistry: context.sqlPoolRegistry, log: context.log }
  );

  const healthchecks = [...adapterHealthchecks];

  // 2. Discover and register JS tools from modules
  // Sort modules by order field for deterministic registration
  const sorted = [...modules].sort((a, b) => (a.order || 100) - (b.order || 100));

  for (const mod of sorted) {
    const files = discoverToolboxFiles(mod._path);
    for (const file of files) {
      try {
        const toolModule = await import(file);
        if (Array.isArray(toolModule.converters)) {
          for (const conv of toolModule.converters) {
            fileManager.converterRegistry.register(conv);
          }
          logToolboxRest('discovery', 'OK', `Registered ${toolModule.converters.length} converter(s) from ${mod.name}/toolbox/${path.basename(file)}`);
        }
        if (typeof toolModule.register === 'function') {
          currentModule = mod.name;
          try {
            await toolModule.register(server, {
              ...enrichedContext, dynamicTools: dynamicRows.filter((r) => r.module === mod.name),
            });
          } finally {
            currentModule = null;
          }
          logToolboxRest('discovery', 'OK', `Registered toolbox/${path.basename(file)} from ${mod.name}`);
        } else if (!Array.isArray(toolModule.converters)) {
          logToolboxRest('discovery', 'SKIP', `${file} has no register() export`);
        }
        if (typeof toolModule.healthcheck === 'function') {
          healthchecks.push(() => toolModule.healthcheck(enrichedContext));
        }
      } catch (err) {
        failedModules.add(mod.name);
        logToolboxRest('discovery', 'ERROR', `Failed to load ${file}: ${err.message}`);
      }
    }
  }

  // The declarations are the admin Tools screen / tool:list source of truth: module.json tools[]
  // and, for a module with `dynamic_tools`, its approved module_tool rows (declared_tools.py). A
  // name registered here but absent there is live yet invisible and its tools/<name>/is_enabled key
  // cannot be flipped in admin. module:validate catches the string-literal cases statically; this
  // catches names computed at runtime too. Compared PER MODULE: a name declared by a DIFFERENT
  // module must not excuse it.
  const reported = new Map();   // module -> Set(name), so a repeat is reported once
  const undeclaredToolNames = [];
  // Both paths matter: a module that registers without consulting the gate (caught by
  // registeredBy) and one that consults it and is denied (caught by undeclaredLookups).
  for (const { name, module } of [...registeredBy, ...undeclaredLookups]) {
    let seenForModule = reported.get(module);
    if (!seenForModule) {
      seenForModule = new Set();
      reported.set(module, seenForModule);
    }
    if (seenForModule.has(name)) continue;
    seenForModule.add(name);
    if ((declaredByModule.get(module) || new Set()).has(name)) continue;
    undeclaredToolNames.push({ name, module });
  }
  undeclaredToolNames.sort((a, b) => a.name.localeCompare(b.name));
  for (const { name, module } of undeclaredToolNames) {
    logToolboxRest('drift', 'WARN',
      `Module '${module}' exposed or queried tool '${name}', which it does not declare — the gate ` +
      `denies undeclared names, and an undeclared tool would be invisible in the admin Tools screen ` +
      `and in tool:list. ` + (name.includes('__')
        ? `A name with '__' is declared only by an approved module_tool row of that module ("dynamic_tools": true).`
        : `Add it to that module's module.json tools[].`));
  }

  // A tool whose module failed to load is unavailable, not unknown: telling the caller
  // `not_found` would report a broken deployment as a caller mistake.
  const unavailableTools = new Set();
  for (const mod of failedModules) {
    for (const name of declaredByModule.get(mod) || []) unavailableTools.add(name);
  }
  const isEnabled = (toolName, overrides) => toolChainState(toolName, {
    declared: declaredToolNames, requiresByTool, dbOverrides: overrides, configDefaults, reserved, globalOnly,
  }) === 'enabled';
  // The manifest `labels`, plus `stub-in-test` for `tools/{name}/sensitive` = '1' in the module's
  // config.json — the compatibility translation ROADMAP.md lists for removal. A property of the
  // tool, so no scoped override (D-TEST-RUN-1).
  const defaultLabels = (toolName) => {
    const labels = new Set(labelsByTool.get(toolName));
    if (String(configDefaults[`tools/${toolName}/sensitive`] ?? '') === '1') labels.add('stub-in-test');
    return labels;
  };

  // The registered tools that a `module_tool` row declares, with the declaration this session listed. The
  // dispatcher re-checks that pair against the live row on every call (plan §1).
  const dynamic = new Map();
  for (const r of dynamicRows) {
    if (tools.has(r.tool_name)) dynamic.set(r.tool_name, { id: r.id, module: r.module, tool_name: r.tool_name, requires: r.requires, contract_hash: r.contract_hash });
  }
  return {
    toolNames: allToolNames, healthchecks, agentViewMeta, undeclaredToolNames,
    tools, unavailableTools, isEnabled, defaultLabels, dynamic, dynamicGates: gates, manifestToolNames,
  };
}
