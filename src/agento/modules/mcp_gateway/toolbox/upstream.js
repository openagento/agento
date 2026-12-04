import { boundedFetch } from './egress.js';
import { UpstreamError } from './errors.js';
import { ContentBlockSchema } from '@modelcontextprotocol/sdk/types.js';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';

// Discovery bounds (plan §6, CODE-8, SCL-1). A sync past a bound fails and keeps the last snapshot.
export const MAX_PAGES = 20;
const MAX_OPTIONAL_GETS = 2;
export const MAX_TOOLS = 500;
export const MAX_PAYLOAD_BYTES = 8 * 1024 * 1024;
export const DISCOVERY_TIMEOUT_MS = 30_000;
export { UpstreamError };

const HEADER_NAME = /^[a-z0-9-]{1,64}$/;
// Names the transport owns, or that would carry another identity. `authorization` is allowed only as
// the bearer token (plan §6).
const RESERVED = new Set(['mcp-session-id', 'mcp-protocol-version', 'host', 'content-length', 'cookie',
  'transfer-encoding', 'connection']);

// A header value is printable ASCII only (0x20-0x7E): its UTF-8 bytes, its Latin-1 bytes and the bytes
// fetch sends are then the same bytes, so no encoding of an echo can differ from what was sent. Spaces
// at the ends are allowed here; fetch strips them, and `trimSpaces` does the same (never `.trim()`,
// which would also strip U+00A0 and other Unicode blanks that fetch keeps).
const TRANSMITTABLE = /^[\x20-\x7e]*$/;
const trimSpaces = (v) => v.replace(/^ +| +$/g, '');
const isPlainObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

function checkHeaders(headers, authType) {
  if (!isPlainObject(headers)) throw new UpstreamError('connector_config_invalid');
  const out = {};
  for (const [rawName, value] of Object.entries(headers)) {
    const name = rawName.toLowerCase();
    if (!HEADER_NAME.test(name) || typeof value !== 'string' || !TRANSMITTABLE.test(value)) {
      throw new UpstreamError('connector_config_invalid');
    }
    if (RESERVED.has(name) || name.startsWith('proxy-') || (name === 'authorization' && authType !== 'bearer')) {
      throw new UpstreamError('connector_config_invalid');
    }
    if (Object.hasOwn(out, name)) throw new UpstreamError('connector_config_invalid');
    // Fetch strips the blanks around a value before it sends it, so the stored value is the sent one:
    // every secret check (blank, echo, forms) runs on what the server receives (SEC-1).
    out[name] = trimSpaces(value);
  }
  return out;
}

/**
 * The request headers of a connector row, and its secret values for the echo check. The only place
 * `secret_headers` is decrypted (SEC-1). A header is public or secret, never both. `decrypt` is the
 * toolbox's decryptor, given by the caller (a module file never imports the framework toolbox by a
 * relative path); with none, a secret cannot be read and the sync fails closed.
 */
export function connectorHeaders(row, decrypt) {
  const pub = checkHeaders(row.public_headers ?? {}, row.auth_type);
  let secret = {};
  if (row.secret_headers) {
    try {
      if (typeof decrypt !== 'function') throw new Error('no key');
      secret = checkHeaders(JSON.parse(decrypt(row.secret_headers)), row.auth_type);
    } catch (err) {
      throw err instanceof UpstreamError ? err : new UpstreamError('connector_secret_unreadable');
    }
  }
  const bad = () => new UpstreamError('connector_config_invalid');
  if (Object.keys(secret).some((n) => Object.hasOwn(pub, n))) throw bad();
  // A secret is never empty: an empty one would send no credential and could read an anonymous list.
  if (Object.values(secret).some((v) => v === '')) throw bad();
  const count = Object.keys(secret).length;
  if (row.auth_type === 'none' && count > 0) throw bad();
  if (row.auth_type === 'headers' && count === 0) throw bad();
  if (row.auth_type === 'bearer'
      && (count !== 1 || !Object.hasOwn(secret, 'authorization') || !/^Bearer \S+$/i.test(secret.authorization))) throw bad();
  return { headers: { ...pub, ...secret }, secrets: secretForms(secret) };
}

/** Every form a header secret can take in an echo: the value, its token part, and base64 of both. */
function secretForms(secret) {
  const forms = new Set();
  for (const value of Object.values(secret)) {
    const parts = [value];
    if (/^Bearer /i.test(value)) parts.push(trimSpaces(value.slice(7)));
    for (const part of parts) {
      if (!part) continue;
      forms.add(part);
      forms.add(Buffer.from(part, 'utf8').toString('base64'));
    }
  }
  return [...forms];
}

/** The first secret form found anywhere in a decoded payload (keys and values), or false. */
export function containsSecret(payload, secrets) {
  if (!secrets.length) return false;
  const hit = (text) => secrets.some((s) => text.includes(s));
  const stack = [payload];
  while (stack.length) {
    const value = stack.pop();
    if (typeof value === 'string') {
      if (hit(value)) return true;
    } else if (value === null || typeof value !== 'object') {
      if (hit(String(value))) return true;   // a number, a boolean or null echoes a digits-only secret by its text
    } else if (value && typeof value === 'object') {
      for (const [key, item] of Object.entries(value)) {
        if (hit(key)) return true;
        stack.push(item);
      }
    }
  }
  return false;
}

const MARKER = '[redacted]';
const escapeRe = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const patterns = new WeakMap();

/** One alternation of the secret forms, longest first: a secret that holds another is masked whole (cached per list). */
function patternOf(secrets) {
  let re = patterns.get(secrets);
  if (!re) {
    const forms = [...new Set(secrets.filter(Boolean))].sort((a, b) => b.length - a.length);
    re = forms.length ? new RegExp(forms.map(escapeRe).join('|'), 'g') : null;
    patterns.set(secrets, re);
  }
  return re;
}

/**
 * `text` with every secret form replaced, in ONE pass over the original text: a marker is never searched
 * again, so a secret that matches part of the marker cannot change it (CODE-8).
 */
export function redact(text, secrets) {
  const re = patternOf(secrets);
  return re ? text.replace(re, () => MARKER) : text;
}

const MAX_REDACT_DEPTH = 64;
/**
 * A copy of a decoded payload with every secret form removed from every string, key and value. A value
 * nested deeper than the bound is replaced whole, so no depth can hide a secret (SEC-1). Own keys only.
 */
export function redactDeep(value, secrets, depth = 0) {
  if (typeof value === 'string') return redact(value, secrets);
  // A scalar is checked by its text: the number 123456 echoes a secret `1234`. A hit replaces the whole scalar.
  if (value === null || typeof value !== 'object') {
    return value !== undefined && typeof value !== 'function' && redact(String(value), secrets) !== String(value) ? MARKER : value;
  }
  if (depth >= MAX_REDACT_DEPTH) return '[redacted]';
  if (Array.isArray(value)) return value.map((item) => redactDeep(item, secrets, depth + 1));
  const out = {};
  for (const [key, item] of Object.entries(value)) {
    Object.defineProperty(out, redact(key, secrets), {
      value: redactDeep(item, secrets, depth + 1), enumerable: true, writable: true, configurable: true,
    });
  }
  return out;
}

// A content block is rebuilt from an ALLOW-LIST of fields per type (SEC-1). Each field has a kind:
//   text   a string the agent reads: redacted in place (it stays a string)
//   exact  a string that must stay as sent (a discriminator, a MIME type, base64): never rewritten
//   number a number (`size`): never rewritten
// A field not listed is dropped (annotations, _meta, icons). A field of the wrong type is dropped when optional.
// When a required field, or any `exact` field, matches a secret form, or the type is unknown, the WHOLE block is
// replaced with the local block: the result then stays valid against the MCP `CallToolResult` schema.
const LOCAL_BLOCK = () => ({ type: 'text', text: MARKER });
const BLOCKS = {
  text: { text: ['text', true] },
  image: { data: ['exact', true], mimeType: ['exact', true] },
  audio: { data: ['exact', true], mimeType: ['exact', true] },
  resource_link: {
    uri: ['text', true], name: ['text', true], title: ['text', false], description: ['text', false],
    mimeType: ['exact', false], size: ['number', false],
  },
};
const RESOURCE = { uri: ['text', true], mimeType: ['exact', false], text: ['text', false], blob: ['exact', false] };

const plain = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

/** One object by its field list, or `null` when it cannot stay valid. */
function pick(source, fields, secrets) {
  const hit = (text) => containsSecret(text, secrets);
  const out = {};
  for (const [name, [kind, required]] of Object.entries(fields)) {
    const value = Object.hasOwn(source, name) ? source[name] : undefined;
    const ok = kind === 'number' ? typeof value === 'number' && Number.isFinite(value) : typeof value === 'string';
    if (!ok) { if (required) return null; continue; }
    if (kind === 'text') out[name] = redact(value, secrets);
    else if (hit(String(value))) { if (required) return null; }   // never rewritten: omitted, or the block goes
    else out[name] = value;
  }
  return out;
}

/** One upstream content block as the agent gets it, or the local block. The rebuilt block must pass the SDK schema. */
function redactBlock(block, secrets) {
  const rebuilt = rebuildBlock(block, secrets);
  return ContentBlockSchema.safeParse(rebuilt).success ? rebuilt : LOCAL_BLOCK();   // e.g. base64 that does not decode
}

function rebuildBlock(block, secrets) {
  if (!plain(block) || typeof block.type !== 'string' || containsSecret(block.type, secrets)) return LOCAL_BLOCK();
  if (block.type === 'resource') {
    if (!plain(block.resource)) return LOCAL_BLOCK();
    const inner = pick(block.resource, RESOURCE, secrets);
    // Exactly one of `text` and `blob`: a block that lost its body, or has both, is not a valid resource.
    if (!inner || (inner.text === undefined) === (inner.blob === undefined)) return LOCAL_BLOCK();
    return { type: 'resource', resource: inner };
  }
  const fields = Object.hasOwn(BLOCKS, block.type) ? BLOCKS[block.type] : null;   // own keys only: `constructor` is no type
  const picked = fields ? pick(block, fields, secrets) : null;
  return picked ? { type: block.type, ...picked } : LOCAL_BLOCK();
}

/**
 * The result of a remote `tools/call` as the agent gets it (SEC-1): the envelope is OURS (fixed field names, a
 * boolean `isError`) and only the upstream payload (`content`, `structuredContent`) is redacted. A secret such as
 * `true` or `content` then never changes the shape.
 */
export function safeResult(result, secrets) {
  // The envelope is checked first and refused whole: a wrong shape is a protocol error, never a silent drop.
  if (!plain(result)
      || (result.content !== undefined && !Array.isArray(result.content))
      || (result.isError !== undefined && typeof result.isError !== 'boolean')
      || (result.structuredContent !== undefined && !plain(result.structuredContent))) {
    throw new UpstreamError('connector_protocol_error');
  }
  const out = { content: (result.content ?? []).map((block) => redactBlock(block, secrets)) };
  // JSON stays JSON: a secret scalar becomes the marker string.
  if (result.structuredContent !== undefined) out.structuredContent = redactDeep(result.structuredContent, secrets);
  if (result.isError === true) out.isError = true;
  return out;
}

/** A transport or protocol failure as a code. 3xx: a redirect is refused, so a secret stays on its origin. */
export function classifyError(err) {
  if (err instanceof UpstreamError) return err.code;
  const status = Number.isInteger(err?.code) ? err.code : null;
  if (status === 401 || status === 403) return 'connector_auth_failed';
  if (status === 429) return 'connector_rate_limited';
  if (status !== null && status >= 300 && status < 400) return 'connector_redirect_refused';
  if (status !== null && status >= 500) return 'connector_unavailable';
  if (err?.name === 'AbortError' || err?.name === 'TimeoutError' || err?.code === -32001) return 'connector_unavailable';
  if (err?.cause || err instanceof TypeError || err?.code === 'ECONNREFUSED') return 'connector_unavailable';
  return 'connector_protocol_error';
}

/**
 * Initialize, then read every `tools/list` page. `budget` is the byte budget of the whole sync: a retry
 * passes the same object, so two attempts never read more than the bound together. Returns `{ tools, serverInfo, protocolVersion }`.
 * Bounds: pages, tools and payload bytes (counted on the wire while the body streams). `fetchImpl` is the seam for the
 * egress guard; a 3xx is never followed. Throws `UpstreamError` with a code.
 */
export async function listUpstreamTools(url, headers, {
  fetchImpl, timeoutMs = DISCOVERY_TIMEOUT_MS, budget = { used: 0, exceeded: false },
} = {}) {
  // No default fetch: an unguarded request must never be one forgotten argument away (plan §6).
  if (typeof fetchImpl !== 'function') throw new UpstreamError('connector_config_invalid');
  const signal = AbortSignal.timeout(timeoutMs);
  let target;
  try { target = new URL(url); } catch { throw new UpstreamError('connector_config_invalid'); }
  if (target.protocol !== 'http:' && target.protocol !== 'https:') throw new UpstreamError('connector_config_invalid');
  const bounded = boundedFetch(fetchImpl, () => budget, MAX_PAYLOAD_BYTES);
  // The optional SSE GET runs in the background and the SDK reports its failure only through `onerror`.
  // Keep each PENDING GET's response promise (removed when it settles), so a refused redirect or an
  // over-budget answer on it fails the discovery too. The SDK's own reconnect is switched off and the
  // number of GETs is capped, so nothing here grows with what the upstream does (CODE-8).
  const gets = new Set();
  let getCount = 0;
  const transport = new StreamableHTTPClientTransport(target, {
    requestInit: { headers, redirect: 'manual', signal },
    reconnectionOptions: { maxRetries: 0, initialReconnectionDelay: 1000, maxReconnectionDelay: 1000, reconnectionDelayGrowFactor: 1 },
    // The SDK sets `redirect` and our signal on its POSTs only. Force both here, for EVERY request it
    // issues (also the optional GET): the discovery deadline joins the SDK's own signal.
    fetch: (input, init) => {
      const isGet = String(init?.method ?? 'GET').toUpperCase() === 'GET';
      if (isGet && ++getCount > MAX_OPTIONAL_GETS) {
        budget.exceeded = true;
        return Promise.reject(new UpstreamError('connector_bound_exceeded'));
      }
      const joined = init?.signal ? AbortSignal.any([init.signal, signal]) : signal;
      const pending = bounded(input, { ...init, redirect: 'manual', signal: joined });
      if (isGet) {
        const tracked = pending.then(() => {}, (err) => { if (err?.code === 'connector_redirect_refused') budget.redirected = true; })
          .finally(() => gets.delete(tracked));
        gets.add(tracked);
      }
      return pending;
    },
  });
  const client = new Client({ name: 'agento-gateway', version: '1.0.0' });
  try {
    await client.connect(transport, { signal });
    const tools = [];
    let cursor;
    for (let page = 0; ; page++) {
      if (page >= MAX_PAGES) throw new UpstreamError('connector_bound_exceeded');
      const result = await client.listTools(cursor ? { cursor } : {}, { signal });
      if (!Array.isArray(result.tools)) throw new UpstreamError('connector_protocol_error');
      // Count before appending: an oversized page is never copied into the list.
      if (tools.length + result.tools.length > MAX_TOOLS) throw new UpstreamError('connector_bound_exceeded');
      for (const tool of result.tools) tools.push(tool);
      cursor = result.nextCursor;
      if (!cursor) break;
    }
    await Promise.all([...gets]);
    if (budget.exceeded) throw new UpstreamError('connector_bound_exceeded');
    if (budget.redirected) throw new UpstreamError('connector_redirect_refused');
    const info = client.getServerVersion();
    return {
      tools,
      serverInfo: info ? { name: String(info.name ?? '').slice(0, 100), version: String(info.version ?? '').slice(0, 50) } : null,
      protocolVersion: transport.protocolVersion ?? null,
    };
  } catch (err) {
    // The SDK may wrap a body error: the budget flag is the truth.
    throw new UpstreamError(budget.exceeded ? 'connector_bound_exceeded'
      : budget.redirected ? 'connector_redirect_refused' : classifyError(err));
  } finally {
    await client.close().catch(() => {});
  }
}
