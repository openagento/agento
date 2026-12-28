import { describe, it, expect, vi } from 'vitest';
import { createGitHubAuth, describeHttpError, linkNext } from '../../modules/github/toolbox/github-auth.js';

const CFG = { github_owner: 'acme', github_token: 'ghp_secret', github_login: 'agent-bot' };
const okRes = (body = {}, headers = {}) => ({
  ok: true, status: 200,
  headers: { get: (k) => headers[k.toLowerCase()] ?? null },
  json: async () => body, text: async () => JSON.stringify(body),
});
const errRes = (status, headers = {}) => ({
  ok: false, status,
  headers: { get: (k) => headers[k.toLowerCase()] ?? null },
  json: async () => ({}), text: async () => '',
});

describe('createGitHubAuth', () => {
  it('is not configured without an owner or a token', () => {
    expect(createGitHubAuth({}).isConfigured()).toBe(false);
    expect(createGitHubAuth({ github_owner: 'acme' }).isConfigured()).toBe(false);
    expect(createGitHubAuth(CFG).isConfigured()).toBe(true);
  });

  it('sends a Bearer token, the API version header and a JSON Accept', async () => {
    const fetch = vi.fn(async () => okRes());
    await createGitHubAuth(CFG, { fetch }).ghFetch(['user']);
    const [url, opts] = fetch.mock.calls[0];
    expect(url).toBe('https://api.github.com/user');
    expect(opts.headers.Authorization).toBe('Bearer ghp_secret');
    expect(opts.headers['X-GitHub-Api-Version']).toBe('2022-11-28');
    expect(opts.headers.Accept).toBe('application/vnd.github+json');
  });

  it('ignores any attempt to redirect the API host through config', async () => {
    const fetch = vi.fn(async () => okRes());
    await createGitHubAuth({ ...CFG, github_api_base: 'https://evil.test' }, { fetch }).ghFetch(['user']);
    expect(fetch.mock.calls[0][0]).toBe('https://api.github.com/user');
  });

  it('rejects absolute URLs smuggled through a path segment', async () => {
    const auth = createGitHubAuth(CFG, { fetch: vi.fn() });
    await expect(auth.ghFetch(['https://evil.test/x'])).rejects.toThrow(/absolute URLs/);
    await expect(auth.ghFetch([])).rejects.toThrow(/non-empty/);
  });

  it('rejects a repos path whose owner differs from the configured owner', async () => {
    const auth = createGitHubAuth(CFG, { fetch: vi.fn() });
    await expect(auth.ghFetch(['repos', 'evil', 'api', 'pulls'])).rejects.toThrow(/owner/);
  });

  it('encodes path segments', async () => {
    const fetch = vi.fn(async () => okRes());
    await createGitHubAuth(CFG, { fetch }).ghFetch(['repos', 'acme', 'a b', 'pulls']);
    expect(fetch.mock.calls[0][0]).toBe('https://api.github.com/repos/acme/a%20b/pulls');
  });

  it('retries a 429 for any method and honours retry-after', async () => {
    const sleep = vi.fn(async () => {});
    const fetch = vi.fn()
      .mockResolvedValueOnce(errRes(429, { 'retry-after': '2' }))
      .mockResolvedValueOnce(okRes());
    const res = await createGitHubAuth(CFG, { fetch, sleep }).ghFetch(['user'], { method: 'POST' });
    expect(res.ok).toBe(true);
    expect(sleep).toHaveBeenCalledWith(2000);
  });

  it('retries a 403 that is a rate limit (retry-after OR x-ratelimit-remaining: 0), not a plain 403', async () => {
    const sleep = vi.fn(async () => {});
    // primary limit
    const fetch1 = vi.fn()
      .mockResolvedValueOnce(errRes(403, { 'x-ratelimit-remaining': '0', 'x-ratelimit-reset': '1' }))
      .mockResolvedValueOnce(okRes());
    expect((await createGitHubAuth(CFG, { fetch: fetch1, sleep }).ghFetch(['user'])).ok).toBe(true);

    // secondary limit: 403 + retry-after, no x-ratelimit-remaining header at all
    const fetch2 = vi.fn()
      .mockResolvedValueOnce(errRes(403, { 'retry-after': '3' }))
      .mockResolvedValueOnce(okRes());
    expect((await createGitHubAuth(CFG, { fetch: fetch2, sleep }).ghFetch(['user'])).ok).toBe(true);
    expect(sleep).toHaveBeenLastCalledWith(3000);

    const fetch3 = vi.fn(async () => errRes(403)); // plain 403 = forbidden, NOT a rate limit
    const res = await createGitHubAuth(CFG, { fetch: fetch3, sleep }).ghFetch(['user']);
    expect(res.status).toBe(403);
    expect(fetch3).toHaveBeenCalledTimes(1);
  });

  it('gives up rather than retrying earlier than GitHub instructed', async () => {
    // GitHub: "you should not retry your request until after that many seconds has elapsed".
    // A wait longer than the cap means this poll is over — the next cron tick retries.
    const sleep = vi.fn(async () => {});
    const fetch = vi.fn(async () => errRes(429, { 'retry-after': '600' }));
    const res = await createGitHubAuth(CFG, { fetch, sleep }).ghFetch(['user']);
    expect(res.status).toBe(429);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(sleep).not.toHaveBeenCalled();
  });

  it('gives up on an UNINSTRUCTED rate limit rather than holding the poll for GitHub\'s minimum minute', async () => {
    // No retry-after and no x-ratelimit headers ⇒ GitHub's documented floor is one minute, which exceeds
    // RATE_LIMIT_MAX_WAIT_MS. Waiting less is what gets an integration banned; waiting a minute outlives
    // the publisher's 60s read timeout. So the only correct move is to return and let the next tick retry.
    const sleep = vi.fn(async () => {});
    const fetch = vi.fn(async () => errRes(429));
    const res = await createGitHubAuth(CFG, { fetch, sleep }).ghFetch(['user']);
    expect(sleep).not.toHaveBeenCalled();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(res.status).toBe(429);
  });

  it('honours an instructed wait that fits inside the cap, once only', async () => {
    const sleep = vi.fn(async () => {});
    const fetch = vi.fn()
      .mockResolvedValueOnce(errRes(429, { 'retry-after': '10' }))
      .mockResolvedValueOnce(errRes(429, { 'retry-after': '10' }));
    const res = await createGitHubAuth(CFG, { fetch, sleep }).ghFetch(['user']);
    expect(sleep).toHaveBeenCalledTimes(1);
    expect(sleep).toHaveBeenCalledWith(10000);  // exactly as instructed, never less
    expect(fetch).toHaveBeenCalledTimes(2);     // MAX_RATE_LIMIT_RETRIES = 1
    expect(res.status).toBe(429);
  });

  it('retries a 5xx for GET only, never for a mutating POST', async () => {
    const sleep = vi.fn(async () => {});
    const getFetch = vi.fn().mockResolvedValueOnce(errRes(502)).mockResolvedValueOnce(okRes());
    expect((await createGitHubAuth(CFG, { fetch: getFetch, sleep }).ghFetch(['user'])).ok).toBe(true);

    const postFetch = vi.fn(async () => errRes(502));
    const res = await createGitHubAuth(CFG, { fetch: postFetch, sleep }).ghFetch(['user'], { method: 'POST' });
    expect(res.status).toBe(502);
    expect(postFetch).toHaveBeenCalledTimes(1);
  });

  it('gives up after MAX_RETRIES on a retryable 5xx GET', async () => {
    const sleep = vi.fn(async () => {});
    const fetch = vi.fn(async () => errRes(503));
    const res = await createGitHubAuth(CFG, { fetch, sleep }).ghFetch(['user']);
    expect(res.status).toBe(503);
    expect(fetch).toHaveBeenCalledTimes(4); // initial + MAX_RETRIES(3)
  });

  it('ghGraphql posts to the graphql endpoint and throws on GraphQL errors', async () => {
    const fetch = vi.fn(async () => okRes({ data: { ok: 1 } }));
    const auth = createGitHubAuth(CFG, { fetch });
    expect(await auth.ghGraphql('query{x}', { a: 1 })).toEqual({ ok: 1 });
    expect(fetch.mock.calls[0][0]).toBe('https://api.github.com/graphql');
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ query: 'query{x}', variables: { a: 1 } });

    const errFetch = vi.fn(async () => okRes({ errors: [{ message: 'nope' }] }));
    await expect(createGitHubAuth(CFG, { fetch: errFetch }).ghGraphql('q', {})).rejects.toThrow(/GraphQL/);
  });

  it('never echoes the token in an error message', async () => {
    const fetch = vi.fn(async () => { throw new Error('network down'); });
    await expect(createGitHubAuth(CFG, { fetch }).ghFetch(['user'])).rejects.not.toThrow(/ghp_secret/);
  });
});

describe('describeHttpError', () => {
  const failed = (status, body) => ({ ok: false, status, text: async () => body });

  it("carries GitHub's message — the only thing that separates two identical 404s", async () => {
    // The real incident: POST /pulls answered 404 because the PAT could not write, which is
    // indistinguishable from "no such repo" until you read the message.
    const e = await describeHttpError(failed(404, JSON.stringify({ message: 'Not Found' })));
    expect(e.message).toBe('HTTP 404: Not Found');
  });

  it('appends the per-field errors[] entries that explain a 422', async () => {
    const e = await describeHttpError(failed(422, JSON.stringify({
      message: 'Validation Failed',
      errors: [{ resource: 'PullRequest', field: 'head', code: 'invalid' }],
      documentation_url: 'https://docs.github.com/rest',
    })));
    expect(e.message).toBe('HTTP 422: Validation Failed; PullRequest head invalid');
    expect(e.message).not.toContain('docs.github.com'); // only named fields are read
  });

  it('reports the status alone when the body is not JSON — an error PAGE says nothing about this call', async () => {
    const e = await describeHttpError(failed(502, '<html><body>Bad gateway</body></html>'));
    expect(e.message).toBe('HTTP 502');
    expect(e.message).not.toContain('html');
  });

  it('redacts a credential GitHub echoed back — but never a string too short to be one', async () => {
    const echoed = failed(401, JSON.stringify({ message: 'Bad credentials: ghp_secret_value' }));
    expect((await describeHttpError(echoed, { redact: ['ghp_secret_value'] })).message)
      .toBe('HTTP 401: Bad credentials: [redacted]');

    // A one-character "token" is a substring of ordinary words; redacting it would rewrite the
    // message into nonsense and destroy the diagnostic this whole helper exists to deliver.
    const short = failed(401, JSON.stringify({ message: 'Bad credentials' }));
    expect((await describeHttpError(short, { redact: ['t'] })).message).toBe('HTTP 401: Bad credentials');
  });

  it('survives a body that cannot be read, and truncates a long message', async () => {
    const drained = { ok: false, status: 500, text: async () => { throw new Error('already consumed'); } };
    expect((await describeHttpError(drained)).message).toBe('HTTP 500');

    const long = await describeHttpError(failed(400, JSON.stringify({ message: 'x'.repeat(1000) })));
    expect(long.message.length).toBeLessThanOrEqual('HTTP 400: '.length + 300);
  });
});

describe('linkNext', () => {
  it('detects rel="next"', () => {
    expect(linkNext('<https://api.github.com/x?page=2>; rel="next", <...>; rel="last"')).toBe(true);
    expect(linkNext('<https://api.github.com/x?page=1>; rel="prev"')).toBe(false);
    expect(linkNext(null)).toBe(false);
  });
});

describe('createGitHubAuth: CI log support', () => {
  it('passes redirect and signal through to fetch', async () => {
    const fetch = vi.fn(async () => okRes());
    const signal = new AbortController().signal;
    await createGitHubAuth(CFG, { fetch }).ghFetch(['user'], { redirect: 'manual', signal });
    expect(fetch.mock.calls[0][1]).toMatchObject({ redirect: 'manual', signal });
  });

  it.each([
    ['a rate limit', errRes(429, { 'retry-after': '1' })],
    ['a 5xx on GET', errRes(502)],
  ])('stops the wait after %s when the signal aborts', async (_, first) => {
    const controller = new AbortController();
    const fetch = vi.fn(async () => first);
    const pending = createGitHubAuth(CFG, { fetch, sleep: () => new Promise(() => {}) })
      .ghFetch(['user'], { signal: controller.signal });
    controller.abort(new Error('log read timed out'));
    await expect(pending).rejects.toThrow(/timed out/);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it('exposes isRateLimited', () => {
    const auth = createGitHubAuth(CFG, { fetch: vi.fn() });
    expect(auth.isRateLimited(errRes(403, { 'x-ratelimit-remaining': '0' }))).toBe(true);
    expect(auth.isRateLimited(errRes(403))).toBe(false);
  });

  it.each([
    'https://productionresultssa1.blob.core.windows.net/logs/x?sig=1',
    'https://pipelines.actions.githubusercontent.com/x',
  ])('follows the log redirect %s with no token and redirect:error', async (location) => {
    const fetch = vi.fn(async () => okRes());
    await createGitHubAuth(CFG, { fetch }).fetchLogRedirect(location, { headers: { Range: 'bytes=-5' } });
    const [url, opts] = fetch.mock.calls[0];
    expect(url).toBe(location);
    expect(opts).toMatchObject({ redirect: 'error', headers: { Range: 'bytes=-5' } });
    expect(JSON.stringify(opts)).not.toMatch(/ghp_secret|Bearer/);
  });

  it.each([
    'http://x.blob.core.windows.net/l',
    'https://u:p@x.blob.core.windows.net/l',
    'https://blob.core.windows.net.evil.example.com/l',
    'https://[::1]/l',
    'https://evil.example.com/l',
    undefined,
  ])('refuses the log redirect %j', async (location) => {
    const fetch = vi.fn();
    await expect(createGitHubAuth(CFG, { fetch }).fetchLogRedirect(location)).rejects.toThrow(/log redirect refused/);
    expect(fetch).not.toHaveBeenCalled();
  });
});
