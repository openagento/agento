import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { withConnection } from './fake-pool.js';
import fs from 'node:fs';
import path from 'node:path';
import { tempModulesDir, writeModule } from './module-dir.js';

// A registry build also reads `module_tool` (the reserved names): answer it with no rows, so a
// sequenced mock keeps answering the statements it was written for.
const withoutModuleToolRows = (query) => (sql, params) => (
  String(sql).includes('FROM module_tool') ? Promise.resolve([[]]) : query(sql, params));

describe('config-loader', () => {
  let loadTools, getModuleToolTypes;
  let tmpDir;
  const savedEnv = {};

  beforeEach(async () => {
    tmpDir = tempModulesDir('modules');

    // Save and set env — use CORE_MODULES_DIR for the new structure
    savedEnv.CORE_MODULES_DIR = process.env.CORE_MODULES_DIR;
    savedEnv.USER_MODULES_DIR = process.env.USER_MODULES_DIR;
    process.env.CORE_MODULES_DIR = tmpDir;
    process.env.USER_MODULES_DIR = path.join(tmpDir, '_nonexistent_');

    // Mock DB — no overrides by default
    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({
        query: vi.fn().mockResolvedValue([[]]),
      }),
    }));

    // Mock log
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');
    loadTools = mod.loadTools;
    getModuleToolTypes = mod.getModuleToolTypes;
  });

  afterEach(() => {
    if (savedEnv.CORE_MODULES_DIR === undefined) delete process.env.CORE_MODULES_DIR;
    else process.env.CORE_MODULES_DIR = savedEnv.CORE_MODULES_DIR;
    if (savedEnv.USER_MODULES_DIR === undefined) delete process.env.USER_MODULES_DIR;
    else process.env.USER_MODULES_DIR = savedEnv.USER_MODULES_DIR;

    // Clean env vars set during tests
    for (const key of Object.keys(process.env)) {
      if (key.startsWith('CONFIG__')) delete process.env[key];
    }

    fs.rmSync(tmpDir, { recursive: true, force: true });
    vi.resetModules();
  });

  function createModule(name, moduleJson, configJson) {
    writeModule(tmpDir, name, { 'module.json': moduleJson, ...(configJson && { 'config.json': configJson }) });
  }

  it('returns empty when no modules exist', async () => {
    const tools = await loadTools();
    expect(tools).toEqual([]);
  });

  it('skips directories starting with underscore', async () => {
    createModule('_example', { name: '_example', tools: [{ type: 'mysql', name: 'test', description: 'T', fields: {} }] });
    const tools = await loadTools();
    expect(tools).toEqual([]);
  });

  it('loads tool with config.json defaults', async () => {
    createModule('my-app', {
      name: 'my-app',
      tools: [{
        type: 'mysql',
        name: 'mysql_myapp',
        description: 'My DB',
        fields: {
          host: { type: 'string', label: 'Host' },
          port: { type: 'integer', label: 'Port' },
        },
      }],
    }, {
      tools: { mysql_myapp: { host: '10.0.0.1', port: 3306 } },
    });

    const tools = await loadTools();
    expect(tools).toHaveLength(1);
    expect(tools[0].name).toBe('mysql_myapp');
    expect(tools[0].type).toBe('mysql');
    expect(tools[0].module).toBe('my-app');
    expect(tools[0].config.host).toBe('10.0.0.1');
    expect(tools[0].config.port).toBe(3306); // config.json default
  });

  it('ENV var overrides config.json default', async () => {
    createModule('my-app', {
      name: 'my-app',
      tools: [{
        type: 'mysql',
        name: 'mysql_myapp',
        description: 'My DB',
        fields: { host: { type: 'string', label: 'Host' } },
      }],
    }, {
      tools: { mysql_myapp: { host: '10.0.0.1' } },
    });

    process.env.CONFIG__MY_APP__TOOLS__MYSQL_MYAPP__HOST = '10.0.0.99';

    const tools = await loadTools();
    expect(tools[0].config.host).toBe('10.0.0.99');
  });

  it('DB override beats config.json default', async () => {
    createModule('my-app', {
      name: 'my-app',
      tools: [{
        type: 'mysql',
        name: 'mysql_myapp',
        description: 'My DB',
        fields: { host: { type: 'string', label: 'Host' } },
      }],
    }, {
      tools: { mysql_myapp: { host: '10.0.0.1' } },
    });

    // Re-mock with DB override
    vi.resetModules();
    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({
        query: vi.fn().mockResolvedValue([[
          { path: 'my_app/tools/mysql_myapp/host', value: '10.0.0.50', encrypted: 0 },
        ]]),
      }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
    }));

    const mod = await import('../config-loader.js');
    const tools = await mod.loadTools();
    expect(tools[0].config.host).toBe('10.0.0.50');
  });

  it('resolves the standard per-tool SQL pool limit without a manifest field', async () => {
    createModule('my-app', {
      name: 'my-app',
      tools: [{
        type: 'mysql',
        name: 'mysql_myapp',
        description: 'My DB',
        fields: { host: { type: 'string', label: 'Host' } },
      }],
    });

    const tools = await loadTools({
      'my_app/tools/mysql_myapp/client_connection_pool_max_per_tool': {
        value: '7',
        encrypted: false,
      },
    });

    expect(tools[0].config.client_connection_pool_max_per_tool).toBe('7');
  });

  it('returns null for unresolved field without default', async () => {
    createModule('my-app', {
      name: 'my-app',
      tools: [{
        type: 'mysql',
        name: 'mysql_myapp',
        description: 'My DB',
        fields: { pass: { type: 'obscure', label: 'Password' } },
      }],
    });

    const tools = await loadTools();
    expect(tools[0].config.pass).toBeNull();
  });

  it('getModuleToolTypes returns unique types across modules', () => {
    createModule('app-a', {
      name: 'app-a',
      tools: [
        { type: 'mysql', name: 'a', description: 'A', fields: {} },
        { type: 'mssql', name: 'b', description: 'B', fields: {} },
      ],
    });
    createModule('app-b', {
      name: 'app-b',
      tools: [{ type: 'mysql', name: 'c', description: 'C', fields: {} }],
    });

    const types = getModuleToolTypes();
    expect(types).toEqual(new Set(['mysql', 'mssql']));
  });

  it('handles module without config.json gracefully', async () => {
    createModule('no-config', {
      name: 'no-config',
      tools: [{
        type: 'mysql',
        name: 'mysql_nc',
        description: 'NC',
        fields: { port: { type: 'integer', label: 'Port' } },
      }],
    });
    // No config.json created

    const tools = await loadTools();
    expect(tools[0].config.port).toBeNull(); // no config.json, no default
  });
});

describe('resolveModuleField', () => {
  let resolveModuleField;
  let resolveModuleFieldStrict;
  let tmpDir;
  const savedEnv = {};

  beforeEach(async () => {
    tmpDir = tempModulesDir('modcfg');

    savedEnv.CORE_MODULES_DIR = process.env.CORE_MODULES_DIR;
    savedEnv.USER_MODULES_DIR = process.env.USER_MODULES_DIR;
    process.env.CORE_MODULES_DIR = tmpDir;
    process.env.USER_MODULES_DIR = path.join(tmpDir, '_nonexistent_');

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({
        query: vi.fn().mockResolvedValue([[]]),
      }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');
    resolveModuleField = mod.resolveModuleField;
    resolveModuleFieldStrict = mod.resolveModuleFieldStrict;
  });

  afterEach(() => {
    if (savedEnv.CORE_MODULES_DIR === undefined) delete process.env.CORE_MODULES_DIR;
    else process.env.CORE_MODULES_DIR = savedEnv.CORE_MODULES_DIR;
    if (savedEnv.USER_MODULES_DIR === undefined) delete process.env.USER_MODULES_DIR;
    else process.env.USER_MODULES_DIR = savedEnv.USER_MODULES_DIR;

    for (const key of Object.keys(process.env)) {
      if (key.startsWith('CONFIG__')) delete process.env[key];
    }

    fs.rmSync(tmpDir, { recursive: true, force: true });
    vi.resetModules();
  });

  it('encodes a NESTED field the way the docs and the Python resolver do', () => {
    // `config_resolver.py:130` does .replace("/", "__"); the JS twin never did,
    // so `CONFIG__APP_MONITOR__ALERTS__SMTP_PASSWORD` — the documented name, and
    // the only way to configure alerting from ENV — could not be read at all.
    process.env.CONFIG__APP_MONITOR__ALERTS__SMTP_PASSWORD = 'from-env';
    expect(
      resolveModuleFieldStrict('app_monitor', 'alerts/smtp_password', {}, {}).value,
    ).toBe('from-env');
  });

  it('tells "stored but undecryptable" apart from "unset"', () => {
    expect(resolveModuleFieldStrict('core', 'smtp_pass', {}, {}))
      .toEqual({ value: null, state: 'unset' });
    // No AGENTO_ENCRYPTION_KEY in the test env, so an encrypted override cannot
    // be read — and must NOT come back looking absent.
    expect(resolveModuleFieldStrict('core', 'smtp_pass', {}, {
      'core/smtp_pass': { value: 'ciphertext', encrypted: true },
    })).toEqual({ value: null, state: 'undecryptable' });
  });

  it('returns null when no source and no config.json default', () => {
    const result = resolveModuleField('core', 'sql_timeout_seconds', {}, {});
    expect(result).toBeNull();
  });

  it('returns config.json default', () => {
    const result = resolveModuleField('core', 'sql_timeout_seconds', { sql_timeout_seconds: 600 }, {});
    expect(result).toBe(600);
  });

  it('ENV var overrides config.json default', () => {
    process.env.CONFIG__CORE__SQL_TIMEOUT_SECONDS = '120';
    const result = resolveModuleField('core', 'sql_timeout_seconds', { sql_timeout_seconds: 600 }, {});
    expect(result).toBe('120'); // raw string — coercion is caller's responsibility
  });

  it('DB override overrides config.json default', () => {
    const dbOverrides = { 'core/sql_timeout_seconds': { value: '90', encrypted: false } };
    const result = resolveModuleField('core', 'sql_timeout_seconds', { sql_timeout_seconds: 600 }, dbOverrides);
    expect(result).toBe('90');
  });

  it('returns null when no source at all', () => {
    const result = resolveModuleField('core', 'smtp_host', {}, {});
    expect(result).toBeNull();
  });
});

describe('loadModuleConfigs', () => {
  let loadModuleConfigs;
  let tmpDir;

  beforeEach(async () => {
    tmpDir = tempModulesDir('modcfg2');

    process.env.CORE_MODULES_DIR = tmpDir;
    process.env.USER_MODULES_DIR = path.join(tmpDir, '_nonexistent_');

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({
        query: vi.fn().mockResolvedValue([[]]),
      }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');
    loadModuleConfigs = mod.loadModuleConfigs;
  });

  afterEach(() => {
    delete process.env.CORE_MODULES_DIR;
    delete process.env.USER_MODULES_DIR;
    for (const key of Object.keys(process.env)) {
      if (key.startsWith('CONFIG__')) delete process.env[key];
    }
    fs.rmSync(tmpDir, { recursive: true, force: true });
    vi.resetModules();
  });

  it('resolves module config from system.json + config.json', async () => {
    const dir = path.join(tmpDir, 'mymod');
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, 'module.json'), JSON.stringify({ name: 'mymod' }));
    fs.writeFileSync(path.join(dir, 'system.json'), JSON.stringify({
      timeout: { type: 'integer' },
      label: { type: 'string' },
    }));
    fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({ timeout: 100, label: 'hello' }));

    const configs = await loadModuleConfigs();
    expect(configs.mymod.timeout).toBe(100);
    expect(configs.mymod.label).toBe('hello');
  });

  it('ENV override takes priority', async () => {
    const dir = path.join(tmpDir, 'mymod');
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, 'module.json'), JSON.stringify({ name: 'mymod' }));
    fs.writeFileSync(path.join(dir, 'system.json'), JSON.stringify({
      timeout: { type: 'integer' },
    }));
    fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({ timeout: 100 }));

    process.env.CONFIG__MYMOD__TIMEOUT = '999';
    const configs = await loadModuleConfigs();
    expect(configs.mymod.timeout).toBe('999');
  });

  it('returns empty for modules without system.json', async () => {
    const dir = path.join(tmpDir, 'bare');
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, 'module.json'), JSON.stringify({ name: 'bare' }));

    const configs = await loadModuleConfigs();
    expect(configs.bare).toBeUndefined();
  });
});

describe('loadScopedDbOverrides', () => {
  let loadScopedDbOverrides;
  let tmpDir;

  beforeEach(async () => {
    tmpDir = tempModulesDir('scoped');

    process.env.CORE_MODULES_DIR = tmpDir;
    process.env.USER_MODULES_DIR = path.join(tmpDir, '_nonexistent_');
  });

  afterEach(() => {
    delete process.env.CORE_MODULES_DIR;
    delete process.env.USER_MODULES_DIR;
    fs.rmSync(tmpDir, { recursive: true, force: true });
    vi.resetModules();
  });

  it('returns global overrides when agentViewId is null', async () => {
    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({
        query: vi.fn().mockResolvedValue([[
          { path: 'jira/jira_host', value: 'https://jira.example.com', encrypted: 0 },
        ]]),
      }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
      createScopedLogger: vi.fn(),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');
    loadScopedDbOverrides = mod.loadScopedDbOverrides;

    const { overrides, agentViewMeta } = await loadScopedDbOverrides(null);
    expect(agentViewMeta).toBeNull();
    expect(overrides['jira/jira_host'].value).toBe('https://jira.example.com');
  });

  it('layers workspace and agent_view overrides on top of global', async () => {
    const queryMock = vi.fn()
      // 1st call: global defaults (loadDbOverrides)
      .mockResolvedValueOnce([[
        { path: 'jira/jira_host', value: 'https://global.jira.com', encrypted: 0 },
        { path: 'core/timeout', value: '30', encrypted: 0 },
      ]])
      // 2nd call: agent_view lookup
      .mockResolvedValueOnce([[
        { id: 5, workspace_id: 2, label: 'Dev Agent', workspace_code: 'acme', agent_view_code: 'dev' },
      ]])
      // 3rd call: workspace overrides
      .mockResolvedValueOnce([[
        { path: 'jira/jira_host', value: 'https://ws.jira.com', encrypted: 0 },
      ]])
      // 4th call: agent_view overrides
      .mockResolvedValueOnce([[
        { path: 'jira/jira_host', value: 'https://av.jira.com', encrypted: 0 },
      ]]);

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: queryMock }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
      createScopedLogger: vi.fn(),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');

    const { overrides, agentViewMeta } = await mod.loadScopedDbOverrides(5);
    expect(agentViewMeta).toEqual({
      id: 5,
      label: 'Dev Agent',
      workspaceId: 2,
      workspaceCode: 'acme',
      agentViewCode: 'dev',
    });
    // agent_view override wins
    expect(overrides['jira/jira_host'].value).toBe('https://av.jira.com');
    // global value preserved for non-overridden path
    expect(overrides['core/timeout'].value).toBe('30');
  });

  it('returns global config when agent_view not found', async () => {
    const queryMock = vi.fn()
      // global defaults
      .mockResolvedValueOnce([[
        { path: 'core/timeout', value: '30', encrypted: 0 },
      ]])
      // agent_view lookup — not found
      .mockResolvedValueOnce([[]]);

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: queryMock }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
      createScopedLogger: vi.fn(),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');

    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const { overrides, agentViewMeta } = await mod.loadScopedDbOverrides(999);
    expect(agentViewMeta).toBeNull();
    expect(overrides['core/timeout'].value).toBe('30');
    expect(warnSpy).toHaveBeenCalledWith(expect.stringContaining('agent_view_id=999 not found'));
    warnSpy.mockRestore();
  });

  it('workspace overrides global but agent_view overrides workspace', async () => {
    const queryMock = vi.fn()
      // global
      .mockResolvedValueOnce([[
        { path: 'app/color', value: 'red', encrypted: 0 },
      ]])
      // agent_view lookup
      .mockResolvedValueOnce([[{ id: 1, workspace_id: 10, label: 'QA', workspace_code: 'acme', agent_view_code: 'av1' }]])
      // workspace overrides
      .mockResolvedValueOnce([[
        { path: 'app/color', value: 'blue', encrypted: 0 },
      ]])
      // agent_view overrides — no override for this path
      .mockResolvedValueOnce([[]]);

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: queryMock }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
      createScopedLogger: vi.fn(),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');

    const { overrides } = await mod.loadScopedDbOverrides(1);
    // workspace override wins over global (no agent_view override)
    expect(overrides['app/color'].value).toBe('blue');
  });
});

describe('toolbox discovery', () => {
  let scanModules;
  let tmpDir;

  beforeEach(async () => {
    tmpDir = tempModulesDir('discovery');

    process.env.CORE_MODULES_DIR = tmpDir;
    process.env.USER_MODULES_DIR = path.join(tmpDir, '_nonexistent_');

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({
        query: vi.fn().mockResolvedValue([[]]),
      }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');
    scanModules = mod.scanModules;
  });

  afterEach(() => {
    delete process.env.CORE_MODULES_DIR;
    delete process.env.USER_MODULES_DIR;
    fs.rmSync(tmpDir, { recursive: true, force: true });
    vi.resetModules();
  });

  it('scans core modules directory', () => {
    const dir = path.join(tmpDir, 'test-mod');
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, 'module.json'), JSON.stringify({ name: 'test-mod' }));

    const modules = scanModules();
    expect(modules).toHaveLength(1);
    expect(modules[0].name).toBe('test-mod');
    expect(modules[0]._path).toBe(dir);
  });

  it('scans both core and user module directories', () => {
    const userDir = path.join(tmpDir, '_user_');
    fs.mkdirSync(userDir, { recursive: true });
    process.env.USER_MODULES_DIR = userDir;

    // Core module
    const coreDir = path.join(tmpDir, 'core-mod');
    fs.mkdirSync(coreDir, { recursive: true });
    fs.writeFileSync(path.join(coreDir, 'module.json'), JSON.stringify({ name: 'core-mod' }));

    // User module
    const userModDir = path.join(userDir, 'user-mod');
    fs.mkdirSync(userModDir, { recursive: true });
    fs.writeFileSync(path.join(userModDir, 'module.json'), JSON.stringify({ name: 'user-mod' }));

    // Re-import to pick up new USER_MODULES_DIR
    vi.resetModules();
    // Need synchronous re-read — scanModules reads env at import time
    // For this test, directly call with the updated env
    const modules = scanModules();
    expect(modules.map(m => m.name)).toContain('core-mod');
  });

  // A module turned off with `module:disable` is gone from every toolbox path — tools,
  // auth sources, REST routes, config defaults — because they all start from scanModules().
  describe('app/etc/modules.json', () => {
    const etc = () => path.join(tmpDir, '_etc_');
    const mods = (...names) => {
      for (const name of names) {
        fs.mkdirSync(path.join(tmpDir, name), { recursive: true });
        fs.writeFileSync(path.join(tmpDir, name, 'module.json'), JSON.stringify({ name }));
      }
    };
    const status = (text) => { fs.mkdirSync(etc(), { recursive: true }); fs.writeFileSync(path.join(etc(), 'modules.json'), text); };
    beforeEach(() => { process.env.APP_ETC_DIR = etc(); mods('on-mod', 'off-mod'); });
    afterEach(() => { delete process.env.APP_ETC_DIR; });
    const names = () => scanModules().map(m => m.name).sort();

    it('leaves out a module set to false', () => {
      status(JSON.stringify({ 'off-mod': false, 'on-mod': true }));
      expect(names()).toEqual(['on-mod']);
    });

    it('keeps a module the file does not list', () => {
      status(JSON.stringify({ 'off-mod': false }));
      expect(names()).toEqual(['on-mod']);
    });

    it('keeps every module when the file is absent or unparseable', () => {
      expect(names()).toEqual(['off-mod', 'on-mod']);
      status('{not json');
      expect(names()).toEqual(['off-mod', 'on-mod']);
    });

    it('applies a change without a restart', () => {
      status(JSON.stringify({}));
      expect(names()).toEqual(['off-mod', 'on-mod']);
      status(JSON.stringify({ 'off-mod': false }));
      expect(names()).toEqual(['on-mod']);
    });
  });
});

describe('isToolEnabled', () => {
  let isToolEnabled;

  beforeEach(async () => {
    vi.resetModules();
    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: vi.fn().mockResolvedValue([[]]) }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
      createScopedLogger: vi.fn(),
    }));
    const mod = await import('../config-loader.js');
    isToolEnabled = mod.isToolEnabled;
  });

  afterEach(() => {
    vi.resetModules();
  });

  it('returns false when no is_enabled config exists (opt-in default)', () => {
    expect(isToolEnabled('mysql_test', {})).toBe(false);
  });

  it('returns true when is_enabled is "1"', () => {
    const overrides = { 'tools/mysql_test/is_enabled': { value: '1', encrypted: false } };
    expect(isToolEnabled('mysql_test', overrides)).toBe(true);
  });

  it('returns false when is_enabled is "0"', () => {
    const overrides = { 'tools/mysql_test/is_enabled': { value: '0', encrypted: false } };
    expect(isToolEnabled('mysql_test', overrides)).toBe(false);
  });

  it('returns false for a tool with no own is_enabled row even if others are set', () => {
    const overrides = { 'tools/other_tool/is_enabled': { value: '1', encrypted: false } };
    expect(isToolEnabled('mysql_test', overrides)).toBe(false);
  });

  it('three-state: merged "0" (agent_view) overriding inherited "1" stays disabled', () => {
    // loadScopedDbOverrides merges the chain into one value before this runs,
    // so an agent_view '0' that overrode a default '1' arrives here as '0'.
    const overrides = { 'tools/mysql_test/is_enabled': { value: '0', encrypted: false } };
    expect(isToolEnabled('mysql_test', overrides)).toBe(false);
  });

  it('enabled via a config.json "1" default when no DB row (first-class tool)', () => {
    const configDefaults = { 'tools/email_send/is_enabled': '1' };
    expect(isToolEnabled('email_send', {}, configDefaults)).toBe(true);
  });

  it('DB "0" overrides a config.json "1" default', () => {
    const dbOverrides = { 'tools/email_send/is_enabled': { value: '0', encrypted: false } };
    const configDefaults = { 'tools/email_send/is_enabled': '1' };
    expect(isToolEnabled('email_send', dbOverrides, configDefaults)).toBe(false);
  });
});

describe('resolveConfigValue', () => {
  let resolveConfigValue;

  beforeEach(async () => {
    vi.resetModules();
    vi.doMock('../db.js', () => ({ getCronPool: () => withConnection({ query: vi.fn().mockResolvedValue([[]]) }) }));
    vi.doMock('../log.js', () => ({ logToolboxMcp: vi.fn(), logToolboxRest: vi.fn(), logPublisher: vi.fn(), createScopedLogger: vi.fn() }));
    const mod = await import('../config-loader.js');
    resolveConfigValue = mod.resolveConfigValue;
  });

  afterEach(() => {
    delete process.env.CONFIG__TOOLS__EMAIL_SEND__IS_ENABLED;
    vi.resetModules();
  });

  it('precedence ENV > DB > config.json', () => {
    const dbOverrides = { 'tools/email_send/is_enabled': { value: '0', encrypted: false } };
    const configDefaults = { 'tools/email_send/is_enabled': '1' };
    // config.json only
    expect(resolveConfigValue('tools/email_send/is_enabled', {}, configDefaults)).toBe('1');
    // DB beats config.json
    expect(resolveConfigValue('tools/email_send/is_enabled', dbOverrides, configDefaults)).toBe('0');
    // ENV beats both
    process.env.CONFIG__TOOLS__EMAIL_SEND__IS_ENABLED = '1';
    expect(resolveConfigValue('tools/email_send/is_enabled', dbOverrides, configDefaults)).toBe('1');
  });

  it('returns null when no source has the path', () => {
    expect(resolveConfigValue('tools/unknown/is_enabled', {}, {})).toBe(null);
  });

  // The raw-path resolver is the sibling of resolveModuleField; a field that refuses the ENV
  // source must refuse it through BOTH entrypoints, or the raw one is the way around it.
  it('ignores a CONFIG__ env override for a field declaring allowEnv:false', () => {
    process.env.CONFIG__TOOLS__EMAIL_SEND__IS_ENABLED = 'from-env';
    const dbOverrides = { 'tools/email_send/is_enabled': { value: 'from-db', encrypted: false } };
    expect(
      resolveConfigValue('tools/email_send/is_enabled', dbOverrides, {}, { allowEnv: false }),
    ).toBe('from-db');
    // No metadata (and allowEnv:true) keeps the ENV source, so the default path is unchanged.
    expect(resolveConfigValue('tools/email_send/is_enabled', dbOverrides, {})).toBe('from-env');
    expect(
      resolveConfigValue('tools/email_send/is_enabled', dbOverrides, {}, { allowEnv: true }),
    ).toBe('from-env');
  });
});

describe('registerTools integration', () => {
  let tmpDir;

  beforeEach(() => {
    tmpDir = tempModulesDir('reg');
    process.env.CORE_MODULES_DIR = tmpDir;
    process.env.USER_MODULES_DIR = path.join(tmpDir, '_nonexistent_');
  });

  afterEach(() => {
    delete process.env.CORE_MODULES_DIR;
    delete process.env.USER_MODULES_DIR;
    for (const key of Object.keys(process.env)) {
      if (key.startsWith('CONFIG__')) delete process.env[key];
    }
    fs.rmSync(tmpDir, { recursive: true, force: true });
    vi.resetModules();
  });

  function createModule(name, moduleJson, configJson) {
    writeModule(tmpDir, name, { 'module.json': moduleJson, ...(configJson && { 'config.json': configJson }) });
  }

  it('adapter tools use scoped config from agent_view', async () => {
    createModule('myapp', {
      name: 'myapp',
      tools: [{
        type: 'mysql', name: 'mysql_prod', description: 'Prod DB',
        fields: { host: { type: 'string' }, pass: { type: 'obscure' } },
      }],
    });

    // global has no host, agent_view scope provides it
    const queryMock = vi.fn()
      .mockResolvedValueOnce([[]])  // global: empty
      .mockResolvedValueOnce([[{ id: 2, workspace_id: 1, label: 'Dev', workspace_code: 'acme', agent_view_code: 'av2' }]])  // agent_view lookup
      .mockResolvedValueOnce([[]])  // workspace: empty
      .mockResolvedValueOnce([[  // agent_view scope
        { path: 'tools/mysql_prod/is_enabled', value: '1', encrypted: 0 },
        { path: 'myapp/tools/mysql_prod/host', value: 'scoped-db.internal', encrypted: 0 },
        { path: 'myapp/tools/mysql_prod/pass', value: 'secret', encrypted: 0 },
      ]]);

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: withoutModuleToolRows(queryMock) }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
      createScopedLogger: vi.fn(),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn((_server, tools) => ({ names: tools.map(t => t.name), healthchecks: [] })),
    }));

    vi.resetModules();
    const { registerAdapterTools } = await import('../adapters/index.js');
    const mod = await import('../config-loader.js');
    const mockServer = { tool: vi.fn() };
    const sqlPoolRegistry = { createPoolHandle: vi.fn() };
    const mockContext = { log: vi.fn(), db: {}, playwright: {}, sqlPoolRegistry };

    await mod.registerTools(mockServer, mockContext, 2);

    // Adapter should receive tool with scoped config
    const calledTools = registerAdapterTools.mock.calls[0][1];
    expect(calledTools).toHaveLength(1);
    expect(calledTools[0].config.host).toBe('scoped-db.internal');
    expect(calledTools[0].config.pass).toBe('secret');
    // The session logger must reach the adapters, so adapter tool invocations name the
    // verified caller.
    expect(registerAdapterTools.mock.calls[0][4]).toEqual({ sqlPoolRegistry, log: mockContext.log });
  });

  it('is_enabled=0 at agent_view scope filters out adapter tool', async () => {
    createModule('myapp', {
      name: 'myapp',
      tools: [{
        type: 'mysql', name: 'mysql_prod', description: 'Prod DB',
        fields: { host: { type: 'string' } },
      }],
    }, { tools: { mysql_prod: { host: '10.0.0.1' } } });

    const queryMock = vi.fn()
      .mockResolvedValueOnce([[]])  // global
      .mockResolvedValueOnce([[{ id: 3, workspace_id: 1, label: 'QA', workspace_code: 'acme', agent_view_code: 'av3' }]])  // agent_view lookup
      .mockResolvedValueOnce([[]])  // workspace
      .mockResolvedValueOnce([[  // agent_view: disable tool
        { path: 'tools/mysql_prod/is_enabled', value: '0', encrypted: 0 },
      ]]);

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: withoutModuleToolRows(queryMock) }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
      createScopedLogger: vi.fn(),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn((_server, tools) => ({ names: tools.map(t => t.name), healthchecks: [] })),
    }));

    vi.resetModules();
    const { registerAdapterTools } = await import('../adapters/index.js');
    const mod = await import('../config-loader.js');
    const mockServer = { tool: vi.fn() };
    const mockContext = { log: vi.fn(), db: {}, playwright: {} };

    await mod.registerTools(mockServer, mockContext, 3);

    // Tool should be filtered out
    const calledTools = registerAdapterTools.mock.calls[0][1];
    expect(calledTools).toHaveLength(0);
  });

  it('isToolEnabled available to JS module tools via context', async () => {
    const modDir = path.join(tmpDir, 'testmod');
    fs.mkdirSync(path.join(modDir, 'toolbox'), { recursive: true });
    fs.writeFileSync(path.join(modDir, 'module.json'), JSON.stringify({ name: 'testmod' }));
    const capturePath = path.join(tmpDir, '_capture.json');
    fs.writeFileSync(path.join(modDir, 'toolbox', 'probe.js'),
      `import fs from 'fs';
       export function register(server, ctx) {
         fs.writeFileSync(${JSON.stringify(capturePath)}, JSON.stringify({
           hasFn: typeof ctx.isToolEnabled === 'function',
           emailEnabled: ctx.isToolEnabled('email_send'),
           hasApp: !!ctx.app,
         }));
       }`
    );

    // Disable email_send in DB
    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({
        query: vi.fn().mockResolvedValue([[
          { path: 'tools/email_send/is_enabled', value: '0', encrypted: 0 },
        ]]),
      }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
      createScopedLogger: vi.fn(),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn(() => ({ names: [], healthchecks: [] })),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');
    const mockServer = { tool: vi.fn() };
    const mockContext = { app: { post: vi.fn() }, log: vi.fn(), db: {}, playwright: {} };

    await mod.registerTools(mockServer, mockContext);

    const captured = JSON.parse(fs.readFileSync(capturePath, 'utf-8'));
    expect(captured.hasFn).toBe(true);
    expect(captured.emailEnabled).toBe(false);
    expect(captured.hasApp).toBe(false);
  });

  it('no agent_view_id serves only globally enabled tools (opt-in)', async () => {
    createModule('myapp', {
      name: 'myapp',
      tools: [
        { type: 'mysql', name: 'mysql_a', description: 'A', fields: { host: { type: 'string' } } },
        { type: 'mysql', name: 'mysql_b', description: 'B', fields: { host: { type: 'string' } } },
      ],
    }, { tools: { mysql_a: { host: 'a.db' }, mysql_b: { host: 'b.db' } } });

    // Opt-in: enable mysql_a globally; mysql_b has no '1' row so it stays disabled.
    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({
        query: vi.fn().mockResolvedValue([[
          { path: 'tools/mysql_a/is_enabled', value: '1', encrypted: 0 },
        ]]),
      }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(),
      logToolboxRest: vi.fn(),
      logPublisher: vi.fn(),
      createScopedLogger: vi.fn(),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn((_server, tools) => ({ names: tools.map(t => t.name), healthchecks: [] })),
    }));

    vi.resetModules();
    const { registerAdapterTools } = await import('../adapters/index.js');
    const mod = await import('../config-loader.js');
    const mockServer = { tool: vi.fn() };
    const mockContext = { log: vi.fn(), db: {}, playwright: {} };

    await mod.registerTools(mockServer, mockContext);  // no agentViewId

    const calledTools = registerAdapterTools.mock.calls[0][1];
    expect(calledTools).toHaveLength(1);
    expect(calledTools[0].name).toBe('mysql_a');
  });

  it('same module, two agent_views: one sees all tools, other has tool disabled', async () => {
    createModule('erp', {
      name: 'erp',
      tools: [
        { type: 'mysql', name: 'erp_read', description: 'ERP Read', fields: { host: { type: 'string' } } },
        { type: 'mysql', name: 'erp_write', description: 'ERP Write', fields: { host: { type: 'string' } } },
      ],
    }, { tools: { erp_read: { host: 'db.internal' }, erp_write: { host: 'db.internal' } } });

    // --- Agent view 10 (developer): both tools explicitly enabled (opt-in) ---
    const queryDev = vi.fn()
      .mockResolvedValueOnce([[]])  // global overrides
      .mockResolvedValueOnce([[{ id: 10, workspace_id: 1, label: 'Developer', workspace_code: 'acme', agent_view_code: 'av10' }]])  // agent_view lookup
      .mockResolvedValueOnce([[]])  // workspace overrides
      .mockResolvedValueOnce([[  // agent_view overrides: enable both
        { path: 'tools/erp_read/is_enabled', value: '1', encrypted: 0 },
        { path: 'tools/erp_write/is_enabled', value: '1', encrypted: 0 },
      ]]);

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: withoutModuleToolRows(queryDev) }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(), logToolboxRest: vi.fn(), logPublisher: vi.fn(), createScopedLogger: vi.fn(),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn((_server, tools) => ({ names: tools.map(t => t.name), healthchecks: [] })),
    }));

    vi.resetModules();
    let adapterMod = await import('../adapters/index.js');
    let mod = await import('../config-loader.js');
    let mockServer = { tool: vi.fn() };

    await mod.registerTools(mockServer, { log: vi.fn(), db: {}, playwright: {} }, 10);

    const devTools = adapterMod.registerAdapterTools.mock.calls[0][1];
    expect(devTools).toHaveLength(2);
    expect(devTools.map(t => t.name).sort()).toEqual(['erp_read', 'erp_write']);

    // --- Agent view 20 (qa-tester): erp_read enabled, erp_write explicitly disabled ---
    const queryQa = vi.fn()
      .mockResolvedValueOnce([[]])  // global overrides
      .mockResolvedValueOnce([[{ id: 20, workspace_id: 1, label: 'QA Tester', workspace_code: 'acme', agent_view_code: 'av20' }]])  // agent_view lookup
      .mockResolvedValueOnce([[]])  // workspace overrides
      .mockResolvedValueOnce([[  // agent_view overrides: enable erp_read, disable erp_write
        { path: 'tools/erp_read/is_enabled', value: '1', encrypted: 0 },
        { path: 'tools/erp_write/is_enabled', value: '0', encrypted: 0 },
      ]]);

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: withoutModuleToolRows(queryQa) }),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn((_server, tools) => ({ names: tools.map(t => t.name), healthchecks: [] })),
    }));

    vi.resetModules();
    adapterMod = await import('../adapters/index.js');
    mod = await import('../config-loader.js');
    mockServer = { tool: vi.fn() };

    await mod.registerTools(mockServer, { log: vi.fn(), db: {}, playwright: {} }, 20);

    const qaTools = adapterMod.registerAdapterTools.mock.calls[0][1];
    expect(qaTools).toHaveLength(1);
    expect(qaTools[0].name).toBe('erp_read');
  });

  it('workspace-level disable inherited by agent_view, agent_view re-enable overrides', async () => {
    createModule('crm', {
      name: 'crm',
      tools: [
        { type: 'mysql', name: 'crm_search', description: 'CRM Search', fields: { host: { type: 'string' } } },
      ],
    }, { tools: { crm_search: { host: 'crm.internal' } } });

    // Agent view 30: workspace disables crm_search, agent_view does NOT re-enable
    const queryInherited = vi.fn()
      .mockResolvedValueOnce([[]])  // global
      .mockResolvedValueOnce([[{ id: 30, workspace_id: 5, label: 'Restricted', workspace_code: 'acme', agent_view_code: 'av30' }]])
      .mockResolvedValueOnce([[  // workspace: disable
        { path: 'tools/crm_search/is_enabled', value: '0', encrypted: 0 },
      ]])
      .mockResolvedValueOnce([[]]);  // agent_view: empty (inherits workspace disable)

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: withoutModuleToolRows(queryInherited) }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(), logToolboxRest: vi.fn(), logPublisher: vi.fn(), createScopedLogger: vi.fn(),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn((_server, tools) => ({ names: tools.map(t => t.name), healthchecks: [] })),
    }));

    vi.resetModules();
    let adapterMod = await import('../adapters/index.js');
    let mod = await import('../config-loader.js');

    await mod.registerTools({ tool: vi.fn() }, { log: vi.fn(), db: {}, playwright: {} }, 30);

    let tools = adapterMod.registerAdapterTools.mock.calls[0][1];
    expect(tools).toHaveLength(0);  // workspace disable inherited

    // Agent view 31: same workspace disables crm_search, but agent_view RE-ENABLES
    const queryOverride = vi.fn()
      .mockResolvedValueOnce([[]])  // global
      .mockResolvedValueOnce([[{ id: 31, workspace_id: 5, label: 'Privileged', workspace_code: 'acme', agent_view_code: 'av31' }]])
      .mockResolvedValueOnce([[  // workspace: disable
        { path: 'tools/crm_search/is_enabled', value: '0', encrypted: 0 },
      ]])
      .mockResolvedValueOnce([[  // agent_view: re-enable
        { path: 'tools/crm_search/is_enabled', value: '1', encrypted: 0 },
      ]]);

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: withoutModuleToolRows(queryOverride) }),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn((_server, tools) => ({ names: tools.map(t => t.name), healthchecks: [] })),
    }));

    vi.resetModules();
    adapterMod = await import('../adapters/index.js');
    mod = await import('../config-loader.js');

    await mod.registerTools({ tool: vi.fn() }, { log: vi.fn(), db: {}, playwright: {} }, 31);

    tools = adapterMod.registerAdapterTools.mock.calls[0][1];
    expect(tools).toHaveLength(1);
    expect(tools[0].name).toBe('crm_search');
  });

  it('agent_view inherits an enable ("1") set at workspace scope (opt-in)', async () => {
    createModule('crm', {
      name: 'crm',
      tools: [
        { type: 'mysql', name: 'crm_search', description: 'CRM Search', fields: { host: { type: 'string' } } },
      ],
    }, { tools: { crm_search: { host: 'crm.internal' } } });

    // workspace enables crm_search; agent_view has no row -> inherits the enable
    const queryInherit = vi.fn()
      .mockResolvedValueOnce([[]])  // global
      .mockResolvedValueOnce([[{ id: 50, workspace_id: 7, label: 'Team', workspace_code: 'acme', agent_view_code: 'av50' }]])
      .mockResolvedValueOnce([[  // workspace: enable
        { path: 'tools/crm_search/is_enabled', value: '1', encrypted: 0 },
      ]])
      .mockResolvedValueOnce([[]]);  // agent_view: empty -> inherits workspace enable

    vi.doMock('../db.js', () => ({ getCronPool: () => withConnection({ query: withoutModuleToolRows(queryInherit) }) }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(), logToolboxRest: vi.fn(), logPublisher: vi.fn(), createScopedLogger: vi.fn(),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn((_server, tools) => ({ names: tools.map(t => t.name), healthchecks: [] })),
    }));

    vi.resetModules();
    const adapterMod = await import('../adapters/index.js');
    const mod = await import('../config-loader.js');

    await mod.registerTools({ tool: vi.fn() }, { log: vi.fn(), db: {}, playwright: {} }, 50);

    const tools = adapterMod.registerAdapterTools.mock.calls[0][1];
    expect(tools).toHaveLength(1);
    expect(tools[0].name).toBe('crm_search');
  });

  it('JS module tools also filtered by scoped is_enabled per agent_view', async () => {
    const modDir = path.join(tmpDir, 'notifier');
    fs.mkdirSync(path.join(modDir, 'toolbox'), { recursive: true });
    fs.writeFileSync(path.join(modDir, 'module.json'), JSON.stringify({ name: 'notifier' }));
    const capturePath = path.join(tmpDir, '_js_tool_capture.json');
    fs.writeFileSync(path.join(modDir, 'toolbox', 'slack.js'),
      `import fs from 'fs';
       export function register(server, ctx) {
         const enabled = ctx.isToolEnabled('slack_notify');
         fs.writeFileSync(${JSON.stringify(capturePath)}, JSON.stringify({ enabled }));
         if (enabled) server.tool('slack_notify', 'Send Slack', {}, () => {});
       }`
    );

    // Agent view 40: disable slack_notify
    const queryMock = vi.fn()
      .mockResolvedValueOnce([[]])
      .mockResolvedValueOnce([[{ id: 40, workspace_id: 1, label: 'NoSlack', workspace_code: 'acme', agent_view_code: 'av40' }]])
      .mockResolvedValueOnce([[]])
      .mockResolvedValueOnce([[
        { path: 'tools/slack_notify/is_enabled', value: '0', encrypted: 0 },
      ]]);

    vi.doMock('../db.js', () => ({
      getCronPool: () => withConnection({ query: withoutModuleToolRows(queryMock) }),
    }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(), logToolboxRest: vi.fn(), logPublisher: vi.fn(), createScopedLogger: vi.fn(),
    }));
    vi.doMock('../adapters/index.js', () => ({
      registerAdapterTools: vi.fn(() => ({ names: [], healthchecks: [] })),
    }));

    vi.resetModules();
    const mod = await import('../config-loader.js');
    const toolNames = [];
    const mockServer = { tool: (...args) => { toolNames.push(args[0]); } };

    await mod.registerTools(mockServer, { log: vi.fn(), db: {}, playwright: {} }, 40);

    const captured = JSON.parse(fs.readFileSync(capturePath, 'utf-8'));
    expect(captured.enabled).toBe(false);
    expect(toolNames).not.toContain('slack_notify');
  });
});

describe('registerTools with dynamic tool rows', () => {
  let tmpDir;
  let nextId = 1;
  const row = (tool_name, requires = null, extra = {}) => ({
    module: 'gw', tool_name, toolset: 'gw', description: tool_name, requires, default_labels: [],
    contract_hash: 'a'.repeat(40), input_schema: { type: 'object' }, id: nextId++, reviewed: 1, ...extra,
  });
  const labelled = () => row('gw__one', 'gw', { default_labels: ['private-data'] });

  beforeEach(() => {
    tmpDir = tempModulesDir('dyn');
    process.env.CORE_MODULES_DIR = tmpDir;
    process.env.USER_MODULES_DIR = path.join(tmpDir, '_nonexistent_');
  });

  afterEach(() => {
    delete process.env.CORE_MODULES_DIR;
    delete process.env.USER_MODULES_DIR;
    fs.rmSync(tmpDir, { recursive: true, force: true });
    vi.resetModules();
  });

  // `nativeModule`: the module whose module.json declares the native master `gw` (null: none).
  // `configRows`: the core_config_data rows per scope, read for agent_view 7 (no preloaded overrides).
  // `register`: names the module's register() passes to server.tool without asking the gate.
  // `ask`: names the module's register() asks the gate about.
  async function run({
    rows, optIn = true, gwEnabled = '1', nativeModule = null, configRows = null, readError = null, register = [],
    ask = [], migrated = null, nativeName = 'gw',
  }) {
    const capturePath = path.join(tmpDir, '_capture.json');
    const master = { type: 'mcp', name: nativeName, description: 'Master', toolset: 'gw' };
    const modDir = path.join(tmpDir, 'gw');
    fs.mkdirSync(path.join(modDir, 'toolbox'), { recursive: true });
    fs.writeFileSync(path.join(modDir, 'module.json'), JSON.stringify({
      name: 'gw', ...(optIn && { dynamic_tools: true }), tools: nativeModule === 'gw' ? [master] : [],
    }));
    if (nativeModule && nativeModule !== 'gw') {
      fs.mkdirSync(path.join(tmpDir, nativeModule), { recursive: true });
      fs.writeFileSync(path.join(tmpDir, nativeModule, 'module.json'), JSON.stringify({ name: nativeModule, tools: [master] }));
    }
    fs.writeFileSync(path.join(modDir, 'toolbox', 'gw.js'),
      `import fs from 'fs';
       export function register(server, ctx) {
         for (const name of ${JSON.stringify(register)}) server.tool(name, 'd', {}, async () => ({}));
         for (const name of ${JSON.stringify(ask)}) ctx.isToolEnabled(name);
         fs.writeFileSync(${JSON.stringify(capturePath)}, JSON.stringify({
           names: (ctx.dynamicTools || []).map((t) => t.tool_name), enabled: ctx.isToolEnabled('gw__one'),
         }));
       }`);
    const query = vi.fn(async (sql, params) => {
      if (sql.includes('FROM module_tool')) {
        if (readError) throw readError;
        if (sql.includes('FROM module_tool mt')) return [rows];
        // The reservation read: the generated `tool_key` is the folded name, and the column pads (a
        // trailing space does not count). Every matching raw row comes back, as the real query does.
        expect(sql).toContain('tool_key IN');
        const key = (n) => n.toLowerCase().replace(/-/g, '_').replace(/\//g, '__').replace(/ +$/, '');
        return [rows.filter((r) => params[0].includes(key(r.tool_name))).slice(0, params[1]).map((r) => ({ tool_name: r.tool_name }))];
      }
      // `migrated`: the schema_migration rows for 062 (an Error: that read fails too).
      if (sql.includes('FROM schema_migration')) {
        if (migrated instanceof Error) throw migrated;
        return [migrated ? [{ version: '064_module_tool' }] : []];
      }
      if (!configRows) return [[]];
      if (sql.includes('FROM agent_view av')) {
        return [[{ id: 7, workspace_id: 2, label: 'v', agent_view_code: 'v', workspace_code: 'w' }]];
      }
      const scope = ['default', 'workspace', 'agent_view'].find((s) => sql.includes(`scope = '${s}'`));
      return [(configRows[scope] || []).map(([p, value]) => ({ path: `tools/${p}/is_enabled`, value, encrypted: 0 }))];
    });
    vi.doMock('../db.js', () => ({ getCronPool: () => withConnection({ query }) }));
    const logToolboxRest = vi.fn();
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(), logToolboxRest, logPublisher: vi.fn(), createScopedLogger: vi.fn(),
      errorCategory: (err) => err.name,
    }));
    vi.doMock('../adapters/index.js', () => ({ registerAdapterTools: vi.fn(() => ({ names: [], healthchecks: [] })) }));
    vi.resetModules();
    const mod = await import('../config-loader.js');
    const overrides = configRows ? (await mod.loadScopedDbOverridesStrict(7)).overrides : {
      'tools/gw/is_enabled': { value: gwEnabled, encrypted: false },
      'tools/gw__one/is_enabled': { value: '1', encrypted: false },
    };
    const registration = await mod.registerTools(
      { tool: vi.fn() }, { log: vi.fn(), db: {}, playwright: {} }, configRows ? 7 : null, configRows ? null : async () => ({ overrides, agentViewMeta: null }),
    );
    const captured = fs.existsSync(capturePath) ? JSON.parse(fs.readFileSync(capturePath, 'utf-8')) : null;
    return { query, logToolboxRest, registration, captured, overrides };
  }

  it('passes the present rows of an opted-in module to register()', async () => {
    const { query, captured } = await run({ rows: [row('gw'), labelled()] });
    expect(captured.names).toEqual(['gw', 'gw__one']);
    expect(query.mock.calls.some(([q]) => q.includes('FROM module_tool mt') && q.includes('present = 1'))).toBe(true);
  });

  it('gates a dynamic tool by its own key and its requires chain, and keeps its default labels', async () => {
    const on = await run({ rows: [row('gw'), labelled()] });
    expect(on.captured.enabled).toBe(true);
    expect([...on.registration.defaultLabels('gw__one')]).toEqual(['private-data']);
    expect(on.registration.isEnabled('gw__one', { 'tools/gw/is_enabled': { value: '1' }, 'tools/gw__one/is_enabled': { value: '1' } })).toBe(true);
    expect((await run({ rows: [row('gw'), labelled()], gwEnabled: '0' })).captured.enabled).toBe(false);
  });

  it('reads no rows for a module that did not opt in', async () => {
    const { query, captured } = await run({ rows: [row('gw'), labelled()], optIn: false });
    expect(captured.names).toEqual([]);
    expect(captured.enabled).toBe(false);
    expect(query.mock.calls.some(([q]) => q.includes('present = 1'))).toBe(false);
  });

  // TBX-2: the reservation reads rows of ANY module, so a connector whose module is disabled (its rows
  // are not read for registration) still owns its master name: the native tool never inherits its 1.
  it('keeps the master name reserved while the connector module is not read', async () => {
    const { registration, overrides, query } = await run({
      rows: [row('gw'), labelled()], optIn: false, nativeModule: 'core',
    });
    expect(registration.isEnabled('gw', overrides)).toBe(false);
    const [sql, params] = query.mock.calls.find(([q]) => q.includes('FROM module_tool WHERE'));
    expect(sql).not.toContain('present');
    expect(params).toEqual([['gw'], 1001]);
    const released = await run({ rows: [], optIn: false, nativeModule: 'core' });
    expect(released.registration.isEnabled('gw', released.overrides)).toBe(true);
  });

  // TBX-2: a connector master that a manifest tool shares a name with. The whole group is blocked,
  // and the native tool does not inherit the key the connector holds. SEC-9: also when the
  // colliding row itself is malformed, since its name is still the connector's.
  it.each([
    ['gw', 'the same module', {}],
    ['core', 'another module', {}],
    ['core', 'another module, the colliding row malformed', { default_labels: null }],
  ])(
    'blocks the whole connector group on a master-name collision with a native tool of %s (%s)',
    async (nativeModule, _label, masterExtra) => {
      const { captured, registration, overrides, logToolboxRest } = await run({
        nativeModule,
        rows: [row('gw', null, masterExtra), labelled(), row('gw__two'), row('zz'), row('zz__a', 'zz')],
      });
      expect(captured.names).toEqual(['zz', 'zz__a']);
      expect(captured.enabled).toBe(false);
      expect(registration.isEnabled('gw', overrides)).toBe(false);
      expect(registration.isEnabled('gw__one', overrides)).toBe(false);
      expect(logToolboxRest).toHaveBeenCalledWith('drift', 'WARN', expect.stringContaining("'gw'"));
    },
  );

  // TBX-2: names are compared by the key the config resolver reads (ENV folds case and `-`), never by
  // spelling, so a native tool with a connector's key is reserved and that connector is blocked.
  it.each([
    ['GW', [row('gw'), labelled()], 'gw__one', 'gw'],
    ['g-w', [row('g_w'), row('g_w__one', 'g_w')], 'g_w__one', 'g_w'],
    ['ab-_one', [row('ab'), row('ab__one', 'ab')], 'ab__one', 'ab__one'],
    // A stored alias: the column is `ascii_bin`, so the read folds the stored `GW` and `g-w`.
    ['gw', [row('GW', null), row('GW__one', 'GW')], 'GW__one', 'gw'],
    ['GW', [row('GW', null), row('GW__one', 'GW')], 'GW__one', 'gw'],
    ['g_w', [row('g-w', null)], 'g-w', 'g_w'],
    // The column pads: the read returns `GW ` and `gw` both, and the byte-exact compare finds `gw`.
    ['gw', [row('GW ', null), row('gw', null), row('gw__one', 'gw')], 'gw__one', 'gw'],
  ])('reserves the connector key of native %s', async (nativeName, rows, child, asked) => {
    const envKey = `CONFIG__TOOLS__${nativeName.toUpperCase().replace(/-/g, '_')}__IS_ENABLED`;
    process.env[envKey] = '1';
    try {
      const { captured, registration, query } = await run({ rows, nativeModule: 'core', nativeName });
      expect(captured.names).not.toContain(child);
      expect(registration.isEnabled(nativeName, {})).toBe(false);
      const [, params] = query.mock.calls.find(([q]) => q.includes('FROM module_tool WHERE'));
      expect(params).toEqual([[asked], 1001]);
    } finally {
      delete process.env[envKey];
    }
  });

  // PLN-3: a child of a master that fails its own row checks or waits for review is no declaration.
  it.each([
    ['malformed', { default_labels: null }],
    ['pending review', { reviewed: 0 }],
  ])('declares no child of a %s master', async (_label, masterExtra) => {
    const { captured, registration } = await run({ rows: [row('gw', null, masterExtra), labelled()] });
    expect(captured.names).toEqual([]);
    const on = { 'tools/gw/is_enabled': { value: '1' }, 'tools/gw__one/is_enabled': { value: '1' } };
    expect(registration.isEnabled('gw__one', on)).toBe(false);
  });

  // BUG: one stored row with a bad shape must not stop the registry for every module.
  // BUG (parity with JSON_TYPE in declared_tools.py): mysql2 decodes a JSON column, so a JSON string
  // value is a string here and is refused, never decoded a second time.
  it.each([
    ['default_labels', 'null', null], ['default_labels', 'object', { a: 1 }], ['default_labels', 'text', 'not json'],
    ['default_labels', 'a JSON string', '["private-data"]'], ['input_schema', 'a JSON string', '{"type":"object"}'],
    ['input_schema', 'an array', [1]],
  ])(
    'skips a row whose %s is %s and still registers the rest',
    async (column, _label, bad) => {
      const { captured, logToolboxRest } = await run({ rows: [row('gw'), row('gw__bad', 'gw', { [column]: bad }), labelled()] });
      expect(captured.names).toEqual(['gw', 'gw__one']);
      expect(logToolboxRest).toHaveBeenCalledWith('drift', 'WARN', expect.stringContaining("'gw__bad'"));
    },
  );

  // SEC-9: when the rows cannot be read in full, nobody knows which native names a connector
  // holds, so no registry is built (the session is refused) instead of one without them.
  // SCL-1: the budget counts the native tools too (none here), so it stays the test policy's
  // MAX_STUBBED: at the budget the registry builds, one row past it no registry is built.
  const MAX_DECLARED_TOOLS = 1000;
  const rowsPast = (extra) => [
    row('gw'), ...Array.from({ length: MAX_DECLARED_TOOLS - 1 + extra }, (_, i) => row(`gw__t${i}`, 'gw')),
  ];
  it.each([
    ['the read fails', { readError: new Error('server has gone away') }],
    ['the read passes the budget', { rows: rowsPast(1) }],
  ])('builds no registry when %s', async (_label, opts) => {
    await expect(run({ rows: [row('gw'), labelled()], ...opts })).rejects.toThrow();
  });

  it('builds no registry when the stored spellings of a wanted key pass the reservation bound', async () => {
    // 1024 case variants of one 10-letter name share one `tool_key`: a cut read could omit a reservation.
    const spell = (i) => [...'abcdefghij'].map((c, k) => ((i >> k) & 1 ? c.toUpperCase() : c)).join('');
    const rows = Array.from({ length: 1024 }, (_, i) => row(spell(i)));
    await expect(run({ rows, nativeModule: 'gw', nativeName: 'abcdefghij' })).rejects.toThrow(/share a wanted key/);
  });

  it('builds the registry at the budget, which equals the exported constant', async () => {
    const { registration } = await run({ rows: rowsPast(0) });
    expect([...registration.defaultLabels('gw__t0')]).toEqual([]);
    expect((await import('../config-loader.js')).MAX_DECLARED_TOOLS).toBe(MAX_DECLARED_TOOLS);
    expect((await import('../capability.js')).MAX_STUBBED).toBe(MAX_DECLARED_TOOLS);
  });

  // BUG: on an upgrade the toolbox starts before cron runs migration 062. A verified pre-migration
  // database (no 062 row in schema_migration) holds no row and no reservation, so the registry builds.
  // SEC-9: a missing table after 062 ran is schema loss: a native tool could inherit a connector's
  // key, so no registry is built. So is a missing table whose migration state cannot be read.
  const missing = () => Object.assign(new Error("Table 'module_tool' doesn't exist"), { code: 'ER_NO_SUCH_TABLE' });
  it('builds the registry while migration 062 has not run yet', async () => {
    const { registration, captured } = await run({ rows: [], readError: missing(), nativeModule: 'gw', migrated: false });
    expect(captured.names).toEqual([]);
    expect(registration.isEnabled('gw', { 'tools/gw/is_enabled': { value: '1' } })).toBe(true);
  });

  it.each([
    ['migration 062 ran', true],
    ['the migration state cannot be read', Object.assign(new Error('no schema_migration'), { code: 'ER_NO_SUCH_TABLE' })],
  ])('builds no registry when the module_tool table is missing and %s', async (_label, migrated) => {
    await expect(run({ rows: [], readError: missing(), nativeModule: 'gw', migrated })).rejects.toThrow();
  });

  // BUG (1.8.0 e2e): the installed toolbox user has table grants only, so before setup:upgrade MySQL
  // answers "denied" for module_tool AND schema_migration. The old grants prove no migration: no rows.
  const denied = (t) => Object.assign(new Error(`SELECT command denied for table '${t}'`), { code: 'ER_TABLEACCESS_DENIED_ERROR' });
  it('builds the registry while the grants predate migration 064', async () => {
    const { registration, captured } = await run({ rows: [], readError: denied('module_tool'), nativeModule: 'gw', migrated: denied('schema_migration') });
    expect(captured.names).toEqual([]);
    expect(registration.isEnabled('gw', { 'tools/gw/is_enabled': { value: '1' } })).toBe(true);
  });

  it.each([
    ['migration 064 ran', true],
    ['schema_migration fails otherwise', new Error('server has gone away')],
  ])('builds no registry when module_tool is denied and %s', async (_label, migrated) => {
    await expect(run({ rows: [], readError: denied('module_tool'), nativeModule: 'gw', migrated })).rejects.toThrow();
  });

  it('reads the rows with a bound and their catalog review state in the same statement', async () => {
    const { query } = await run({ rows: [row('gw'), labelled()] });
    const [sql, params] = query.mock.calls.find(([q]) => q.includes('present = 1'));
    expect(sql).toContain('LIMIT ?');
    expect(params).toEqual([['gw'], MAX_DECLARED_TOOLS + 1]);  // no native tool here: the budget, + 1
    // SEC-9: byte for byte, never by the column collation (the real-DB case is
    // test_only_a_byte_equal_catalog_hash_approves_a_row, for the same statement in declared_tools.py).
    expect(sql).toContain('CAST(c.reviewed_hash AS BINARY) = CAST(mt.contract_hash AS BINARY)');
    expect(sql).toContain('CAST(c.contract_hash AS BINARY) = CAST(mt.contract_hash AS BINARY)');
    expect(sql).not.toMatch(/c\.(contract|reviewed)_hash = mt\./);
  });

  // TBX-2, S23: a row with no catalog approval of its live hash is not declared at all: it is not
  // handed to register(), the gate denies it with both keys on, and server.tool refuses it.
  it.each([['no catalog row', null], ['a stale or missing review', 0]])(
    'makes a row with %s unregistrable', async (_label, reviewed) => {
      const { captured, registration, logToolboxRest } = await run({
        rows: [row('gw'), labelled(), row('gw__two', 'gw', { reviewed })], register: ['gw__one', 'gw__two', 'y__nobody'],
      });
      expect(captured.names).toEqual(['gw', 'gw__one']);
      const on = { 'tools/gw/is_enabled': { value: '1' }, 'tools/gw__two/is_enabled': { value: '1' } };
      expect(registration.isEnabled('gw__two', on)).toBe(false);
      expect([...registration.tools.keys()]).toEqual(['gw__one']);
      expect(registration.toolNames).toEqual(['gw__one']);
      expect(logToolboxRest).toHaveBeenCalledWith('drift', 'WARN', expect.stringContaining("'gw__two'"));
    },
  );

  // DOC-1: the drift advice names the source that can declare the name. module:validate refuses a
  // `__` name in module.json tools[], so for it the advice is a module_tool row.
  it.each([['y__nobody', 'module_tool row'], ['nobody', "module.json tools[]"]])(
    'gives drift advice for %s that names its declaration source', async (name, source) => {
      const { logToolboxRest } = await run({ rows: [row('gw'), labelled()], ask: [name] });
      const [advice] = logToolboxRest.mock.calls.map(([, , m]) => m).filter((m) => m.includes(`tool '${name}'`));
      expect(advice).toContain(source);
    },
  );

  // TBX-2: server.tool applies the gate to a dynamic name, so a module that registers without asking
  // the gate cannot put a switched-off tool in tools/list (the child or the master off).
  it.each([
    ['the child off', [['gw', '1'], ['gw__one', '0']], []],
    ['the master off', [['gw', '0'], ['gw__one', '1']], []],
    ['both on', [['gw', '1'], ['gw__one', '1']], ['gw__one']],
  ])('registers a dynamic tool directly only when the gate allows it (%s)', async (_label, defaults, expected) => {
    const { registration } = await run({ rows: [row('gw'), labelled()], configRows: { default: defaults }, register: ['gw__one'] });
    expect([...registration.tools.keys()]).toEqual(expected);
    expect(registration.toolNames).toEqual(expected);
  });

  // SEC-9: a callable row with no master does not end the chain at itself, a master that nobody
  // declares fails closed, and an empty or malformed hash is no approval.
  it.each([
    ['a null requires', { requires: null }],
    ['an empty requires', { requires: '' }],
    ['an undeclared master', { requires: 'nope' }],
    ['empty hashes', { contract_hash: '' }],
    ['a hash that is not 40 hex chars', { contract_hash: 'z'.repeat(40) }],
  ])('never makes a callable row with %s available', async (_label, extra) => {
    const { registration } = await run({ rows: [row('gw'), row('gw__one', 'gw', extra)], register: ['gw__one'] });
    const on = { 'tools/gw/is_enabled': { value: '1' }, 'tools/gw__one/is_enabled': { value: '1' } };
    expect(registration.isEnabled('gw__one', on)).toBe(false);
    expect([...registration.tools.keys()]).toEqual([]);
  });

  // TBX-2 (S24): a connector master switch is global only, at registration and at dispatch,
  // also when the scoped value is already in the database.
  it.each([
    ['global 0, view 1', { default: [['gw', '0'], ['gw__one', '1']], agent_view: [['gw', '1']] }, false],
    ['no global row, view 1', { default: [['gw__one', '1']], agent_view: [['gw', '1']] }, false],
    ['no global row, workspace 1', { default: [['gw__one', '1']], workspace: [['gw', '1']] }, false],
    ['global 1, view 1', { default: [['gw', '1'], ['gw__one', '1']], agent_view: [['gw', '1']] }, true],
  ])('a dynamic master switch reads the default scope only (%s)', async (_label, configRows, expected) => {
    const { captured, registration, overrides } = await run({ rows: [row('gw'), labelled()], configRows });
    expect(captured.enabled).toBe(expected);
    expect(registration.isEnabled('gw__one', overrides)).toBe(expected);
  });

  // TBX-2: the only master of `<c>__<t>` is the dynamic row `<c>` of the same module, as declared_tools.py
  // decides it. A native master (a scoped 1 opens it), another connector's master, or a master of another
  // module would open the row by a key that is not its connector's switch, so such a row is no declaration.
  it.each([
    ['a native master of the same module', { nativeModule: 'gw', rows: [labelled()] }, 'gw__one'],
    ['the master of another connector', { rows: [row('gw'), row('zz'), row('zz__one', 'gw')] }, 'zz__one'],
    ['the master of another module', { otherModule: true, rows: [row('gw', null, { module: 'other' }), labelled()] }, 'gw__one'],
  ])('never declares a callable row whose master is %s', async (_label, opts, name) => {
    if (opts.otherModule) {
      fs.mkdirSync(path.join(tmpDir, 'other'), { recursive: true });
      fs.writeFileSync(path.join(tmpDir, 'other', 'module.json'), JSON.stringify({ name: 'other', dynamic_tools: true, tools: [] }));
    }
    const { registration } = await run({ ...opts, register: [name] });
    const on = Object.fromEntries(['gw', 'zz', name].map((n) => [`tools/${n}/is_enabled`, { value: '1' }]));
    expect(registration.isEnabled(name, on)).toBe(false);
    expect([...registration.tools.keys()]).toEqual([]);
  });

  // TBX-2, SEC-9: both parts of `<c>__<t>` are checked before a gate is built, as in declared_tools.py.
  // An empty or malformed master is no declaration, so it never ends the chain of a callable row.
  it.each([
    ['empty', '', '__one', ''], ['empty, a null requires', '', '__one', null],
    ['short', 'g', 'g__one', 'g'], ['long', 'a'.repeat(17), `${'a'.repeat(17)}__one`, 'a'.repeat(17)],
    ['upper', 'Gw', 'Gw__one', 'Gw'], ['digit', '1gw', '1gw__one', '1gw'], ['no tool', 'gw', 'gw__', 'gw'],
    ['tool upper', 'gw', 'gw__One', 'gw'], ['tool underscore', 'gw', 'gw____one', 'gw_'],
    ['too long', 'gw', `gw__${'o'.repeat(47)}`, 'gw'],
  ])('never declares a callable row with a malformed name (%s)', async (_label, master, name, requires) => {
    const { registration, captured } = await run({ rows: [row(master), row(`${master}_`), row(name, requires)], register: [name] });
    expect(captured.names).not.toContain(name);
    if (master.length < 2 || master.length > 16 || master !== master.toLowerCase() || /^\d/.test(master)) {
      expect(captured.names).not.toContain(master);
    }
    const on = Object.fromEntries([master, `${master}_`, name].map((n) => [`tools/${n}/is_enabled`, { value: '1' }]));
    expect(registration.isEnabled(name, on)).toBe(false);
    expect([...registration.tools.keys()]).toEqual([]);
  });

  // PLN-3: `gw_` is a valid identifier (plan §2), so `gw___search` is its tool (§3), not one of `gw`.
  // One connector identity serves the master lookup and the native-collision filter.
  it.each([[null], ['gw'], ['gw_']])('keeps connectors gw and gw_ apart (native %s)', async (native) => {
    if (native) {
      fs.mkdirSync(path.join(tmpDir, 'core'), { recursive: true });
      fs.writeFileSync(path.join(tmpDir, 'core', 'module.json'), JSON.stringify({ name: 'core', tools: [{ name: native }] }));
    }
    const rows = [row('gw'), row('gw__search', 'gw'), row('gw_'), row('gw___search', 'gw_')];
    const { registration } = await run({ rows });
    const on = Object.fromEntries(['gw', 'gw_', 'gw__search', 'gw___search'].map((n) => [`tools/${n}/is_enabled`, { value: '1' }]));
    const available = ['gw__search', 'gw___search'].filter((n) => registration.isEnabled(n, on));
    expect(available).toEqual(['gw__search', 'gw___search'].filter((n) => n !== `${native}__search`));
  });

  // TBX-2: server.tool refuses a reserved name and a connector master switch (it has no handler), also
  // when the module registers it without asking the gate and its connector row is not read.
  it.each([
    ['a connector master switch', { rows: [row('gw'), labelled()] }],
    ['a reserved native name, the connector module not read', { rows: [row('gw')], optIn: false, nativeModule: 'core' }],
  ])('refuses a direct registration of %s', async (_label, opts) => {
    const { registration, logToolboxRest } = await run({ ...opts, register: ['gw'] });
    expect([...registration.tools.keys()]).toEqual([]);
    expect(registration.toolNames).toEqual([]);
    expect(logToolboxRest).toHaveBeenCalledWith('drift', 'WARN', expect.stringMatching(/register 'gw'.*refused/));
  });
});

describe('loadStrictScopedOverrides', () => {
  // The lenient loaders keep an MCP session alive on a degraded DB. A config
  // test must not inherit that: "tested the global credential and called it ok"
  // is the same misdiagnosis class the feature exists to end.
  const mockPool = async (queryMock) => {
    vi.doMock('../db.js', () => ({ getCronPool: () => withConnection({ query: queryMock }) }));
    vi.doMock('../log.js', () => ({
      logToolboxMcp: vi.fn(), logToolboxRest: vi.fn(),
      logPublisher: vi.fn(), createScopedLogger: vi.fn(),
    }));
    vi.resetModules();
    return import('../config-loader.js');
  };

  it('layers global, workspace and agent_view like the lenient loader', async () => {
    const queryMock = vi.fn()
      .mockResolvedValueOnce([[{ path: 'core/timeout', value: '30', encrypted: 0 }]])
      .mockResolvedValueOnce([[{ id: 5, workspace_id: 2 }]])
      .mockResolvedValueOnce([[{ path: 'jira/jira_host', value: 'ws', encrypted: 0 }]])
      .mockResolvedValueOnce([[{ path: 'jira/jira_host', value: 'av', encrypted: 0 }]]);
    const mod = await mockPool(queryMock);
    const overrides = await mod.loadStrictScopedOverrides(5);
    expect(overrides['jira/jira_host'].value).toBe('av');
    expect(overrides['core/timeout'].value).toBe('30');
  });

  it('throws on an agent_view that does not exist instead of using global config', async () => {
    const queryMock = vi.fn()
      .mockResolvedValueOnce([[{ path: 'core/timeout', value: '30', encrypted: 0 }]])
      .mockResolvedValueOnce([[]]);
    const mod = await mockPool(queryMock);
    await expect(mod.loadStrictScopedOverrides(5)).rejects.toThrow(/does not exist/);
  });

  it('throws when a scoped query fails instead of returning a partial read', async () => {
    const queryMock = vi.fn()
      .mockResolvedValueOnce([[{ path: 'core/timeout', value: '30', encrypted: 0 }]])
      .mockResolvedValueOnce([[{ id: 5, workspace_id: 2 }]])
      .mockRejectedValueOnce(new Error('server has gone away'));
    const mod = await mockPool(queryMock);
    await expect(mod.loadStrictScopedOverrides(5)).rejects.toThrow(/gone away/);
  });

  it('throws when the default-scope query itself fails', async () => {
    const mod = await mockPool(vi.fn().mockRejectedValue(new Error('connect ECONNREFUSED')));
    await expect(mod.loadStrictScopedOverrides(null)).rejects.toThrow(/ECONNREFUSED/);
  });
});

// A secret in the process environment is readable by every child process and lands in crash
// dumps and `ps` output. A field may refuse that source with `allowEnv: false`; the DB is then
// the only way to supply it.
describe('allowEnv:false skips the ENV source', () => {
  const KEY = 'CONFIG__OUTLOOK__OUTLOOK_CLIENT_SECRET';
  let resolveModuleField;

  beforeEach(async () => {
    vi.doMock('../db.js', () => ({ getCronPool: () => withConnection({ query: vi.fn().mockResolvedValue([[]]) }) }));
    vi.doMock('../log.js', () => ({ logToolboxMcp: vi.fn(), logToolboxRest: vi.fn(), logPublisher: vi.fn() }));
    vi.resetModules();
    resolveModuleField = (await import('../config-loader.js')).resolveModuleField;
  });

  function withEnv(value, fn) {
    const saved = process.env[KEY];
    process.env[KEY] = value;
    try {
      return fn();
    } finally {
      // Restore, or this leaks into every later test in the file (vitest shares the env).
      if (saved === undefined) delete process.env[KEY];
      else process.env[KEY] = saved;
    }
  }

  it('ignores a CONFIG__ override for a field declaring allowEnv:false', () => {
    const v = withEnv('from-env', () => resolveModuleField(
      'outlook', 'outlook_client_secret', {},
      { 'outlook/outlook_client_secret': { value: 'from-db', encrypted: false } },
      { allowEnv: false },
    ));
    expect(v).toBe('from-db');
  });

  it('falls through to the config.json default rather than the env', () => {
    const v = withEnv('from-env', () => resolveModuleField(
      'outlook', 'outlook_client_secret', { outlook_client_secret: 'from-json' }, {},
      { allowEnv: false },
    ));
    expect(v).toBe('from-json');
  });

  it('still reads the env for a field that did not refuse it', () => {
    const v = withEnv('from-env', () => resolveModuleField(
      'outlook', 'outlook_client_secret', {},
      { 'outlook/outlook_client_secret': { value: 'from-db', encrypted: false } },
      {},
    ));
    expect(v).toBe('from-env');
  });

  it('the toolbox still resolves a toolbox_only field — it is the intended owner', () => {
    const v = resolveModuleField(
      'outlook', 'outlook_client_secret', {},
      { 'outlook/outlook_client_secret': { value: 'from-db', encrypted: false } },
      { access: 'toolbox_only', allowEnv: false },
    );
    expect(v).toBe('from-db');
  });
});
