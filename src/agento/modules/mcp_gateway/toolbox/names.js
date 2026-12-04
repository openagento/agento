import { createHash } from 'node:crypto';

// The tool names of a connector (plan §3). The framework limit of a full name is 50 chars (A5).
export const MAX_TOOL_NAME = 50;
export const MAX_REMOTE_NAME_CHARS = 255;
const CUT = 43;                       // 43 chars, `_` and 6 hex chars make 50
const IDENTIFIER = /^(?!.*__)[a-z][a-z0-9_]{1,15}$/;

/** A connector identifier: `[a-z][a-z0-9_]{1,15}` with no `__`. It is the master switch name. */
export function isIdentifier(value) {
  return typeof value === 'string' && IDENTIFIER.test(value);
}

/**
 * Lowercase, each char outside `[a-z0-9_]` to `_`, runs of `_` to one, `_` stripped at both ends.
 * Returns '' when nothing is left.
 */
export function normalize(remoteName) {
  return remoteName.toLowerCase().replace(/[^a-z0-9_]/gu, '_').replace(/_+/g, '_').replace(/^_|_$/g, '');
}

/**
 * Why a remote name cannot be registered, or null. Counts code points, not UTF-16 units, and refuses
 * a lone surrogate (the database would not store it). Matching and hashing use the exact string.
 */
export function unsupportedNameReason(remoteName) {
  if (typeof remoteName !== 'string' || remoteName === '') return 'name';
  if (!remoteName.isWellFormed() || [...remoteName].length > MAX_REMOTE_NAME_CHARS) return 'name';
  return normalize(remoteName) === '' ? 'name' : null;
}

/**
 * `identifier__normalized`, at most 50 chars. A longer name is cut to 43 chars, trailing `_` stripped
 * (a cut must not leave `__`), then `_` and the first 6 hex chars of `sha1(remote_name)`. The caller
 * computes it once, on first discovery (a stored row keeps its name).
 */
export function deriveToolName(identifier, remoteName) {
  const full = `${identifier}__${normalize(remoteName)}`;
  if (full.length <= MAX_TOOL_NAME) return full;
  const hash = createHash('sha1').update(remoteName, 'utf8').digest('hex').slice(0, 6);
  return `${full.slice(0, CUT).replace(/_+$/, '')}_${hash}`;
}
