import dns from 'node:dns';
import net from 'node:net';
import os from 'node:os';
import { Agent, fetch as undiciFetch } from 'undici';
import { UpstreamError } from './errors.js';

// The only door from the toolbox to a remote MCP server (plan §6, S10). One policy, fail closed (SEC-9):
// the URL is checked before a request, every DNS answer is checked at connect time, a 3xx is never
// followed, and a response body is cut while it streams. A connector secret leaves the toolbox only
// through a `fetch` from `createEgress`.

// ---- addresses -------------------------------------------------------------------------------

/** `{ family, bytes }` for an IPv4 or IPv6 literal, or null. A zone id (`%eth0`) is refused. */
export function parseIp(text) {
  if (typeof text !== 'string' || text.includes('%')) return null;
  if (net.isIPv4(text)) return { family: 4, bytes: text.split('.').map(Number) };
  if (!net.isIPv6(text)) return null;
  let head = text;
  let tail = [];
  const dotted = /(\d+\.\d+\.\d+\.\d+)$/.exec(text);
  if (dotted) {
    const v4 = dotted[1].split('.').map(Number);
    head = `${text.slice(0, -dotted[1].length)}${((v4[0] << 8) | v4[1]).toString(16)}:${((v4[2] << 8) | v4[3]).toString(16)}`;
  }
  const halves = head.split('::');
  const groups = (part) => (part === '' ? [] : part.split(':'));
  const left = groups(halves[0]);
  if (halves.length === 2) tail = groups(halves[1]);
  const fill = halves.length === 2 ? 8 - left.length - tail.length : 0;
  const all = [...left, ...Array(Math.max(fill, 0)).fill('0'), ...tail];
  if (all.length !== 8) return null;
  const bytes = [];
  for (const g of all) {
    const n = parseInt(g, 16);
    if (!/^[0-9a-f]{1,4}$/i.test(g) || Number.isNaN(n)) return null;
    bytes.push(n >> 8, n & 0xff);
  }
  return { family: 6, bytes };
}

const hasPrefix = (bytes, prefix, bits) => {
  for (let i = 0; i < bits; i++) {
    const bit = (b) => (b[i >> 3] >> (7 - (i & 7))) & 1;
    if (bit(bytes) !== bit(prefix)) return false;
  }
  return true;
};
const v4Cidr = (a, b, c, d, bits) => ({ family: 4, bytes: [a, b, c, d], bits });
const v6Cidr = (hex, bits) => ({ family: 6, bytes: parseIp(hex).bytes, bits });
const inCidr = (ip, cidr) => ip.family === cidr.family && hasPrefix(ip.bytes, cidr.bytes, cidr.bits);
const inAny = (ip, list) => list.some((c) => inCidr(ip, c));

// Private blocks an operator may allow-list (they are default-denied, not protected).
const PRIVATE_V4 = [v4Cidr(10, 0, 0, 0, 8), v4Cidr(172, 16, 0, 0, 12), v4Cidr(192, 168, 0, 0, 16),
  v4Cidr(100, 64, 0, 0, 10), v4Cidr(127, 0, 0, 0, 8), v4Cidr(169, 254, 0, 0, 16)];
// Special-use blocks that no allow-list can open.
const DENIED_V4 = [v4Cidr(0, 0, 0, 0, 8), v4Cidr(192, 0, 0, 0, 24), v4Cidr(192, 0, 2, 0, 24), v4Cidr(192, 88, 99, 0, 24),
  v4Cidr(198, 18, 0, 0, 15), v4Cidr(198, 51, 100, 0, 24), v4Cidr(203, 0, 113, 0, 24), v4Cidr(224, 0, 0, 0, 4),
  v4Cidr(240, 0, 0, 0, 4)];
const PRIVATE_V6 = [v6Cidr('fc00::', 7), v6Cidr('fe80::', 10), v6Cidr('::1', 128)];
const DENIED_V6 = [v6Cidr('::', 128), v6Cidr('64:ff9b:1::', 48), v6Cidr('100::', 64), v6Cidr('2001::', 23),
  v6Cidr('2001:db8::', 32), v6Cidr('3fff::', 20), v6Cidr('5f00::', 16), v6Cidr('fec0::', 10), v6Cidr('ff00::', 8)];
const MAPPED = v6Cidr('::ffff:0:0', 96);
const NAT64 = v6Cidr('64:ff9b::', 96);
const SIX_TO_FOUR = v6Cidr('2002::', 16);
const GLOBAL_V6 = v6Cidr('2000::', 3);

/** The IPv4 an IPv6 address carries (mapped, NAT64, 6to4), or null. */
function embeddedV4(ip) {
  if (ip.family !== 6) return null;
  if (inCidr(ip, MAPPED) || inCidr(ip, NAT64)) return { family: 4, bytes: ip.bytes.slice(12) };
  if (inCidr(ip, SIX_TO_FOUR)) return { family: 4, bytes: ip.bytes.slice(2, 6) };
  return null;
}

/** `public`, `private` (an allow-list may open it) or `denied` (nothing opens it). Fail closed. */
export function classify(ip) {
  const inner = embeddedV4(ip);
  if (inner) return classify(inner);     // a private v4 form stays `private`: only an IPv6 allow-list entry opens it
  if (ip.family === 4) {
    if (inAny(ip, DENIED_V4)) return 'denied';
    return inAny(ip, PRIVATE_V4) ? 'private' : 'public';
  }
  if (inAny(ip, DENIED_V6)) return 'denied';
  if (inAny(ip, PRIVATE_V6)) return 'private';
  return inCidr(ip, GLOBAL_V6) ? 'public' : 'denied';
}

// ---- policy ----------------------------------------------------------------------------------

const METADATA_IPS = [v4Cidr(169, 254, 169, 254, 32), v6Cidr('fd00:ec2::254', 128)];
const DENIED_NAMES = new Set(['metadata.google.internal', 'db', 'mysql', 'web', 'toolbox', 'cron', 'artifacts', 'proxy']);
const DENIED_NAME_PATTERNS = [/^runner-[a-z0-9-]*$/];

/** The canonical host of a URL: lowercase, no brackets, no trailing dot (WHATWG already folds IPv4 forms and IDN). */
function canonicalHost(url) {
  return url.hostname.replace(/^\[|\]$/g, '').replace(/\.+$/, '').toLowerCase();
}

/** The CIDRs of the toolbox's own interfaces: the compose networks and loopback, always denied by IP. */
function ownCidrs(interfaces) {
  const out = [];
  for (const entries of Object.values(interfaces ?? {})) {
    for (const entry of entries ?? []) {
      const ip = parseIp(String(entry.address ?? '').split('%')[0]);
      const bits = Number(String(entry.cidr ?? '').split('/')[1]);
      if (ip && Number.isInteger(bits)) out.push({ family: ip.family, bytes: ip.bytes, bits });
    }
  }
  return out;
}

/**
 * The allow-list text: one CIDR, IP or host per line, `#` starts a comment. A line that does not parse
 * is an error (fail closed: a typo never silently widens or narrows the list).
 */
export function parseAllowList(text) {
  const cidrs = [];
  const hosts = new Set();
  for (const raw of String(text ?? '').split('\n')) {
    const line = raw.replace(/#.*$/, '').trim().toLowerCase();
    if (!line) continue;
    const [addr, bitsText, extra] = line.split('/');
    const ip = parseIp(addr);
    if (ip && extra === undefined) {
      const max = ip.family === 4 ? 32 : 128;
      const bits = bitsText === undefined ? max : Number(bitsText);
      if (!/^\d{1,3}$/.test(bitsText ?? '0') || bits > max) throw new UpstreamError('connector_config_invalid');
      cidrs.push({ family: ip.family, bytes: ip.bytes, bits });
    } else if (bitsText === undefined && /^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$/.test(line)) {
      hosts.add(line.replace(/\.+$/, ''));
    } else {
      throw new UpstreamError('connector_config_invalid');
    }
  }
  return { cidrs, hosts };
}

export function createPolicy({ allowedPrivateHosts, interfaces = os.networkInterfaces() } = {}) {
  if (typeof allowedPrivateHosts !== 'string') throw new UpstreamError('connector_config_invalid');
  return { allow: parseAllowList(allowedPrivateHosts), own: ownCidrs(interfaces) };
}

function isProtected(policy, ip) {
  const inner = embeddedV4(ip);
  return [ip, ...(inner ? [inner] : [])].some((x) => inAny(x, policy.own) || METADATA_IPS.some((m) => inCidr(x, m)));
}

/** Null when the address may be used for `host`, else the reason. */
export function checkAddress(policy, address, host) {
  const ip = parseIp(address);
  if (!ip) return 'unparseable';
  if (isProtected(policy, ip)) return 'protected';          // before the allow-list: it only widens private blocks
  const cls = classify(ip);
  if (cls === 'public') return null;
  if (cls === 'denied') return 'denied';
  const allowed = inAny(ip, policy.allow.cidrs) || (host !== undefined && policy.allow.hosts.has(host));
  return allowed ? null : 'private';
}

function deniedName(host) {
  return DENIED_NAMES.has(host) || DENIED_NAME_PATTERNS.some((p) => p.test(host));
}

/** A lookup failure that came from the policy (so the caller can tell it from a network error). */
export class EgressDenied extends Error {
  constructor(reason) {
    super(`egress denied: ${reason}`);
    this.name = 'EgressDenied';
  }
}

/**
 * Check a URL before any request. Throws `UpstreamError`: `connector_config_invalid` (not a URL, a
 * userinfo, no host), `connector_egress_denied` (scheme, name, literal IP).
 * `http:` is allowed only for an allow-listed host and only when the connector sends no credential.
 */
export function checkUrl(policy, rawUrl, { hasCredential } = {}) {
  // Fail closed: a missing or non-boolean classification is never read as "no credential" (SEC-9).
  if (typeof hasCredential !== 'boolean') throw new UpstreamError('connector_config_invalid');
  let url;
  try { url = new URL(String(rawUrl)); } catch { throw new UpstreamError('connector_config_invalid'); }
  if (url.username || url.password) throw new UpstreamError('connector_config_invalid');
  const denied = () => new UpstreamError('connector_egress_denied');
  if (url.protocol !== 'https:' && url.protocol !== 'http:') throw denied();
  const host = canonicalHost(url);
  if (!host) throw new UpstreamError('connector_config_invalid');
  if (deniedName(host)) throw denied();
  const literal = parseIp(host);
  if (literal && checkAddress(policy, host, host) !== null) throw denied();
  if (url.protocol === 'http:') {
    const listed = literal ? inAny(literal, policy.allow.cidrs) : policy.allow.hosts.has(host);
    if (!listed || hasCredential) throw denied();
  }
  return { host, literal: literal !== null };
}

/** The `lookup` of the connection: every answer is checked, one bad answer refuses all (rebinding). */
export function guardedLookup(policy, lookup = dns.lookup) {
  return (hostname, options, callback) => {
    const cb = typeof options === 'function' ? options : callback;
    const wantAll = typeof options === 'object' && options?.all === true;
    lookup(hostname, { all: true, verbatim: true }, (err, answers) => {
      if (err) return cb(err);
      const list = Array.isArray(answers) ? answers : [];
      if (!list.length) return cb(new EgressDenied('no address'));
      const host = String(hostname).replace(/\.+$/, '').toLowerCase();
      for (const answer of list) {
        const reason = checkAddress(policy, answer?.address, host);
        if (reason) return cb(new EgressDenied(reason));
      }
      return wantAll ? cb(null, list) : cb(null, list[0].address, list[0].family);
    });
  };
}

// ---- bounded body -----------------------------------------------------------------------------

/** Any 3xx is refused: a credential must never leave its origin. Throws `connector_redirect_refused`. */
export function refuseRedirect(response) {
  if (response.status >= 300 && response.status < 400) {
    response.body?.cancel().catch(() => {});
    throw new UpstreamError('connector_redirect_refused');
  }
  return response;
}

/**
 * `fetchImpl` with the body bounded as it streams (CODE-8): a Content-Length over what is left is
 * refused at once, and a body without one is cut when the running total passes `limit`. Nothing past
 * the bound is ever buffered. `resolveBudget()` gives the `{ used, exceeded }` counter of this request:
 * one shared object counts a whole discovery, a per-call object counts one tool result.
 */
export function boundedFetch(fetchImpl, resolveBudget, limit) {
  return async (input, init) => {
    const budget = resolveBudget();
    const response = await fetchImpl(input, init);
    // Any 3xx is refused here, for the POSTs and for the optional SSE GET alike. The flag lets the
    // caller see it when the SDK swallows the error of a background request.
    try { refuseRedirect(response); } catch (err) { budget.redirected = true; await response.body?.cancel().catch(() => {}); throw err; }
    if (response.status === 429) budget.retryAfter = /^\d{1,6}$/.test(response.headers.get('retry-after') ?? '') ? response.headers.get('retry-after') : null;
    if (!response.body) return response;
    const declared = Number(response.headers.get('content-length'));
    if (Number.isFinite(declared) && declared > limit - budget.used) {
      budget.exceeded = true;
      await response.body.cancel().catch(() => {});
      throw new UpstreamError('connector_bound_exceeded');
    }
    const counter = new TransformStream({
      transform(chunk, controller) {
        budget.used += chunk.byteLength;
        if (budget.used > limit) {
          budget.exceeded = true;
          controller.error(new UpstreamError('connector_bound_exceeded'));
          return;
        }
        controller.enqueue(chunk);
      },
    });
    return new Response(response.body.pipeThrough(counter), {
      status: response.status, statusText: response.statusText, headers: response.headers,
    });
  };
}

// ---- the egress fetch -------------------------------------------------------------------------

const MAX_CAUSE_DEPTH = 6;
const causedByPolicy = (err) => {
  for (let e = err, i = 0; e && i < MAX_CAUSE_DEPTH; e = e.cause, i++) if (e instanceof EgressDenied) return true;
  return false;
};

/**
 * The one `fetch` for a connector. `hasCredential`: the connector sends a secret or a non-public header.
 * Returns `{ fetch, close }`; `close()`
 * ends the pooled sockets of this egress, so a caller closes it with the client it serves.
 *
 * Test seams: `lookup` (a DNS replacement), `interfaces` (the own-interface list).
 */
export function createEgress({
  allowedPrivateHosts, hasCredential, connectTimeoutMs = 10_000, interfaces, lookup,
} = {}) {
  // Every security input is required and checked before any socket or Agent exists. There is NO default
  // for any of them: omission is a refusal, never a permissive value (SEC-9).
  if (typeof hasCredential !== 'boolean') throw new UpstreamError('connector_config_invalid');
  if (typeof allowedPrivateHosts !== 'string') throw new UpstreamError('connector_config_invalid');
  const policy = createPolicy({ allowedPrivateHosts, ...(interfaces === undefined ? {} : { interfaces }) });
  const agent = new Agent({
    connect: { lookup: guardedLookup(policy, lookup), timeout: connectTimeoutMs },
    connections: 10, keepAliveTimeout: 4_000,
  });
  const raw = async (input, init = {}) => {
    checkUrl(policy, input instanceof Request ? input.url : input, { hasCredential });
    try {
      return refuseRedirect(await undiciFetch(input, { ...init, dispatcher: agent, redirect: 'manual' }));
    } catch (err) {
      throw causedByPolicy(err) ? new UpstreamError('connector_egress_denied') : err;
    }
  };
  // This fetch only forwards: byte accounting belongs to the one `boundedFetch` the caller wraps around
  // it, so a byte is never charged twice.
  return {
    policy,
    fetch: raw,
    close: () => agent.close().catch(() => {}),
  };
}
