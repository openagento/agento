import { createHash } from 'node:crypto';
import { unsupportedNameReason } from './names.js';

// What a discovered tool may carry (plan §5, §6). A tool outside these rules is not registered, so no
// schema is silently weakened.
export const WORST_CASE_LABELS = ['private-data', 'untrusted-content', 'external-communication', 'stub-in-test'];
const MAX_DESCRIPTION_BYTES = 16 * 1024;
const MAX_SCHEMA_BYTES = 64 * 1024;
const MAX_TITLE_CHARS = 255;
const MAX_DEPTH = 16;
const TYPES = new Set(['string', 'number', 'integer', 'boolean', 'object', 'array', 'null']);
const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const isCount = (v) => Number.isInteger(v) && v >= 0;

// keyword -> does the value have the right shape. `properties`, `items` and `additionalProperties` hold
// schemas and are walked in `schemaProblem`.
const SHAPE = {
  type: (v) => (typeof v === 'string' ? TYPES.has(v) : Array.isArray(v) && v.length > 0 && v.every((t) => TYPES.has(t))),
  enum: (v) => Array.isArray(v) && v.length > 0,
  const: () => true,
  description: (v) => typeof v === 'string',
  title: (v) => typeof v === 'string',
  default: () => true,
  properties: isObject,
  required: (v) => Array.isArray(v) && v.every((x) => typeof x === 'string'),
  additionalProperties: (v) => typeof v === 'boolean' || isObject(v),
  items: isObject,
  minimum: Number.isFinite,
  maximum: Number.isFinite,
  minLength: isCount,
  maxLength: isCount,
  minItems: isCount,
  maxItems: isCount,
};

/**
 * The first keyword of `schema` that the registered schema cannot keep, or null. The allow-list is
 * applied at every nesting level, with a depth bound. `$schema` is an annotation that SDK servers put
 * on the root, so the root alone may carry it.
 */
export function schemaProblem(schema, depth = 0, root = true) {
  if (!isObject(schema)) return 'schema';
  if (depth > MAX_DEPTH) return 'depth';
  for (const [key, value] of Object.entries(schema)) {
    if (key === '$schema' && root && typeof value === 'string') continue;
    // Own keys only: `constructor`, `__proto__` and `hasOwnProperty` are not on the allow-list.
    if (!Object.hasOwn(SHAPE, key) || !SHAPE[key](value)) return key;
    if (key === 'properties') {
      for (const sub of Object.values(value)) {
        const problem = schemaProblem(sub, depth + 1, false);
        if (problem) return problem;
      }
    } else if (key === 'items' || (key === 'additionalProperties' && isObject(value))) {
      const problem = schemaProblem(value, depth + 1, false);
      if (problem) return problem;
    }
  }
  return null;
}

/** An input schema the registry can build a strict zod object from: an object root that adds no free keys. */
export function inputSchemaProblem(schema) {
  const problem = schemaProblem(schema);
  if (problem) return problem;
  if (schema.type !== 'object') return 'type';
  // A root that is open (`true` or a schema) is no strict object (plan §6); absent or `false` is strict.
  if (schema.additionalProperties !== undefined && schema.additionalProperties !== false) return 'additionalProperties';
  return null;
}

/**
 * The schema the converter must see: the root is a CLOSED object. Discovery accepts only an absent or `false`
 * root `additionalProperties` (above), and an absent one means closed, so the registered tool refuses a free
 * root key. Discovery, registration and dispatch all convert this one form (SEC-9).
 */
export const closedRoot = (schema) => ({ ...schema, additionalProperties: false });

/** Stable JSON: object keys sorted, so equal definitions hash equal whatever order a server sends. */
export function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (isObject(value)) {
    return `{${Object.keys(value).sort().map((k) => `${JSON.stringify(k)}:${canonical(value[k])}`).join(',')}}`;
  }
  return JSON.stringify(value) ?? 'null';
}

/** The contract of a tool (plan §4): description, title and input schema. `annotations` are not in it. */
export function contractHash({ description, title, inputSchema }) {
  return createHash('sha1').update(canonical({ description, title, inputSchema }), 'utf8').digest('hex');
}

/**
 * One upstream tool as a registrable definition, or `{ remoteName, reason }` with why it is not.
 * Reasons: `name`, `size`, `description`, `title`, `schema`, or the keyword of the schema.
 * `convert` is the toolbox's schema converter (given by the caller: a module never imports it by path). A
 * schema it refuses is `schema`: the registered tool must be exactly what the converter can enforce.
 */
export function describeTool(raw, convert) {
  if (typeof convert !== 'function') return { remoteName: typeof raw?.name === 'string' ? raw.name : '', reason: 'converter' };
  if (!isObject(raw)) return { remoteName: '', reason: 'name' };
  const remoteName = raw.name;
  const nameReason = unsupportedNameReason(remoteName);
  if (nameReason) return { remoteName: typeof remoteName === 'string' ? remoteName : '', reason: nameReason };
  const fail = (reason) => ({ remoteName, reason });
  const description = raw.description ?? '';
  if (typeof description !== 'string' || Buffer.byteLength(description, 'utf8') > MAX_DESCRIPTION_BYTES
      || !description.isWellFormed()) return fail('description');
  const title = raw.title ?? raw.annotations?.title ?? null;
  if (title !== null && (typeof title !== 'string' || !title.isWellFormed() || [...title].length > MAX_TITLE_CHARS)) {
    return fail('title');
  }
  const inputSchema = raw.inputSchema;
  const problem = inputSchemaProblem(inputSchema);
  if (problem) return fail(problem);
  if (Buffer.byteLength(JSON.stringify(inputSchema), 'utf8') > MAX_SCHEMA_BYTES) return fail('size');
  try { convert(inputSchema); } catch { return fail('schema'); }
  const outputSchema = raw.outputSchema ?? null;
  if (outputSchema !== null && (!isObject(outputSchema)
      || Buffer.byteLength(JSON.stringify(outputSchema), 'utf8') > MAX_SCHEMA_BYTES)) return fail('size');
  const annotations = isObject(raw.annotations) ? raw.annotations : null;
  if (annotations !== null && Buffer.byteLength(JSON.stringify(annotations), 'utf8') > MAX_SCHEMA_BYTES) return fail('size');
  return {
    remoteName, description, title, inputSchema, outputSchema, annotations,
    contractHash: contractHash({ description, title, inputSchema }),
  };
}

/** A reason or a name as safe text for `last_error` (SEC-6): no control chars, bounded. */
export function plainText(text, max = 40) {
  return String(text).replace(/[^A-Za-z0-9_.:$ -]/g, '?').slice(0, max);
}
