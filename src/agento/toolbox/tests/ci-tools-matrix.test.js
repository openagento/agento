// The CI tools of both modules answer one contract (plan "ci-pipeline-tools", D-CI-1). Each case runs
// against both implementations, so the per-module copies cannot drift apart.
import { describe, it, expect, vi, afterEach } from 'vitest';
import { z } from 'zod';

import { register as bbRegister, readTail as bbReadTail } from '../../modules/bitbucket/toolbox/bitbucket.js';
import { register as ghRegister, readTail as ghReadTail } from '../../modules/github/toolbox/github.js';
import { createBitbucketAuth } from '../../modules/bitbucket/toolbox/bitbucket-auth.js';
import { createGitHubAuth } from '../../modules/github/toolbox/github-auth.js';

const P = '{11111111-2222-3333-4444-555555555555}';
const AGENT = '{aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee}';
// V8 quotes at most ~10 characters of the input, so the marker is the whole short body.
const SECRET = 'xK9q';

function res(body, status = 200, headers = {}) {
  const empty = body === null || status === 204 || status === 416 || (status >= 300 && status < 400);
  return new Response(empty ? null : (typeof body === 'string' ? body : JSON.stringify(body)), { status, headers });
}

// A body that never ends: it proves the tool cancels the stream instead of waiting for it.
function stalledBody() {
  const cancel = vi.fn();
  const body = new ReadableStream({ pull: () => new Promise(() => {}), cancel });
  return { body, cancel };
}

const MODULES = [
  {
    name: 'bitbucket',
    register: bbRegister,
    readTail: bbReadTail,
    createAuth: createBitbucketAuth,
    fetchName: 'bbFetch',
    configure: (cfg, auth) => ({ moduleConfigs: { bitbucket: cfg }, bitbucketAuthFactory: auth }),
    cfg: {
      bitbucket_workspace: 'acme', bitbucket_email: 'e@example.com', bitbucket_api_token: 'tok-12345678',
      repo_allowlist: 'api', pipeline_allowlist: 'deploy-staging', bitbucket_account_uuid: AGENT,
    },
    allowlistKey: 'pipeline_allowlist',
    tools: {
      list: 'bitbucket_list_pipelines', get: 'bitbucket_get_pipeline', log: 'bitbucket_get_pipeline_log',
      run: 'bitbucket_run_pipeline', stop: 'bitbucket_stop_pipeline',
    },
    prTool: ['bitbucket_get_pr', { repo: 'api', pr_id: 1 }],
    args: {
      list: { repo: 'api' },
      get: { repo: 'api', pipeline_uuid: P },
      log: { repo: 'api', pipeline_uuid: P, step_uuid: P, tail_bytes: 4 },
      run: { repo: 'api', branch: 'feature/x', pipeline: 'deploy-staging' },
      stop: { repo: 'api', pipeline_uuid: P },
    },
    paramsKey: 'variables',
    activeStatuses: ['PENDING', 'IN_PROGRESS'],
    run: ({ branch = 'feature/x', target = 'deploy-staging', status = 'COMPLETED' } = {}) => ({
      uuid: P, build_number: 5, state: { name: status }, creator: { uuid: AGENT },
      target: { ref_name: branch, selector: { type: 'custom', pattern: target } },
    }),
    unidentified: (status) => [
      { uuid: P, build_number: 6, state: { name: status }, target: { ref_name: 'feature/x' } },
      { uuid: P, build_number: 6, state: { name: status }, target: { ref_name: 'feature/x', selector: {} } },
      { uuid: P, build_number: 6, state: { name: status }, target: { ref_name: 'feature/x', selector: { pattern: 'deploy-staging' } } },
      { uuid: P, build_number: 6, state: { name: status }, target: { ref_name: 'feature/x', selector: { type: null, pattern: 'deploy-staging' } } },
      { uuid: P, build_number: 6, state: { name: status }, target: { ref_name: 'feature/x', selector: { type: 'new-kind', pattern: 'deploy-staging' } } },
      { uuid: P, build_number: 6, state: { name: status }, target: { selector: { type: 'custom', pattern: 'deploy-staging' } } },
      { uuid: P, build_number: 6, state: { name: status }, target: { ref_name: null, selector: { type: 'custom', pattern: 'deploy-staging' } } },
      { uuid: P, build_number: 6, target: { ref_name: 'feature/x', selector: { type: 'custom', pattern: 'deploy-staging' } } },
      { uuid: P, build_number: 6, state: { name: null }, target: { ref_name: 'feature/x', selector: { type: 'custom', pattern: 'deploy-staging' } } },
      { uuid: P, build_number: 6, state: { name: 'NEW_STATE' }, target: { ref_name: 'feature/x', selector: { type: 'custom', pattern: 'deploy-staging' } } },
      { uuid: P, build_number: 6, state: { name: status }, target: { ref_name: '', selector: { type: 'custom', pattern: 'deploy-staging' } } },
    ],
    otherTarget: 'other-pipeline',
    otherKind: [{ uuid: P, build_number: 4, state: { name: 'IN_PROGRESS' },
      target: { ref_name: 'feature/x', selector: { type: 'branches', pattern: 'deploy-staging' } } }],
    runsAnswer: (runs) => ({ values: runs }),
    pageAnswer: (key, next) => ({ values: [{ uuid: P, name: 's' }], ...(next ? { next: 'https://x/2' } : {}) }),
    truncatedKey: 'steps_truncated',
    isBranchLookup: (seg) => seg.includes('refs'),
    isSubList: (seg) => seg.at(-1) === 'steps',
    badIds: [['pipeline_uuid', '1111-2222'], ['pipeline_uuid', '{11111111-2222-3333-4444-555555555555'],
      ['pipeline_uuid', '11111111-2222-3333-4444-55555555555g']],
    badTargets: ['../x', 'a/b', '-x', 'a b', '.x'],
    targetKey: 'pipeline',
    readScope: /read:pipeline:bitbucket/,
    writeScope: /write:pipeline:bitbucket/,
    contentsScope: /read:repository:bitbucket/,
  },
  {
    name: 'github',
    register: ghRegister,
    readTail: ghReadTail,
    createAuth: createGitHubAuth,
    fetchName: 'ghFetch',
    configure: (cfg, auth) => ({ moduleConfigs: { github: cfg }, githubAuthFactory: auth }),
    cfg: {
      github_owner: 'acme', github_login: 'agent-bot', github_token: 'ghp_12345678secret',
      repo_allowlist: 'api', workflow_allowlist: 'deploy.yml',
    },
    allowlistKey: 'workflow_allowlist',
    tools: {
      list: 'github_list_workflow_runs', get: 'github_get_workflow_run', log: 'github_get_job_log',
      run: 'github_run_workflow', stop: 'github_cancel_workflow_run',
    },
    prTool: ['github_get_pr', { repo: 'api', pr_number: 1 }],
    args: {
      list: { repo: 'api' },
      get: { repo: 'api', run_id: 42 },
      log: { repo: 'api', job_id: 7, tail_bytes: 4 },
      run: { repo: 'api', branch: 'feature/x', workflow: 'deploy.yml' },
      stop: { repo: 'api', run_id: 42 },
    },
    paramsKey: 'inputs',
    activeStatuses: ['queued', 'in_progress', 'waiting', 'pending', 'requested'],
    run: ({ branch = 'feature/x', target = 'deploy.yml', status = 'completed' } = {}) => ({
      id: 5, status, head_branch: branch, path: `.github/workflows/${target}`,
      triggering_actor: { login: 'agent-bot' },
    }),
    unidentified: (status) => [
      { id: 6, status, head_branch: 'feature/x' },
      { id: 6, status, head_branch: 'feature/x', path: 'dynamic/pages/build' },
      { id: 6, status, head_branch: 'feature/x', path: null },
      { id: 6, status, path: '.github/workflows/deploy.yml' },
      { id: 6, status, head_branch: null, path: '.github/workflows/deploy.yml' },
      { id: 6, head_branch: 'feature/x', path: '.github/workflows/deploy.yml' },
      { id: 6, status: null, head_branch: 'feature/x', path: '.github/workflows/deploy.yml' },
      { id: 6, status: 'new_status', head_branch: 'feature/x', path: '.github/workflows/deploy.yml' },
      { id: 6, status, head_branch: '', path: '.github/workflows/deploy.yml' },
    ],
    otherTarget: 'other.yml',
    runsAnswer: (runs) => ({ workflow_runs: runs }),
    pageAnswer: () => ({ jobs: [{ id: 1, name: 'j' }] }),
    pageHeaders: (next) => (next ? { Link: '<https://api.github.com/x?page=2>; rel="next"' } : {}),
    truncatedKey: 'jobs_truncated',
    isBranchLookup: (seg) => seg[3] === 'branches',
    isSubList: (seg) => seg.at(-1) === 'jobs',
    badIds: [['run_id', 0], ['run_id', -1], ['run_id', 1.5], ['run_id', '42']],
    badTargets: ['../x.yml', 'ci', 'a b.yml', 'dir/ci.yml'],
    targetKey: 'workflow',
    readScope: /Actions: Read/,
    writeScope: /Actions: Read and write/,
    contentsScope: /Contents: Read/,
  },
];

function setup(m, handler, { cfg = {}, enabled = () => true, extra = {} } = {}) {
  const tools = {};
  const log = vi.fn();
  const auth = {
    isConfigured: () => true,
    [m.fetchName]: vi.fn(async (seg, opts = {}) => handler(seg.map(String), opts)),
    describeError: async (r) => {
      await r.body?.cancel();
      return new Error(`HTTP ${r.status}`);
    },
    isRateLimited: () => false,
    fetchLogRedirect: vi.fn(),
    ...extra,
  };
  const server = { tool(name, desc, schema, h) { tools[name] = { schema, handler: h }; } };
  m.register(server, { log, isToolEnabled: enabled, ...m.configure({ ...m.cfg, ...cfg }, () => auth) });
  const fetchMock = auth[m.fetchName];
  return { tools, log, auth, fetchMock, posts: () => fetchMock.mock.calls.filter(([, o]) => o?.method === 'POST') };
}

const text = (r) => r.content[0].text;
const call = (s, tool, args) => s.tools[tool].handler(args);

// Happy run path: branch exists, no active run, start succeeds. `override` changes one answer.
function runHandler(m, override = () => null) {
  return (seg, opts) => override(seg, opts)
    ?? (m.isBranchLookup(seg) ? res({ name: 'feature/x' })
      : opts.method === 'POST' ? res({ uuid: P, build_number: 9, workflow_run_id: 99 })
        : res(m.runsAnswer([])));
}

afterEach(() => vi.useRealTimers());

describe.each(MODULES)('$name CI tools', (m) => {
  const toolNames = Object.values(m.tools);

  describe('gates', () => {
    it.each(toolNames)('%s is not registered when its own is_enabled is off', (tool) => {
      const s = setup(m, () => res({}), { enabled: (name) => name !== tool });
      expect(s.tools[tool]).toBeUndefined();
      expect(Object.keys(s.tools)).toHaveLength(12);
    });

    it.each(Object.keys(m.tools))('%s refuses a repo outside repo_allowlist with no HTTP call', async (key) => {
      const s = setup(m, () => res({}));
      const r = await call(s, m.tools[key], { ...m.args[key], repo: 'secret-repo' });
      expect(r.isError).toBe(true);
      expect(s.fetchMock).not.toHaveBeenCalled();
    });
  });

  describe('registered schemas refuse bad arguments', () => {
    const parse = (s, tool, args) => z.object(s.tools[tool].schema).safeParse(args);

    it.each(m.badIds)('get refuses %s=%j', (key, value) => {
      const s = setup(m, () => res({}));
      expect(parse(s, m.tools.get, { ...m.args.get, [key]: value }).success).toBe(false);
      expect(parse(s, m.tools.stop, { ...m.args.stop, [key]: value }).success).toBe(false);
    });

    it.each([0, 262145, 1.5])('log refuses tail_bytes=%j', (tail) => {
      const s = setup(m, () => res({}));
      expect(parse(s, m.tools.log, { ...m.args.log, tail_bytes: tail }).success).toBe(false);
    });

    it.each(m.badTargets)('run refuses the target name %j', (name) => {
      const s = setup(m, () => res({}));
      expect(parse(s, m.tools.run, { ...m.args.run, [m.targetKey]: name }).success).toBe(false);
    });

    it('the valid arguments pass', () => {
      const s = setup(m, () => res({}));
      for (const key of Object.keys(m.tools)) expect(parse(s, m.tools[key], m.args[key]).success).toBe(true);
    });
  });

  describe('run refusals before any HTTP call', () => {
    it.each(['..', ' ', '\x01', '-x', 'a//b', 'x.lock', 'a@{1}', '/x', 'x/', 'a/./b', '.x'])(
      'unsafe branch %j', async (branch) => {
        const s = setup(m, runHandler(m));
        expect(text(await call(s, m.tools.run, { ...m.args.run, branch }))).toMatch(/not a safe branch name/);
        expect(s.fetchMock).not.toHaveBeenCalled();
      },
    );

    it.each([
      ['21 keys', Object.fromEntries(Array.from({ length: 21 }, (_, i) => [`k${i}`, 'v'])), /at most 20 keys/],
      ['a bad key', { '1x': 'v' }, /must match/],
      ['a 1025-byte value', { k: 'é'.repeat(512) + 'x' }, /over 1024 bytes/],
    ])('%s', async (_, params, want) => {
      const s = setup(m, runHandler(m));
      expect(text(await call(s, m.tools.run, { ...m.args.run, [m.paramsKey]: params }))).toMatch(want);
      expect(s.fetchMock).not.toHaveBeenCalled();
    });

    it.each([
      ['a name not listed', 'x', /is not in/],
      ['a list with no names', ' , , ', /malformed/],
      ['a missing value', undefined, /not configured/],
      ['a non-string value', 1, /not configured/],
    ])('allow-list: %s', async (_, raw, want) => {
      const s = setup(m, runHandler(m), { cfg: { [m.allowlistKey]: raw } });
      expect(text(await call(s, m.tools.run, m.args.run))).toMatch(want);
      expect(s.fetchMock).not.toHaveBeenCalled();
    });

    it('an empty allow-list starts the run (accepted exception, D-CI-1)', async () => {
      const s = setup(m, runHandler(m), { cfg: { [m.allowlistKey]: '' } });
      expect((await call(s, m.tools.run, m.args.run)).isError).toBeFalsy();
      expect(s.posts()).toHaveLength(1);
    });
  });

  describe('run refusals before the start request', () => {
    it.each([
      ['branch lookup 404', (seg) => (m.isBranchLookup(seg) ? res('', 404) : null), /not found/],
      ['branch lookup 500', (seg) => (m.isBranchLookup(seg) ? res('', 500) : null), /could not check the branch/],
      ['branch lookup 403', (seg) => (m.isBranchLookup(seg) ? res('', 403) : null), m.contentsScope],
      ['preflight 500', (seg, o) => (!m.isBranchLookup(seg) && !o.method ? res('', 500) : null), /could not check/],
      ['preflight non-JSON', (seg, o) => (!m.isBranchLookup(seg) && !o.method ? res('<html>') : null), /could not check/],
      ['preflight with no array', (seg, o) => (!m.isBranchLookup(seg) && !o.method ? res({}) : null), /could not check/],
    ])('%s', async (_, override, want) => {
      const s = setup(m, runHandler(m, override));
      expect(text(await call(s, m.tools.run, m.args.run))).toMatch(want);
      expect(s.posts()).toHaveLength(0);
    });

    it.each(m.activeStatuses)('an active run (%s) of the same target on the same branch', async (status) => {
      const active = m.runsAnswer([m.run({ status })]);
      const s = setup(m, runHandler(m, (seg, o) => (!m.isBranchLookup(seg) && !o.method ? res(active) : null)));
      expect(text(await call(s, m.tools.run, m.args.run))).toMatch(/already runs/);
      expect(s.posts()).toHaveLength(0);
    });

    it.each(m.unidentified(m.activeStatuses[0]))('a run whose branch, target or state is not proven different blocks (fail closed, %#)', async (record) => {
      const answer = m.runsAnswer([record]);
      const s = setup(m, runHandler(m, (seg, o) => (!m.isBranchLookup(seg) && !o.method ? res(answer) : null)));
      expect(text(await call(s, m.tools.run, m.args.run))).toMatch(/already runs/);
      expect(s.posts()).toHaveLength(0);
    });

    it.each([false, 0, '', null, 'x', []])('a runs list with a malformed record (%j) refuses, even before a real duplicate', async (bad) => {
      const answer = m.runsAnswer([bad, m.run({ status: m.activeStatuses[0] })]);
      const s = setup(m, runHandler(m, (seg, o) => (!m.isBranchLookup(seg) && !o.method ? res(answer) : null)));
      const r = await call(s, m.tools.run, m.args.run);
      expect(r.isError).toBe(true);
      expect(text(r)).toMatch(/could not check for a running/);
      expect(s.posts()).toHaveLength(0);
    });

    it('runs of another branch, another target, or finished do not block', async () => {
      const status = m.activeStatuses[0];
      const others = m.runsAnswer([m.run({ status, branch: 'main' }), m.run({ status, target: m.otherTarget }), m.run(),
        ...(m.otherKind ?? [])]);
      const s = setup(m, runHandler(m, (seg, o) => (!m.isBranchLookup(seg) && !o.method ? res(others) : null)));
      expect((await call(s, m.tools.run, m.args.run)).isError).toBeFalsy();
      expect(s.posts()).toHaveLength(1);
    });
  });

  describe('permission errors', () => {
    it.each([
      ['run', (seg, o) => (o.method === 'POST' ? res('', 403) : null)],
      ['stop', (seg, o) => (o.method === 'POST' ? res('', 403) : null)],
    ])('%s: a 403 on the write names the write permission', async (key, override) => {
      const handler = key === 'run' ? runHandler(m, override) : (seg, o) => override(seg, o) ?? res(m.run());
      const s = setup(m, handler);
      expect(text(await call(s, m.tools[key], m.args[key]))).toMatch(m.writeScope);
    });

    it('a 403 on a read names the read permission', async () => {
      const s = setup(m, () => res('', 403));
      const out = text(await call(s, m.tools.list, m.args.list));
      expect(out).toMatch(m.readScope);
      expect(out).not.toMatch(/write/);
    });
  });

  describe('reads', () => {
    it.each([[true], [false]])('get reports truncation=%s from the next-page indicator', async (next) => {
      const s = setup(m, (seg) => (m.isSubList(seg)
        ? res(m.pageAnswer(m.truncatedKey, next), 200, m.pageHeaders?.(next) ?? {})
        : res(m.run())));
      const out = JSON.parse(text(await call(s, m.tools.get, m.args.get)));
      expect(out[m.truncatedKey]).toBe(next);
    });

    it.each([m.prTool, [m.tools.list, m.args.list]])(
      '%s: a malformed JSON answer reaches neither the agent nor the log (SEC-6)', async (tool, args) => {
        const s = setup(m, () => res(SECRET));
        const r = await call(s, tool, args);
        expect(r.isError).toBe(true);
        expect(text(r)).toMatch(/not valid JSON/);
        expect(JSON.stringify(r)).not.toContain(SECRET);
        expect(JSON.stringify(s.log.mock.calls)).not.toContain(SECRET);
      },
    );
  });

  describe('log tail', () => {
    const big = 'a'.repeat(300 * 1024) + 'TAIL';

    it.each([
      ['one oversized chunk', [300 * 1024]],
      ['many chunks', Array.from({ length: 40 }, () => 8 * 1024)],
      ['mixed chunks', [3, 70 * 1024, 5, 200 * 1024, 7]],
      ['small chunks (copy work must stay linear)', Array.from({ length: 1024 }, () => 256)],
    ])('keeps at most N bytes in memory with linear copy work (%s)', async (_, sizes) => {
      const maxBytes = 16 * 1024;
      const enc = new TextEncoder();
      const parts = sizes.map((n, i) => enc.encode(String.fromCharCode(97 + (i % 26)).repeat(n)));
      const whole = Buffer.concat(parts);
      const body = new ReadableStream({ start(c) { parts.forEach((p) => c.enqueue(p)); c.close(); } });
      const concat = vi.spyOn(Buffer, 'concat');
      const from = vi.spyOn(Buffer, 'from');
      const set = vi.spyOn(Uint8Array.prototype, 'set');
      try {
        const out = await m.readTail(new Response(body, { status: 200 }), maxBytes);
        expect(out.text).toBe(`[last ${maxBytes} bytes]\n${whole.subarray(whole.length - maxBytes).toString()}`);
        const made = [...concat.mock.results, ...from.mock.results].map((r) => r.value?.length ?? 0);
        expect(Math.max(0, ...made)).toBeLessThanOrEqual(2 * maxBytes);
        // Copy work is linear: every input byte at most once, plus one rebuild of the tail.
        const copied = made.reduce((a, b) => a + b, 0) + set.mock.calls.reduce((a, [src]) => a + (src?.length ?? 0), 0);
        expect(copied).toBeLessThanOrEqual(whole.length + 2 * maxBytes);
      } finally {
        concat.mockRestore();
        from.mockRestore();
        set.mockRestore();
      }
    });

    it('a 200 that ignores Range is cut to the last N bytes', async () => {
      const s = setup(m, () => res(big));
      expect(text(await call(s, m.tools.log, m.args.log))).toBe('[last 4 bytes]\nTAIL');
    });

    it('a 206 larger than asked is cut', async () => {
      const s = setup(m, () => res(big, 206, { 'Content-Range': `bytes 0-${big.length - 1}/${big.length}` }));
      expect(text(await call(s, m.tools.log, m.args.log))).toBe('[last 4 bytes]\nTAIL');
    });

    it('416 is an empty log', async () => {
      const s = setup(m, () => res(null, 416));
      const r = await call(s, m.tools.log, m.args.log);
      expect(r.isError).toBeFalsy();
      expect(text(r)).toBe('');
    });

    it('a 206 that is not the end of the log is refused and its open body is cancelled', async () => {
      const { body, cancel } = stalledBody();
      const s = setup(m, () => new Response(body, { status: 206, headers: { 'Content-Range': 'bytes 0-99/1000' } }));
      expect(text(await call(s, m.tools.log, m.args.log))).toMatch(/not the log's end/);
      expect(cancel).toHaveBeenCalled();
    });

    it('a stalled body times out after 30 s and the stream is cancelled', async () => {
      vi.useFakeTimers();
      const { body, cancel } = stalledBody();
      const s = setup(m, () => new Response(body, { status: 200 }));
      const pending = call(s, m.tools.log, m.args.log);
      await vi.advanceTimersByTimeAsync(30_000);
      expect(text(await pending)).toMatch(/log read timed out/);
      expect(cancel).toHaveBeenCalled();
    });

    it('a stalled first request times out after 30 s', async () => {
      vi.useFakeTimers();
      const s = setup(m, (seg, opts) => new Promise((_, reject) => {
        opts.signal.addEventListener('abort', () => reject(opts.signal.reason));
      }));
      const pending = call(s, m.tools.log, m.args.log);
      await vi.advanceTimersByTimeAsync(30_000);
      expect(text(await pending)).toMatch(/log read timed out/);
    });
  });

  describe('the real auth layer releases a response it retries', () => {
    it.each([
      ['a rate limit', 'POST', 429],
      ['a GET 5xx', 'GET', 503],
    ])('%s: the first body is cancelled before the retry', async (_, method, status) => {
      const { body, cancel } = stalledBody();
      const fetch = vi.fn()
        .mockResolvedValueOnce(new Response(body, { status, headers: { 'Retry-After': '0' } }))
        .mockResolvedValueOnce(res({}));
      const auth = m.createAuth(m.cfg, { fetch, sleep: async () => {} });
      const r = await auth[m.fetchName](['x'], { method, ...(method === 'POST' ? { body: {} } : {}) });
      expect(r.status).toBe(200);
      expect(fetch).toHaveBeenCalledTimes(2);
      expect(cancel).toHaveBeenCalled();
    });
  });

  describe('writes go through the real auth layer once', () => {
    it.each(['run', 'stop'])('%s: a 5xx on the write is not retried', async (key) => {
      const fetch = vi.fn(async (url, opts) => {
        if (opts.method === 'POST') return res('', 503);
        if (/refs\/branches|\/branches\//.test(url)) return res({ name: 'feature/x' });
        if (key === 'run') return res(m.runsAnswer([]));
        return res(m.run());
      });
      const auth = m.createAuth(m.cfg, { fetch, sleep: async () => {} });
      const tools = {};
      const server = { tool(name, desc, schema, h) { tools[name] = { schema, handler: h }; } };
      m.register(server, { log: vi.fn(), isToolEnabled: () => true, ...m.configure(m.cfg, () => auth) });
      const r = await tools[m.tools[key]].handler(m.args[key]);
      expect(r.isError).toBe(true);
      expect(fetch.mock.calls.filter(([, o]) => o.method === 'POST')).toHaveLength(1);
    });
  });
});
