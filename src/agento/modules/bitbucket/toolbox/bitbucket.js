import { z } from 'zod';
import { createBitbucketAuth } from './bitbucket-auth.js';
import { parseRepoAllowlist } from './api-handlers.js';

// Copied per module on purpose: the modules share no code (D-CI-1).
const BRANCH_CHARS = /^[A-Za-z0-9._/-]{1,255}$/;
const UUID_SHAPE = /^(\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$/;
const PARAM_KEY = /^[A-Za-z_][A-Za-z0-9_]*$/;
const MAX_PARAMS = 20;
const MAX_PARAM_VALUE_BYTES = 1024;
const DEFAULT_TAIL_BYTES = 65536;
const MAX_TAIL_BYTES = 262144;
const LOG_TIMEOUT_MS = 30000;

export function validateBranch(name) {
  const b = String(name);
  const badPart = b.split('/').some((part) => part === '' || part.startsWith('.') || part.endsWith('.lock'));
  const unsafe = !BRANCH_CHARS.test(b) || b.startsWith('-') || b.endsWith('.') || badPart
    || b.includes('..') || b.includes('@{');
  return unsafe ? `branch "${b}" is not a safe branch name` : null;
}

export function checkParams(params, label) {
  const entries = Object.entries(params || {});
  if (entries.length > MAX_PARAMS) return `${label}: at most ${MAX_PARAMS} keys`;
  for (const [key, value] of entries) {
    if (!PARAM_KEY.test(key)) return `${label}: key "${key}" must match ${PARAM_KEY}`;
    if (Buffer.byteLength(String(value), 'utf8') > MAX_PARAM_VALUE_BYTES) {
      return `${label}: value of "${key}" is over ${MAX_PARAM_VALUE_BYTES} bytes`;
    }
  }
  return null;
}

// Decided on the RAW value: only an explicitly empty string means "every pipeline" (D-CI-1, SEC-9).
export function pipelineAllowed(raw, name, field) {
  if (typeof raw !== 'string') return `${field} is not configured`;
  if (raw.trim() === '') return null;
  const names = parseRepoAllowlist(raw);
  if (names.length === 0) return `${field} is malformed`;
  return names.includes(name) ? null : `"${name}" is not in ${field}`;
}

const discard = (res) => res.body?.cancel().catch(() => {});

// V8 quotes the start of the input in a JSON SyntaxError; the answer's text must not reach a log or the agent (SEC-6).
const failureReason = (e) => (e instanceof SyntaxError ? 'the answer is not valid JSON' : e.message);

export function deadline(ms) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Error('log read timed out')), ms);
  return { signal: controller.signal, done: () => clearTimeout(timer) };
}

function contentRangeStart(res) {
  const m = /^bytes (\d+)-(\d+)\/(\d+|\*)$/.exec(res.headers?.get?.('content-range') || '');
  if (!m) return null;
  if (m[3] !== '*' && Number(m[2]) !== Number(m[3]) - 1) throw new Error("log answer is not the log's end");
  return Number(m[1]);
}

export async function readTail(res, maxBytes, signal) {
  let start;
  try {
    start = res.status === 206 ? contentRangeStart(res) : 0;
  } catch (e) {
    await discard(res);
    throw e;
  }
  if (!res.body) return { text: '', truncated: start !== 0 };
  const reader = res.body.getReader();
  const cancel = () => reader.cancel().catch(() => {});
  signal?.addEventListener('abort', cancel, { once: true });
  // A ring of maxBytes: each byte is copied once, whatever size the server sends, and the tail is rebuilt once.
  const ring = Buffer.alloc(maxBytes);
  let pos = 0;
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      const piece = value.length > maxBytes ? value.subarray(value.length - maxBytes) : value;
      const first = Math.min(piece.length, maxBytes - pos);
      ring.set(piece.subarray(0, first), pos);
      ring.set(piece.subarray(first), 0);
      pos = (pos + piece.length) % maxBytes;
      total += value.length;
    }
  } catch (e) {
    cancel();
    throw e;
  } finally {
    signal?.removeEventListener('abort', cancel);
  }
  if (signal?.aborted) throw signal.reason;
  const cut = total > maxBytes;
  const buf = cut ? Buffer.concat([ring.subarray(pos), ring.subarray(0, pos)]) : ring.subarray(0, total);
  const truncated = cut || start === null || start > 0;
  const text = buf.toString('utf8');
  return { text: truncated ? `[last ${buf.length} bytes]\n${text}` : text, truncated };
}

const NON_CUSTOM_SELECTORS = new Set(['branches', 'tags', 'bookmarks', 'default', 'pull-requests']);
const isOtherPipeline = (p, pipeline) => {
  const selector = p.target?.selector;
  const otherPattern = typeof selector?.pattern === 'string' && selector.pattern !== '' && selector.pattern !== pipeline;
  return NON_CUSTOM_SELECTORS.has(selector?.type) || otherPattern;
};
const isOtherBranch = (ref, branch) => typeof ref === 'string' && ref !== '' && ref !== branch;
const isRecord = (v) => typeof v === 'object' && v !== null && !Array.isArray(v);
const mayBeDuplicate = (p, branch, pipeline) => !isOtherBranch(p.target?.ref_name, branch)
  && !isOtherPipeline(p, pipeline) && p.state?.name !== 'COMPLETED';
const braced = (uuid) => (String(uuid).startsWith('{') ? String(uuid) : `{${uuid}}`);
const normalizeUuid = (uuid) => String(uuid || '').trim().replace(/^\{|\}$/g, '').toLowerCase();


// The agent's PR write surface — every tool opt-in (isToolEnabled) AND bounded to the SESSION-resolved
// scoped config the toolbox hands every module (ctx.moduleConfigs.bitbucket): creds + workspace +
// repo_allowlist. The workspace is NEVER a tool argument — it is fixed by config; the remaining tool
// args are VALIDATED, never TRUSTED — they may only narrow within the allow-list.
export function register(server, { log, moduleConfigs, isToolEnabled, bitbucketAuthFactory }) {
  const cfg = (moduleConfigs && moduleConfigs.bitbucket) || {};
  const auth = (bitbucketAuthFactory || createBitbucketAuth)(cfg);
  const workspace = cfg.bitbucket_workspace || null;
  const allowlist = parseRepoAllowlist(cfg.repo_allowlist);

  // At startup (registerModuleRestApis) isToolEnabled is undefined and the server is a stub, so
  // registering is harmless; at session time a disabled tool is skipped entirely (opt-in).
  const enabled = (name) => !isToolEnabled || isToolEnabled(name);

  const idArg = z.union([z.number(), z.string()]);

  // The FORMAT rule belongs in the argument's own description, not only in the tool's prose — a model
  // that knows the "workspace/repo" spelling from the Bitbucket UI writes it unless told otherwise.
  // One shared schema keeps every tool from drifting apart.
  const repoArgSchema = z.string().min(1).describe(
    'Bare repository slug WITHOUT the workspace prefix, e.g. "api" not "acme/api". '
    + 'The workspace comes from configuration.',
  );

  function err(toolName, msg) {
    log(toolName, 'BLOCKED', msg);
    return { content: [{ type: 'text', text: `Error: ${msg}` }], isError: true };
  }

  // Fail-closed by config-absence: no creds (isConfigured() already requires a configured workspace),
  // or repo not in the resolved allow-list ⇒ rejected. The workspace is fixed by config — never a tool
  // argument — so it cannot be caller-influenced. An empty allow-list rejects every repo. Returns
  // `{error}` to return directly, or `{repo}` — the normalized bare slug every caller uses from there on.
  //
  // The ARGUMENT is normalized, the ALLOW-LIST never is. "acme/api" under workspace "acme" is the agent
  // writing the UI spelling of a target it is entitled to: the request URL is built from the configured
  // workspace either way, so stripping a prefix that EQUALS that workspace cannot redirect the call and
  // cannot widen the allow-list, which stays an exact match on bare slugs. A prefix naming any OTHER
  // workspace is refused by name, and a workspace-prefixed allow-list is still only ever DIAGNOSED —
  // normalizing config entries would be the widening this deliberately avoids.
  function resolveTarget(toolName, repo) {
    if (!auth.isConfigured()) return { error: err(toolName, 'Bitbucket not configured for this scope') };
    const raw = String(repo);
    let slug = raw;
    const slash = raw.indexOf('/');
    if (slash !== -1) {
      const prefix = raw.slice(0, slash);
      if (prefix !== String(workspace)) {
        return {
          error: err(
            toolName,
            `repo "${raw}" must be a bare repository slug; the workspace is fixed to "${workspace}" by the bitbucket_workspace config`,
          ),
        };
      }
      slug = raw.slice(slash + 1);
    }
    if (!allowlist.includes(slug)) {
      const malformed = allowlist.filter((r) => r.includes('/'));
      const hint = malformed.length
        ? ` — the configured allow-list holds workspace-prefixed entries (${malformed.join(', ')}); repo_allowlist must hold bare repository slugs`
        : '';
      // Quote what the CALLER passed — the stripped remainder of a malformed argument reads as a slug
      // they never wrote.
      return { error: err(toolName, `repo "${raw}" is not in the allow-list${hint}`) };
    }
    return { repo: slug };
  }

  async function getJson(toolName, segments) {
    const r = await auth.bbFetch(segments);
    if (!r.ok) {
      await r.text().catch(() => '');
      throw new Error(`HTTP ${r.status}`);
    }
    return r.json();
  }

  // Write-tool gate: re-fetch the PR and reject anything but an OPEN PR (F-sec3). Returns an MCP error
  // object to return directly, or null when the PR is OPEN.
  async function requireOpenPr(toolName, repo, prId) {
    let pr;
    try {
      pr = await getJson(toolName, ['repositories', workspace, repo, 'pullrequests', prId]);
    } catch (e) {
      return err(toolName, `could not load PR ${prId}: ${failureReason(e)}`);
    }
    if (pr.state !== 'OPEN') return err(toolName, `PR ${prId} is not OPEN (state=${pr.state})`);
    return null;
  }

  function ok(text) {
    return { content: [{ type: 'text', text }] };
  }

  // --- reads ---------------------------------------------------------------------------------------
  if (enabled('bitbucket_get_pr')) {
    server.tool(
      'bitbucket_get_pr',
      'Read a pull request (title, description, state, source/destination branches).',
      { repo: repoArgSchema, pr_id: idArg },
      async ({ repo: repoArg, pr_id: prId }) => {
        const target = resolveTarget('bitbucket_get_pr', repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        try {
          const pr = await getJson('bitbucket_get_pr', ['repositories', workspace, repo, 'pullrequests', prId]);
          log('bitbucket_get_pr', 'OK', `${workspace}/${repo}#${prId}`);
          return ok(JSON.stringify(pr, null, 2));
        } catch (e) {
          return err('bitbucket_get_pr', `read failed: ${failureReason(e)}`);
        }
      },
    );
  }

  if (enabled('bitbucket_get_pr_diff')) {
    server.tool(
      'bitbucket_get_pr_diff',
      "Read a pull request's diff (unified diff text).",
      { repo: repoArgSchema, pr_id: idArg },
      async ({ repo: repoArg, pr_id: prId }) => {
        const target = resolveTarget('bitbucket_get_pr_diff', repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        try {
          const r = await auth.bbFetch(['repositories', workspace, repo, 'pullrequests', prId, 'diff']);
          if (!r.ok) {
            await r.text().catch(() => '');
            throw new Error(`HTTP ${r.status}`);
          }
          const diff = await r.text();
          log('bitbucket_get_pr_diff', 'OK', `${workspace}/${repo}#${prId}`);
          return ok(diff);
        } catch (e) {
          return err('bitbucket_get_pr_diff', `read failed: ${failureReason(e)}`);
        }
      },
    );
  }

  if (enabled('bitbucket_get_pr_comments')) {
    server.tool(
      'bitbucket_get_pr_comments',
      "Read a pull request's comments.",
      { repo: repoArgSchema, pr_id: idArg },
      async ({ repo: repoArg, pr_id: prId }) => {
        const target = resolveTarget('bitbucket_get_pr_comments', repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        try {
          const data = await getJson('bitbucket_get_pr_comments', [
            'repositories', workspace, repo, 'pullrequests', prId, 'comments',
          ]);
          log('bitbucket_get_pr_comments', 'OK', `${workspace}/${repo}#${prId}`);
          return ok(JSON.stringify(data.values || data, null, 2));
        } catch (e) {
          return err('bitbucket_get_pr_comments', `read failed: ${failureReason(e)}`);
        }
      },
    );
  }

  if (enabled('bitbucket_get_pr_activity')) {
    server.tool(
      'bitbucket_get_pr_activity',
      "Read a pull request's activity / review history.",
      { repo: repoArgSchema, pr_id: idArg },
      async ({ repo: repoArg, pr_id: prId }) => {
        const target = resolveTarget('bitbucket_get_pr_activity', repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        try {
          const data = await getJson('bitbucket_get_pr_activity', [
            'repositories', workspace, repo, 'pullrequests', prId, 'activity',
          ]);
          log('bitbucket_get_pr_activity', 'OK', `${workspace}/${repo}#${prId}`);
          return ok(JSON.stringify(data.values || data, null, 2));
        } catch (e) {
          return err('bitbucket_get_pr_activity', `read failed: ${failureReason(e)}`);
        }
      },
    );
  }

  // --- writes (each re-checks the PR is OPEN) ------------------------------------------------------
  if (enabled('bitbucket_add_comment')) {
    server.tool(
      'bitbucket_add_comment',
      [
        'Reply on a pull request. Omit parent_id + inline for a top-level comment; pass parent_id to',
        'reply in a thread; pass inline { path, to } for an inline file:line comment.',
      ].join('\n'),
      {
        repo: repoArgSchema,
        pr_id: idArg,
        content: z.string(),
        parent_id: idArg.optional(),
        inline: z.object({ path: z.string(), to: z.number().optional() }).optional(),
      },
      async ({ repo: repoArg, pr_id: prId, content, parent_id: parentId, inline }) => {
        const target = resolveTarget('bitbucket_add_comment', repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        const open = await requireOpenPr('bitbucket_add_comment', repo, prId);
        if (open) return open;
        try {
          const body = { content: { raw: content } };
          if (parentId !== undefined) body.parent = { id: parentId };
          if (inline) body.inline = inline;
          const r = await auth.bbFetch(
            ['repositories', workspace, repo, 'pullrequests', prId, 'comments'],
            { method: 'POST', body },
          );
          if (!r.ok) {
            await r.text().catch(() => '');
            throw new Error(`HTTP ${r.status}`);
          }
          log('bitbucket_add_comment', 'OK', `${workspace}/${repo}#${prId}`);
          return ok('Comment posted.');
        } catch (e) {
          return err('bitbucket_add_comment', `post failed: ${failureReason(e)}`);
        }
      },
    );
  }

  if (enabled('bitbucket_resolve_comment')) {
    server.tool(
      'bitbucket_resolve_comment',
      'Resolve a pull request comment thread.',
      { repo: repoArgSchema, pr_id: idArg, comment_id: idArg },
      async ({ repo: repoArg, pr_id: prId, comment_id: commentId }) => {
        const target = resolveTarget('bitbucket_resolve_comment', repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        const open = await requireOpenPr('bitbucket_resolve_comment', repo, prId);
        if (open) return open;
        try {
          const r = await auth.bbFetch(
            ['repositories', workspace, repo, 'pullrequests', prId, 'comments', commentId, 'resolve'],
            { method: 'POST' },
          );
          if (!r.ok) {
            await r.text().catch(() => '');
            throw new Error(`HTTP ${r.status}`);
          }
          log('bitbucket_resolve_comment', 'OK', `${workspace}/${repo}#${prId} c=${commentId}`);
          return ok('Comment resolved.');
        } catch (e) {
          return err('bitbucket_resolve_comment', `resolve failed: ${failureReason(e)}`);
        }
      },
    );
  }

  if (enabled('bitbucket_set_review')) {
    server.tool(
      'bitbucket_set_review',
      'Set the review decision on a pull request: approve, request_changes, or none (retract).',
      {
        repo: repoArgSchema,
        pr_id: idArg,
        decision: z.enum(['approve', 'request_changes', 'none']),
      },
      async ({ repo: repoArg, pr_id: prId, decision }) => {
        const target = resolveTarget('bitbucket_set_review', repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        const open = await requireOpenPr('bitbucket_set_review', repo, prId);
        if (open) return open;
        const prSeg = ['repositories', workspace, repo, 'pullrequests', prId];
        try {
          if (decision === 'approve') {
            const r = await auth.bbFetch([...prSeg, 'approve'], { method: 'POST' });
            if (!r.ok) {
              await r.text().catch(() => '');
              throw new Error(`HTTP ${r.status}`);
            }
          } else if (decision === 'request_changes') {
            const r = await auth.bbFetch([...prSeg, 'request-changes'], { method: 'POST' });
            if (!r.ok) {
              await r.text().catch(() => '');
              throw new Error(`HTTP ${r.status}`);
            }
          } else {
            // none: retract both decisions; Bitbucket has no single state-clear endpoint, and a 404
            // ("not present") on either is fine.
            for (const seg of ['approve', 'request-changes']) {
              const r = await auth.bbFetch([...prSeg, seg], { method: 'DELETE' });
              if (!r.ok && r.status !== 404) {
                await r.text().catch(() => '');
                throw new Error(`HTTP ${r.status}`);
              }
            }
          }
          log('bitbucket_set_review', 'OK', `${workspace}/${repo}#${prId} ${decision}`);
          return ok(`Review decision set: ${decision}.`);
        } catch (e) {
          return err('bitbucket_set_review', `set_review failed: ${failureReason(e)}`);
        }
      },
    );
  }

  if (enabled('bitbucket_create_pr')) {
    server.tool(
      'bitbucket_create_pr',
      [
        'Open a new pull request. The destination workspace is fixed by configuration; the destination',
        'repo must be in the allow-list. For a cross-repo / fork PR, source_repository ("workspace/repo")',
        'must ALSO be in the allow-list and its workspace half must equal the configured workspace.',
      ].join('\n'),
      {
        repo: repoArgSchema,
        title: z.string(),
        source_branch: z.string(),
        destination_branch: z.string().optional(),
        description: z.string().optional(),
        source_repository: z.string().optional(),
      },
      async ({
        repo: repoArg, title, source_branch: src, destination_branch: dest,
        description, source_repository: sourceRepo,
      }) => {
        const target = resolveTarget('bitbucket_create_pr', repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        // Validate the source repository too when given (forks / cross-repo). Format: "workspace/repo".
        let sourceRepository;
        if (sourceRepo) {
          const parts = String(sourceRepo).split('/');
          if (parts.length !== 2 || parts[0] !== String(workspace) || !allowlist.includes(parts[1])) {
            return err('bitbucket_create_pr', `source_repository "${sourceRepo}" is not in the allow-list`);
          }
          sourceRepository = { full_name: `${parts[0]}/${parts[1]}` };
        }
        try {
          const body = { title, source: { branch: { name: src } } };
          if (sourceRepository) body.source.repository = sourceRepository;
          if (dest) body.destination = { branch: { name: dest } };
          if (description) body.summary = { raw: description };
          const r = await auth.bbFetch(
            ['repositories', workspace, repo, 'pullrequests'],
            { method: 'POST', body },
          );
          if (!r.ok) {
            await r.text().catch(() => '');
            throw new Error(`HTTP ${r.status}`);
          }
          const created = await r.json();
          log('bitbucket_create_pr', 'OK', `${workspace}/${repo} #${created.id}`);
          return ok(`PR created: #${created.id} ${created.links?.html?.href || ''}`.trim());
        } catch (e) {
          return err('bitbucket_create_pr', `create failed: ${failureReason(e)}`);
        }
      },
    );
  }

  // --- CI pipelines (Bitbucket Pipelines) ---------------------------------------------------------
  const uuidArg = (what) => z.string().regex(UUID_SHAPE).describe(`${what} UUID, e.g. "{3f2a…}" (braces optional)`);
  const branchArgSchema = z.string().min(1).max(255).describe('Branch name, e.g. "feature/ci-fix"');
  const pipelinesSeg = (repo) => ['repositories', workspace, repo, 'pipelines'];

  // A 403 is a missing token scope (Bitbucket rate-limits with 429, which bbFetch retries).
  async function httpFailure(r, scope) {
    await discard(r);
    if (r.status === 403) return new Error(`HTTP 403: the API token needs ${scope}`);
    return new Error(`HTTP ${r.status}`);
  }
  const READ_SCOPE = 'read:pipeline:bitbucket';
  const WRITE_SCOPE = 'write:pipeline:bitbucket (or Pipelines is off for this repository)';

  function runView(repo, p) {
    return {
      uuid: p.uuid,
      build_number: p.build_number,
      state: p.state?.name ?? null,
      result: p.state?.result?.name ?? null,
      branch: p.target?.ref_name ?? null,
      selector: p.target?.selector?.pattern ?? null,
      creator_uuid: p.creator?.uuid ?? null,
      created_on: p.created_on ?? null,
      completed_on: p.completed_on ?? null,
      duration_seconds: p.duration_in_seconds ?? null,
      url: `https://bitbucket.org/${workspace}/${repo}/pipelines/results/${p.build_number}`,
    };
  }

  if (enabled('bitbucket_list_pipelines')) {
    server.tool(
      'bitbucket_list_pipelines',
      'List recent pipeline runs of a repository, newest first. Optional branch filter.',
      { repo: repoArgSchema, branch: branchArgSchema.optional(), limit: z.number().int().min(1).max(50).optional() },
      async ({ repo: repoArg, branch, limit = 10 }) => {
        const toolName = 'bitbucket_list_pipelines';
        const target = resolveTarget(toolName, repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        if (branch !== undefined) {
          const bad = validateBranch(branch);
          if (bad) return err(toolName, bad);
        }
        try {
          const r = await auth.bbFetch(pipelinesSeg(repo), {
            query: { sort: '-created_on', pagelen: limit, 'target.ref_name': branch },
          });
          if (!r.ok) throw await httpFailure(r, READ_SCOPE);
          const data = await r.json();
          const values = Array.isArray(data.values) ? data.values : [];
          const runs = values
            .filter((p) => branch === undefined || p.target?.ref_name === branch)
            .map((p) => runView(repo, p));
          log(toolName, 'OK', `${workspace}/${repo} n=${runs.length}`);
          return ok(JSON.stringify({ runs, more: !!data.next }, null, 2));
        } catch (e) {
          return err(toolName, `read failed: ${failureReason(e)}`);
        }
      },
    );
  }

  if (enabled('bitbucket_get_pipeline')) {
    server.tool(
      'bitbucket_get_pipeline',
      'Read one pipeline run: state, result and its steps (uuid, name, state, result).',
      { repo: repoArgSchema, pipeline_uuid: uuidArg('Pipeline') },
      async ({ repo: repoArg, pipeline_uuid: pipelineUuid }) => {
        const toolName = 'bitbucket_get_pipeline';
        const target = resolveTarget(toolName, repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        const seg = [...pipelinesSeg(repo), braced(pipelineUuid)];
        try {
          const r = await auth.bbFetch(seg);
          if (!r.ok) throw await httpFailure(r, READ_SCOPE);
          const pipeline = await r.json();
          const s = await auth.bbFetch([...seg, 'steps'], { query: { pagelen: 100 } });
          if (!s.ok) throw await httpFailure(s, READ_SCOPE);
          const stepData = await s.json();
          const steps = (Array.isArray(stepData.values) ? stepData.values : []).map((step) => ({
            uuid: step.uuid,
            name: step.name ?? null,
            state: step.state?.name ?? null,
            result: step.state?.result?.name ?? null,
          }));
          log(toolName, 'OK', `${workspace}/${repo} ${braced(pipelineUuid)}`);
          return ok(JSON.stringify({ ...runView(repo, pipeline), steps, steps_truncated: !!stepData.next }, null, 2));
        } catch (e) {
          return err(toolName, `read failed: ${failureReason(e)}`);
        }
      },
    );
  }

  if (enabled('bitbucket_get_pipeline_log')) {
    server.tool(
      'bitbucket_get_pipeline_log',
      `Read the end of one step's log (default the last ${DEFAULT_TAIL_BYTES} bytes, at most ${MAX_TAIL_BYTES}).`,
      {
        repo: repoArgSchema,
        pipeline_uuid: uuidArg('Pipeline'),
        step_uuid: uuidArg('Step'),
        tail_bytes: z.number().int().min(1).max(MAX_TAIL_BYTES).optional(),
      },
      async ({ repo: repoArg, pipeline_uuid: pipelineUuid, step_uuid: stepUuid, tail_bytes: tail = DEFAULT_TAIL_BYTES }) => {
        const toolName = 'bitbucket_get_pipeline_log';
        const target = resolveTarget(toolName, repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        const timer = deadline(LOG_TIMEOUT_MS);
        // The log endpoint answers 406 to Accept: application/json; it takes */* (Atlassian community report).
        const headers = { Accept: '*/*', Range: `bytes=-${tail}` };
        try {
          let r = await auth.bbFetch(
            [...pipelinesSeg(repo), braced(pipelineUuid), 'steps', braced(stepUuid), 'log'],
            { headers, redirect: 'manual', signal: timer.signal },
          );
          if (r.status >= 300 && r.status < 400) {
            const location = r.headers?.get?.('location');
            await discard(r);
            r = await auth.fetchLogRedirect(location, { headers: { Range: headers.Range }, signal: timer.signal });
            if (!r.ok && r.status !== 416) {
              await discard(r);
              throw new Error(`log download HTTP ${r.status}`);
            }
          }
          if (r.status === 416) {
            await discard(r);
            return ok('');
          }
          if (!r.ok) throw await httpFailure(r, READ_SCOPE);
          const { text } = await readTail(r, tail, timer.signal);
          log(toolName, 'OK', `${workspace}/${repo} ${braced(pipelineUuid)}`);
          return ok(text);
        } catch (e) {
          return err(toolName, timer.signal.aborted ? 'log read timed out' : `read failed: ${failureReason(e)}`);
        } finally {
          timer.done();
        }
      },
    );
  }

  if (enabled('bitbucket_run_pipeline')) {
    server.tool(
      'bitbucket_run_pipeline',
      [
        'Start a custom pipeline on a branch. The branch\'s own bitbucket-pipelines.yml runs.',
        'Refused when the same pipeline already runs on that branch.',
      ].join('\n'),
      {
        repo: repoArgSchema,
        branch: branchArgSchema,
        pipeline: z.string().regex(/^[A-Za-z0-9_][A-Za-z0-9._-]{0,99}$/)
          .describe('Custom pipeline name from bitbucket-pipelines.yml (pipelines.custom.<name>)'),
        variables: z.record(z.string(), z.string()).optional()
          .describe('Pipeline variables, name → value (never secured)'),
      },
      async ({ repo: repoArg, branch, pipeline, variables }) => {
        const toolName = 'bitbucket_run_pipeline';
        const target = resolveTarget(toolName, repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        const refusal = validateBranch(branch)
          || pipelineAllowed(cfg.pipeline_allowlist, pipeline, 'pipeline_allowlist')
          || checkParams(variables, 'variables');
        if (refusal) return err(toolName, refusal);

        try {
          const exists = await auth.bbFetch(['repositories', workspace, repo, 'refs', 'branches', ...branch.split('/')]);
          if (exists.status === 404) {
            await discard(exists);
            return err(toolName, `branch "${branch}" not found`);
          }
          if (!exists.ok) throw await httpFailure(exists, 'read:repository:bitbucket');
          await discard(exists);
        } catch (e) {
          return err(toolName, `could not check the branch: ${failureReason(e)}`);
        }

        let active;
        try {
          const r = await auth.bbFetch(pipelinesSeg(repo), {
            query: { sort: '-created_on', pagelen: 50, 'target.ref_name': branch },
          });
          if (!r.ok) throw await httpFailure(r, READ_SCOPE);
          const data = await r.json();
          if (!Array.isArray(data?.values) || !data.values.every(isRecord)) throw new Error('unexpected answer');
          active = data.values.find((p) => mayBeDuplicate(p, branch, pipeline));
        } catch (e) {
          return err(toolName, `could not check for a running pipeline: ${failureReason(e)}`);
        }
        if (active) {
          return err(toolName, `pipeline "${pipeline}" already runs on "${branch}" (#${active.build_number}) — stop it or wait`);
        }

        try {
          const body = {
            target: {
              type: 'pipeline_ref_target',
              ref_type: 'branch',
              ref_name: branch,
              selector: { type: 'custom', pattern: pipeline },
            },
            variables: Object.entries(variables || {}).map(([key, value]) => ({ key, value, secured: false })),
          };
          const r = await auth.bbFetch(pipelinesSeg(repo), { method: 'POST', body });
          if (!r.ok) throw await httpFailure(r, WRITE_SCOPE);
          const created = await r.json();
          log(toolName, 'OK', `${workspace}/${repo} ${pipeline}@${branch} #${created.build_number}`);
          return ok(`Pipeline started: #${created.build_number} ${created.uuid} ${runView(repo, created).url}`);
        } catch (e) {
          return err(toolName, `run failed: ${failureReason(e)}`);
        }
      },
    );
  }

  if (enabled('bitbucket_stop_pipeline')) {
    server.tool(
      'bitbucket_stop_pipeline',
      'Stop a pipeline run that this agent started (creator = the configured agent account).',
      { repo: repoArgSchema, pipeline_uuid: uuidArg('Pipeline') },
      async ({ repo: repoArg, pipeline_uuid: pipelineUuid }) => {
        const toolName = 'bitbucket_stop_pipeline';
        const target = resolveTarget(toolName, repoArg);
        if (target.error) return target.error;
        const repo = target.repo;
        const agentUuid = normalizeUuid(cfg.bitbucket_account_uuid);
        if (!agentUuid) return err(toolName, 'bitbucket_account_uuid is not configured');
        const seg = [...pipelinesSeg(repo), braced(pipelineUuid)];
        let pipeline;
        try {
          const r = await auth.bbFetch(seg);
          if (!r.ok) throw await httpFailure(r, READ_SCOPE);
          pipeline = await r.json();
        } catch (e) {
          return err(toolName, `could not load the pipeline: ${failureReason(e)}`);
        }
        const creator = normalizeUuid(pipeline?.creator?.uuid);
        if (!creator || creator !== agentUuid) {
          return err(toolName, `run ${braced(pipelineUuid)} was not started by this agent`);
        }
        try {
          const r = await auth.bbFetch([...seg, 'stopPipeline'], { method: 'POST' });
          if (!r.ok) throw await httpFailure(r, WRITE_SCOPE);
          await discard(r);
          log(toolName, 'OK', `${workspace}/${repo} ${braced(pipelineUuid)}`);
          return ok(`Pipeline ${braced(pipelineUuid)} stopping.`);
        } catch (e) {
          return err(toolName, `stop failed: ${failureReason(e)}`);
        }
      },
    );
  }
}
