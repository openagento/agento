import { z } from 'zod';

// JSON Schema -> zod for the MCP gateway (plan §6). The browser passthrough keeps its own converter
// (CODE-5): this one is exact or it refuses. A schema that uses a keyword or a combination that zod
// cannot enforce exactly throws `UnsupportedSchema` (the gateway then skips that tool), so no schema is
// ever approximated or weakened.
//
// Semantics:
//  - `required` is checked at every object level. A `required` name with no `properties` entry is refused.
//  - An object accepts extra keys (passthrough) unless `additionalProperties` is false (strict) or a
//    schema (the extra values must match it). An object with no `properties` follows the same rule.
//  - `default` is an annotation only: it never fills a value.
//  - `enum` / `const` hold scalar values only. Each value must satisfy `type`. Other constraint keywords
//    next to them are refused.
const KEYWORDS = new Set(['type', 'enum', 'const', 'description', 'title', 'default', 'properties', 'required',
  'additionalProperties', 'items', 'minimum', 'maximum', 'minLength', 'maxLength', 'minItems', 'maxItems', '$schema']);
const ANNOTATIONS = new Set(['type', 'enum', 'const', 'description', 'title', 'default', '$schema']);
const MAX_DEPTH = 16;

export class UnsupportedSchema extends Error {
  constructor(reason) {
    super(`Unsupported JSON Schema: ${reason}`);
    this.name = 'UnsupportedSchema';
  }
}
const unsupported = (reason) => new UnsupportedSchema(reason);

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const SCALAR_TYPE = {
  string: (v) => typeof v === 'string',
  number: (v) => typeof v === 'number' && Number.isFinite(v),
  integer: (v) => Number.isInteger(v),
  boolean: (v) => typeof v === 'boolean',
  null: (v) => v === null,
};
const isScalar = (v) => v === null || ['string', 'number', 'boolean'].includes(typeof v);

function typesOf(schema) {
  if (schema.type === undefined) return null;
  const types = Array.isArray(schema.type) ? schema.type : [schema.type];
  if (types.length === 0 || new Set(types).size !== types.length) throw unsupported('type');
  // Own-key lookup only: 'constructor' or '__proto__' is not a type.
  for (const t of types) if (typeof t !== 'string' || !(Object.hasOwn(SCALAR_TYPE, t) || t === 'array' || t === 'object')) throw unsupported(`type ${String(t)}`);
  return types;
}

function ofType(type, schema, depth) {
  switch (type) {
    case 'string': {
      // JSON Schema counts code points, zod counts UTF-16 units: count code points here.
      let t = z.string();
      if (schema.minLength !== undefined) { const n = count(schema.minLength, 'minLength'); t = t.refine((v) => [...v].length >= n); }
      if (schema.maxLength !== undefined) { const n = count(schema.maxLength, 'maxLength'); t = t.refine((v) => [...v].length <= n); }
      return t;
    }
    case 'number': case 'integer': {
      let t = type === 'integer' ? z.number().int() : z.number();
      if (schema.minimum !== undefined) t = t.min(finite(schema.minimum, 'minimum'));
      if (schema.maximum !== undefined) t = t.max(finite(schema.maximum, 'maximum'));
      return t;
    }
    case 'boolean': return z.boolean();
    case 'null': return z.null();
    case 'array': {
      if (Array.isArray(schema.items)) throw unsupported('tuple items');
      let t = z.array(schema.items === undefined ? z.unknown() : convert(schema.items, depth + 1));
      if (schema.minItems !== undefined) t = t.min(count(schema.minItems, 'minItems'));
      if (schema.maxItems !== undefined) t = t.max(count(schema.maxItems, 'maxItems'));
      return t;
    }
    default: return withoutProtoKey(objectOf(schema, depth));
  }
}

const count = (v, name) => { if (!Number.isInteger(v) || v < 0) throw unsupported(name); return v; };
const finite = (v, name) => { if (typeof v !== 'number' || !Number.isFinite(v)) throw unsupported(name); return v; };

// zod copies the extra keys of an open object into its output, and drops an own `__proto__` key while it
// does. The converter cannot keep that key, so an input that carries it is refused at every object level
// (a deliberate, fail-closed difference from JSON Schema, which would accept it). Declared properties are
// never named `__proto__` (refused above), so only an extra key can be this one.
function withoutProtoKey(object) {
  // `preprocess` sees the INPUT (a refine would see the output, which has already lost the key).
  return z.preprocess((v, ctx) => {
    if (isObject(v) && Object.hasOwn(v, '__proto__')) ctx.addIssue({ code: z.ZodIssueCode.custom, message: 'The key __proto__ is not accepted' });
    return v;
  }, object);
}

function objectOf(schema, depth) {
  const props = schema.properties === undefined ? {} : schema.properties;
  if (!isObject(props)) throw unsupported('properties');
  const list = schema.required === undefined ? [] : schema.required;
  if (!Array.isArray(list) || list.some((k) => typeof k !== 'string')) throw unsupported('required');
  const required = new Set(list);
  for (const key of required) if (!Object.hasOwn(props, key)) throw unsupported('required name without a property');
  const shape = {};
  for (const [key, sub] of Object.entries(props)) {
    // A key that exists on Object.prototype (`constructor`, `__proto__`, ...) is read as present by zod
    // when the input lacks it, so its semantics cannot be kept exactly: refuse the schema.
    if (key in Object.prototype) throw unsupported('property name');
    const t = convert(sub, depth + 1);
    shape[key] = required.has(key) ? t : t.optional();
  }
  const ap = schema.additionalProperties;
  const object = z.object(shape);
  if (ap === false) return object.strict();
  if (ap === undefined || ap === true) return object.passthrough();
  if (isObject(ap)) return object.catchall(convert(ap, depth + 1));
  throw unsupported('additionalProperties');
}

function literalsOf(schema, types) {
  if (Object.hasOwn(schema, 'enum') && Object.hasOwn(schema, 'const')) throw unsupported('enum with const');
  if (Object.hasOwn(schema, 'enum') && !Array.isArray(schema.enum)) throw unsupported('enum');
  const values = Object.hasOwn(schema, 'const') ? [schema.const] : schema.enum;
  if (!Array.isArray(values) || values.length === 0) throw unsupported('enum');
  for (const key of Object.keys(schema)) if (!ANNOTATIONS.has(key)) throw unsupported(`${key} next to enum`);
  for (const v of values) {
    if (!isScalar(v)) throw unsupported('enum value');
    if (types && !types.some((t) => SCALAR_TYPE[t]?.(v))) throw unsupported('enum value does not match type');
  }
  const literals = values.map((v) => z.literal(v));
  return literals.length === 1 ? literals[0] : z.union([literals[0], literals[1], ...literals.slice(2)]);
}

function convert(schema, depth) {
  if (!isObject(schema)) throw unsupported('schema is not an object');
  if (depth > MAX_DEPTH) throw unsupported('nested too deep');
  for (const key of Object.keys(schema)) if (!KEYWORDS.has(key)) throw unsupported(`keyword ${key}`);
  const types = typesOf(schema);
  let t;
  if (Object.hasOwn(schema, 'enum') || Object.hasOwn(schema, 'const')) {
    t = literalsOf(schema, types);
  } else {
    if (!types) throw unsupported('no type');
    const parts = types.map((type) => ofType(type, schema, depth));
    t = parts.length === 1 ? parts[0] : z.union([parts[0], parts[1], ...parts.slice(2)]);
  }
  if (typeof schema.description === 'string') t = t.describe(schema.description);
  return t;
}

/** The input schema of a tool as one zod object. The root must be an object schema. */
export function jsonSchemaToZod(schema) {
  if (!isObject(schema) || schema.type !== 'object') throw unsupported('the root must be an object');
  return convert(schema, 0);
}

/**
 * The raw zod shape of a root object schema (what `server.tool` takes). A shape carries no root
 * `additionalProperties`: the dispatcher validates the arguments with `jsonSchemaToZod` of the same schema.
 */
export function jsonSchemaToZodShape(schema) {
  if (!isObject(schema) || schema.type !== 'object') throw unsupported('the root must be an object');
  for (const key of Object.keys(schema)) if (!KEYWORDS.has(key)) throw unsupported(`keyword ${key}`);
  return objectOf(schema, 0).shape;
}
