import { describe, it, expect, vi } from 'vitest';

import { register, validateBranch, workflowAllowed } from '../../modules/github/toolbox/github.js';
import { describeHttpError } from '../../modules/github/toolbox/github-auth.js';

function makeServer() {
  const tools = {};
  return { tools, tool(name, desc, schema, handler) { tools[name] = { desc, schema, handler }; } };
}

function res(body, status = 200, headers = {}) {
  const empty = status === 204 || status === 416 || (status >= 300 && status < 400);
  return new Response(empty ? null : (typeof body === 'string' ? body : JSON.stringify(body)), { status, headers });
}

const BASE_CFG = {
  github_owner: 'acme', github_login: 'Agent-Bot', github_token: 'ghp_secret',
  repo_allowlist: 'api', workflow_allowlist: 'deploy.yml',
};

function setup(handler, cfg = {}, extra = {}) {
  const auth = {
    isConfigured: () => true,
    ghFetch: vi.fn(async (segments, opts = {}) => handler(segments.map(String), opts)),
    describeError: async (r) => new Error(`HTTP ${r.status}`),
    isRateLimited: (r) => r.headers.get('x-ratelimit-remaining') === '0',
    fetchLogRedirect: vi.fn(),
    ...extra,
  };
  const s = makeServer();
  register(s, {
    log: vi.fn(), moduleConfigs: { github: { ...BASE_CFG, ...cfg } },
    isToolEnabled: () => true, githubAuthFactory: () => auth,
  });
  return { auth, tools: s.tools };
}

const text = (r) => r.content[0].text;
const posts = (auth) => auth.ghFetch.mock.calls.filter(([, o]) => o?.method === 'POST');
const wfRun = { id: 42, run_number: 3, status: 'completed', conclusion: 'failure', head_branch: 'main',
  head_sha: 'abc123', path: '.github/workflows/deploy.yml', event: 'push', created_at: 't0', updated_at: 't1', name: 'Deploy',
  triggering_actor: { login: 'agent-bot' }, html_url: 'https://github.com/acme/api/actions/runs/42' };

describe('helpers are the same contract as the bitbucket copies', () => {
  it('validateBranch refuses a dot component', () => expect(validateBranch('a/./b')).toMatch(/not a safe/));
  it.each([[undefined, /not configured/], ['', null], [' , ', /malformed/], ['deploy.yml', null], ['x.yml', /not in/]])(
    'workflowAllowed %j', (raw, want) => {
      const got = workflowAllowed(raw, 'deploy.yml', 'workflow_allowlist');
      if (want === null) expect(got).toBeNull(); else expect(got).toMatch(want);
    },
  );
});

describe('github_list_workflow_runs / get_workflow_run', () => {
  it('lists runs of one workflow with branch filter', async () => {
    const next = { Link: '<https://api.github.com/x?page=2>; rel="next"' };
    const { auth, tools } = setup(() => res({ total_count: 5, workflow_runs: [wfRun, { ...wfRun, head_branch: 'x' },
      { ...wfRun, id: 43, path: '.github/workflows/other.yml' }] }, 200, next));
    const out = JSON.parse(text(await tools.github_list_workflow_runs.handler({ repo: 'api', branch: 'main', workflow: 'deploy.yml' })));
    expect(out.runs).toHaveLength(1);
    expect(out.runs[0]).toEqual({
      id: 42, run_number: 3, name: 'Deploy', workflow_path: '.github/workflows/deploy.yml', event: 'push',
      status: 'completed', conclusion: 'failure', branch: 'main', head_sha: 'abc123', triggering_actor: 'agent-bot',
      created_at: 't0', updated_at: 't1', html_url: 'https://github.com/acme/api/actions/runs/42',
    });
    expect(out.more).toBe(true);
    const [seg, opts] = auth.ghFetch.mock.calls[0];
    expect(seg).toEqual(['repos', 'acme', 'api', 'actions', 'workflows', 'deploy.yml', 'runs']);
    expect(opts.query).toEqual({ branch: 'main', per_page: 10 });
  });

  it('reads a run with its jobs', async () => {
    const job = { id: 7, name: 'test', status: 'completed', conclusion: 'failure', started_at: 's', completed_at: 'c' };
    const { tools } = setup((seg) => (seg.at(-1) === 'jobs' ? res({ total_count: 999, jobs: [job] }) : res(wfRun)));
    const out = JSON.parse(text(await tools.github_get_workflow_run.handler({ repo: 'api', run_id: 42 })));
    expect(out.jobs).toEqual([job]);
    expect(out.jobs_truncated).toBe(false);
    expect(out.html_url).toBe(wfRun.html_url);
  });

  it('list without a next link has more=false even when total_count is larger', async () => {
    const { tools } = setup(() => res({ total_count: 500, workflow_runs: [wfRun] }));
    const out = JSON.parse(text(await tools.github_list_workflow_runs.handler({ repo: 'api' })));
    expect(out.more).toBe(false);
  });

  it.each([
    [{}, /Actions: Read/],
    [{ 'x-ratelimit-remaining': '0' }, /rate limit/],
  ])('403 with headers %j explains %s', async (headers, want) => {
    const { tools } = setup(() => res('', 403, headers));
    expect(text(await tools.github_get_workflow_run.handler({ repo: 'api', run_id: 42 }))).toMatch(want);
  });
});

describe('GitHub diagnostics keep the provider message (R3, R10)', () => {
  const real = { describeError: (r) => describeHttpError(r, { redact: ['ghp_secret_value'] }) };

  it('a 403 gives the GitHub message and the permission hint', async () => {
    const { tools } = setup(() => res({ message: 'Resource not accessible by personal access token' }, 403), {}, real);
    const out = text(await tools.github_get_workflow_run.handler({ repo: 'api', run_id: 42 }));
    expect(out).toMatch(/Resource not accessible by personal access token/);
    expect(out).toMatch(/Actions: Read/);
  });

  it('a 422 on dispatch gives the GitHub message and the workflow_dispatch hint', async () => {
    const { tools } = setup((seg, o) => (seg[3] === 'branches' ? res({ name: 'feature/x' })
      : o.method === 'POST' ? res({ message: 'Unexpected inputs provided: ["x"]' }, 422)
        : res({ workflow_runs: [] })), {}, real);
    const out = text(await tools.github_run_workflow.handler({ repo: 'api', branch: 'feature/x', workflow: 'deploy.yml' }));
    expect(out).toMatch(/Unexpected inputs provided/);
    expect(out).toMatch(/workflow_dispatch/);
  });
});

describe('github_get_job_log', () => {
  const args = { repo: 'api', job_id: 7, tail_bytes: 4 };

  it('follows the 302 to the signed URL with Range only and returns the tail', async () => {
    const redirect = vi.fn(async () => res('tail', 206, { 'Content-Range': 'bytes 6-9/10' }));
    const { auth, tools } = setup(() => res(null, 302, { Location: 'https://x.blob.core.windows.net/l?sig=1' }), {},
      { fetchLogRedirect: redirect });
    expect(text(await tools.github_get_job_log.handler(args))).toBe('[last 4 bytes]\ntail');
    expect(auth.ghFetch.mock.calls[0][1]).toMatchObject({ redirect: 'manual', headers: { Range: 'bytes=-4' } });
    expect(redirect.mock.calls[0][1].headers).toEqual({ Range: 'bytes=-4' });
  });

  it('reports a refused redirect host', async () => {
    const { tools } = setup(() => res(null, 302, { Location: 'https://evil.example.com/l' }), {},
      { fetchLogRedirect: async () => { throw new Error('log redirect refused'); } });
    expect(text(await tools.github_get_job_log.handler(args))).toMatch(/log redirect refused/);
  });
});

describe('github_run_workflow', () => {
  const args = { repo: 'api', branch: 'feature/x', workflow: 'deploy.yml', inputs: { env: 'stg' } };

  function happy(override = () => null, dispatch = () => res({ workflow_run_id: 99, html_url: 'https://github.com/acme/api/actions/runs/99' })) {
    return (seg, opts) => override(seg, opts)
      || (seg[3] === 'branches' ? res({ name: 'feature/x' })
        : opts.method === 'POST' ? dispatch()
          : res({ total_count: 0, workflow_runs: [] }));
  }

  it('checks the branch, the active runs, then dispatches once with return_run_details', async () => {
    const { auth, tools } = setup(happy());
    expect(text(await tools.github_run_workflow.handler(args))).toMatch(/run 99/);
    expect(auth.ghFetch.mock.calls[0][0]).toEqual(['repos', 'acme', 'api', 'branches', 'feature', 'x']);
    const [[seg, opts]] = posts(auth);
    expect(seg).toEqual(['repos', 'acme', 'api', 'actions', 'workflows', 'deploy.yml', 'dispatches']);
    expect(opts.body).toEqual({ ref: 'feature/x', inputs: { env: 'stg' }, return_run_details: true });
  });

  it('a 204 means started with no id', async () => {
    const { tools } = setup(happy(undefined, () => res(null, 204)));
    expect(text(await tools.github_run_workflow.handler(args))).toMatch(/gave no run id/);
  });

  it('names the active run it refuses on', async () => {
    const active = { id: 5, status: 'in_progress', head_branch: 'feature/x', path: '.github/workflows/deploy.yml' };
    const { auth, tools } = setup(happy((seg, o) => (seg.at(-1) === 'runs' && !o.method ? res({ workflow_runs: [active] }) : null)));
    expect(text(await tools.github_run_workflow.handler(args))).toMatch(/already runs.*run 5/);
    expect(posts(auth)).toHaveLength(0);
  });
});

describe('github_cancel_workflow_run', () => {
  it('cancels a run this agent triggered (login compare ignores case)', async () => {
    const { auth, tools } = setup((seg, o) => (o.method === 'POST' ? res('', 202) : res(wfRun)));
    expect((await tools.github_cancel_workflow_run.handler({ repo: 'api', run_id: 42 })).isError).toBeFalsy();
    expect(posts(auth)[0][0].at(-1)).toBe('cancel');
  });

  it.each([
    [{ triggering_actor: { login: 'someone' } }, {}, /not started by this agent/],
    [{ triggering_actor: null }, {}, /not started by this agent/],
    [{}, { github_login: '' }, /github_login is not configured/],
  ])('refuses run %j cfg %j', async (over, cfg, want) => {
    const { auth, tools } = setup(() => res({ ...wfRun, ...over }), cfg);
    expect(text(await tools.github_cancel_workflow_run.handler({ repo: 'api', run_id: 42 }))).toMatch(want);
    expect(posts(auth)).toHaveLength(0);
  });
});
