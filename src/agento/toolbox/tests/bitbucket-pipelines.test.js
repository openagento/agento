import { describe, it, expect, vi } from 'vitest';

import { register, validateBranch, pipelineAllowed, readTail } from '../../modules/bitbucket/toolbox/bitbucket.js';

const P = '{11111111-2222-3333-4444-555555555555}';
const AGENT = '{aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee}';
const OTHER = '{99999999-bbbb-cccc-dddd-eeeeeeeeeeee}';

function makeServer() {
  const tools = {};
  return { tools, tool(name, desc, schema, handler) { tools[name] = { desc, schema, handler }; } };
}

function res(body, status = 200, headers = {}) {
  const text = typeof body === 'string' ? body : JSON.stringify(body);
  const h = new Headers(headers);
  return new Response(status === 204 || status === 416 || (status >= 300 && status < 400) ? null : text, { status, headers: h });
}

function fakeAuth(handler, extra = {}) {
  return {
    isConfigured: () => true,
    bbFetch: vi.fn(async (segments, opts = {}) => handler(segments, opts)),
    fetchLogRedirect: vi.fn(),
    ...extra,
  };
}

const BASE_CFG = {
  bitbucket_workspace: 'acme', bitbucket_email: 'e@example.com', bitbucket_api_token: 'tok',
  repo_allowlist: 'api', pipeline_allowlist: 'deploy-staging', bitbucket_account_uuid: AGENT,
};

function setup(handler, cfg = {}, extra = {}) {
  const auth = fakeAuth(handler, extra);
  const s = makeServer();
  register(s, {
    log: vi.fn(), moduleConfigs: { bitbucket: { ...BASE_CFG, ...cfg } },
    isToolEnabled: () => true, bitbucketAuthFactory: () => auth,
  });
  return { auth, tools: s.tools };
}

const text = (r) => r.content[0].text;
const run = { uuid: P, build_number: 7, state: { name: 'COMPLETED', result: { name: 'FAILED' } },
  target: { ref_name: 'main', selector: { pattern: 'deploy-staging' } }, creator: { uuid: AGENT } };

describe('validateBranch', () => {
  it.each(['main', 'feature/ci-fix', 'release-1.2', 'a_b'])('accepts %s', (b) => expect(validateBranch(b)).toBeNull());
  it.each(['-x', '/x', '.x', 'x/', 'x.', 'x.lock', 'a/b.lock/c', 'a/./b', 'a/.hidden', 'a..b', 'a//b', 'a@{1}', 'a b', 'a:b', ''])(
    'refuses %j', (b) => expect(validateBranch(b)).toMatch(/not a safe branch name/),
  );
});

describe('pipelineAllowed: four states on the raw value (D-CI-1)', () => {
  it.each([
    [undefined, /not configured/],
    [null, /not configured/],
    ['', null],
    ['   ', null],
    [',,,', /malformed/],
    ['deploy-staging', null],
    ['other', /not in pipeline_allowlist/],
  ])('raw %j', (raw, want) => {
    const got = pipelineAllowed(raw, 'deploy-staging', 'pipeline_allowlist');
    if (want === null) expect(got).toBeNull(); else expect(got).toMatch(want);
  });
});

describe('readTail', () => {
  it('returns the whole body for 200 within the bound', async () => {
    expect(await readTail(res('abc'), 10)).toEqual({ text: 'abc', truncated: false });
  });
  it('keeps only the last N bytes when the server ignores Range', async () => {
    const r = await readTail(res('x'.repeat(50) + 'END'), 3);
    expect(r).toEqual({ text: '[last 3 bytes]\nEND', truncated: true });
  });
  it('206 from offset 0 is the whole log', async () => {
    const r = await readTail(res('abc', 206, { 'Content-Range': 'bytes 0-2/3' }), 10);
    expect(r.truncated).toBe(false);
  });
  it('206 from a later offset is truncated', async () => {
    const r = await readTail(res('bc', 206, { 'Content-Range': 'bytes 1-2/3' }), 10);
    expect(r).toEqual({ text: '[last 2 bytes]\nbc', truncated: true });
  });
  it('refuses a 206 that is not the end of the log', async () => {
    await expect(readTail(res('ab', 206, { 'Content-Range': 'bytes 0-1/3' }), 10)).rejects.toThrow(/not the log's end/);
  });
  it('an unparsable 206 counts as truncated', async () => {
    expect((await readTail(res('ab', 206), 10)).truncated).toBe(true);
  });
  it('rejects when the signal aborts mid-read', async () => {
    const controller = new AbortController();
    const body = new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode('a')); } });
    const pending = readTail(new Response(body), 10, controller.signal);
    controller.abort(new Error('log read timed out'));
    await expect(pending).rejects.toThrow();
  });
});

describe('bitbucket_list_pipelines / get_pipeline', () => {
  it('lists runs with a compact projection and filters by branch in code too', async () => {
    const { auth, tools } = setup(() => res({ values: [run, { ...run, target: { ref_name: 'other' } }], next: 'x' }));
    const out = JSON.parse(text(await tools.bitbucket_list_pipelines.handler({ repo: 'api', branch: 'main' })));
    expect(out.more).toBe(true);
    expect(out.runs).toHaveLength(1);
    expect(out.runs[0]).toMatchObject({ build_number: 7, state: 'COMPLETED', result: 'FAILED', branch: 'main' });
    expect(auth.bbFetch.mock.calls[0][1].query).toMatchObject({ 'target.ref_name': 'main', pagelen: 10 });
  });

  it('reads a run with its steps and sends the UUID with braces', async () => {
    const { auth, tools } = setup((seg) => (seg.at(-1) === 'steps'
      ? res({ values: [{ uuid: 's1', name: 'Build', state: { name: 'COMPLETED', result: { name: 'FAILED' } } }] })
      : res(run)));
    const out = JSON.parse(text(await tools.bitbucket_get_pipeline.handler({ repo: 'api', pipeline_uuid: P.slice(1, -1) })));
    expect(out.steps).toEqual([{ uuid: 's1', name: 'Build', state: 'COMPLETED', result: 'FAILED' }]);
    expect(out.steps_truncated).toBe(false);
    expect(auth.bbFetch.mock.calls[0][0]).toContain(P);
  });

  it('names the missing token scope on 403', async () => {
    const { tools } = setup(() => res('', 403));
    const r = await tools.bitbucket_get_pipeline.handler({ repo: 'api', pipeline_uuid: P });
    expect(text(r)).toMatch(/read:pipeline:bitbucket/);
  });

  it('refuses a repo outside the allow-list without a call', async () => {
    const { auth, tools } = setup(() => res({}));
    const r = await tools.bitbucket_list_pipelines.handler({ repo: 'secret' });
    expect(r.isError).toBe(true);
    expect(auth.bbFetch).not.toHaveBeenCalled();
  });
});

describe('bitbucket_get_pipeline_log', () => {
  const args = { repo: 'api', pipeline_uuid: P, step_uuid: P, tail_bytes: 4 };

  it('sends Range and */* and returns the tail', async () => {
    const { auth, tools } = setup(() => res('ok\n', 206, { 'Content-Range': 'bytes 0-2/3' }));
    expect(text(await tools.bitbucket_get_pipeline_log.handler(args))).toBe('ok\n');
    const opts = auth.bbFetch.mock.calls[0][1];
    expect(opts.headers).toEqual({ Accept: '*/*', Range: 'bytes=-4' });
    expect(opts.redirect).toBe('manual');
  });

  it('follows a redirect through fetchLogRedirect with Range only (no token)', async () => {
    const redirect = vi.fn(async () => res('tail', 206, { 'Content-Range': 'bytes 6-9/10' }));
    const { tools } = setup(() => res(null, 302, { Location: 'https://b.s3.amazonaws.com/l?sig=1' }), {}, { fetchLogRedirect: redirect });
    expect(text(await tools.bitbucket_get_pipeline_log.handler(args))).toBe('[last 4 bytes]\ntail');
    expect(redirect.mock.calls[0][0]).toBe('https://b.s3.amazonaws.com/l?sig=1');
    expect(redirect.mock.calls[0][1].headers).toEqual({ Range: 'bytes=-4' });
  });

  it('a 403 from the signed URL is not blamed on the token scope', async () => {
    const { tools } = setup(() => res(null, 302, { Location: 'https://b.s3.amazonaws.com/l' }), {},
      { fetchLogRedirect: async () => res('', 403) });
    const r = await tools.bitbucket_get_pipeline_log.handler(args);
    expect(text(r)).toMatch(/log download HTTP 403/);
    expect(text(r)).not.toMatch(/read:pipeline/);
  });
});

describe('bitbucket_run_pipeline', () => {
  const args = { repo: 'api', branch: 'feature/x', pipeline: 'deploy-staging', variables: { ENV: 'stg' } };

  function happy(extra = () => null) {
    return (seg, opts) => extra(seg, opts)
      || (seg.includes('refs') ? res({ name: 'feature/x' })
        : opts.method === 'POST' ? res({ uuid: P, build_number: 8 }, 201)
          : res({ values: [] }));
  }

  it('checks the branch (split on /), the active runs, then POSTs once with secured:false', async () => {
    const { auth, tools } = setup(happy());
    const r = await tools.bitbucket_run_pipeline.handler(args);
    expect(text(r)).toMatch(/#8/);
    const calls = auth.bbFetch.mock.calls;
    expect(calls[0][0]).toEqual(['repositories', 'acme', 'api', 'refs', 'branches', 'feature', 'x']);
    const post = calls.find(([, o]) => o?.method === 'POST');
    expect(post[1].body.target).toEqual({ type: 'pipeline_ref_target', ref_type: 'branch', ref_name: 'feature/x',
      selector: { type: 'custom', pattern: 'deploy-staging' } });
    expect(post[1].body.variables).toEqual([{ key: 'ENV', value: 'stg', secured: false }]);
  });

  it('names the active run it refuses on', async () => {
    const active = { ...run, build_number: 5, state: { name: 'IN_PROGRESS' },
      target: { ref_name: 'feature/x', selector: { type: 'custom', pattern: 'deploy-staging' } } };
    const { auth, tools } = setup(happy((seg, o) => (!seg.includes('refs') && o.method !== 'POST' ? res({ values: [active] }) : null)));
    expect(text(await tools.bitbucket_run_pipeline.handler(args))).toMatch(/already runs.*#5/);
    expect(auth.bbFetch.mock.calls.some(([, o]) => o?.method === 'POST')).toBe(false);
  });
});

describe('bitbucket_stop_pipeline', () => {
  it('stops a run this agent started (UUID compare ignores braces and case)', async () => {
    const { auth, tools } = setup((seg, o) => (o.method === 'POST' ? res('', 204)
      : res({ ...run, creator: { uuid: AGENT.slice(1, -1).toUpperCase() } })));
    expect((await tools.bitbucket_stop_pipeline.handler({ repo: 'api', pipeline_uuid: P })).isError).toBeFalsy();
    expect(auth.bbFetch.mock.calls[1][0].at(-1)).toBe('stopPipeline');
  });

  it.each([
    [{ creator: { uuid: OTHER } }, {}, /not started by this agent/],
    [{ creator: undefined }, {}, /not started by this agent/],
    [{}, { bitbucket_account_uuid: '' }, /bitbucket_account_uuid is not configured/],
  ])('refuses run %j cfg %j', async (over, cfg, want) => {
    const { auth, tools } = setup(() => res({ ...run, ...over }), cfg);
    const r = await tools.bitbucket_stop_pipeline.handler({ repo: 'api', pipeline_uuid: P });
    expect(text(r)).toMatch(want);
    expect(auth.bbFetch.mock.calls.some(([, o]) => o?.method === 'POST')).toBe(false);
  });
});
