import { describe, it, expect } from 'vitest';
import { jsonSchemaToZod, jsonSchemaToZodShape, UnsupportedSchema } from '../json-schema-zod.js';

const root = (props, extra = {}) => ({ type: 'object', properties: props, ...extra });
const ok = (schema, value) => jsonSchemaToZod(schema).safeParse(value).success;

describe('json-schema-zod (exact or refused)', () => {
  it('checks required at every level', () => {
    const s = root({ a: root({ b: { type: 'string' } }, { required: ['b'] }) }, { required: ['a'] });
    expect(ok(s, { a: { b: 'x' } })).toBe(true);
    expect(ok(s, { a: {} })).toBe(false);
    expect(ok(s, {})).toBe(false);
  });
  it('a closed object with no properties rejects any key', () => {
    expect(ok({ type: 'object', additionalProperties: false }, {})).toBe(true);
    expect(ok({ type: 'object', additionalProperties: false }, { x: 1 })).toBe(false);
    expect(ok(root({ n: { type: 'object', additionalProperties: false } }), { n: { x: 1 } })).toBe(false);
  });
  it('an open object keeps its extra keys (no strip)', () => {
    const r = jsonSchemaToZod(root({ a: { type: 'string' } })).parse({ a: 'x', extra: 1 });
    expect(r).toEqual({ a: 'x', extra: 1 });
    expect(jsonSchemaToZod({ type: 'object' }).parse({ k: 1 })).toEqual({ k: 1 });
  });
  it('additionalProperties false is strict; a schema types the extra keys', () => {
    expect(ok(root({ a: { type: 'string' } }, { additionalProperties: false }), { a: 'x', e: 1 })).toBe(false);
    const s = root({}, { additionalProperties: { type: 'number' } });
    expect(ok(s, { k: 1 })).toBe(true);
    expect(ok(s, { k: 'x' })).toBe(false);
  });
  it('default never fills a required value', () => {
    const s = root({ a: { type: 'string', default: 'x' } }, { required: ['a'] });
    expect(ok(s, {})).toBe(false);
    expect(jsonSchemaToZod(root({ a: { type: 'string', default: 'x' } })).parse({})).toEqual({});
  });
  it('enum and const values must satisfy type; mismatches are refused', () => {
    expect(() => jsonSchemaToZod(root({ a: { type: 'string', enum: ['a', 1] } }))).toThrow(UnsupportedSchema);
    expect(() => jsonSchemaToZod(root({ a: { type: 'integer', const: 1.5 } }))).toThrow(UnsupportedSchema);
    const s = root({ a: { enum: ['a', 1, null] } }, { required: ['a'] });
    expect(ok(s, { a: 1 })).toBe(true);
    expect(ok(s, { a: 'b' })).toBe(false);
    expect(ok(root({ a: { const: 'x' } }, { required: ['a'] }), { a: 'x' })).toBe(true);
  });
  it('refuses what zod cannot enforce exactly', () => {
    const bad = [
      root({ a: { type: 'string', pattern: '^a' } }),
      root({ a: { enum: [{ x: 1 }] } }),
      root({ a: { enum: [] } }),
      root({ a: { type: 'string', enum: ['a'], minLength: 3 } }),
      root({ a: { type: 'array', items: [{ type: 'string' }] } }),
      root({ a: { minimum: 1 } }),
      root({ a: { type: 'wat' } }),
      root({}, { required: ['ghost'] }),
      root({}, { required: 'a' }),
      root({}, { additionalProperties: 'no' }),
      root({ a: { type: 'string', minLength: -1 } }),
      { type: 'string' },
      null,
    ];
    for (const s of bad) expect(() => jsonSchemaToZod(s), JSON.stringify(s)).toThrow(UnsupportedSchema);
  });
  it('refuses a schema nested too deep', () => {
    let s = { type: 'string' };
    for (let i = 0; i < 30; i++) s = root({ a: s });
    expect(() => jsonSchemaToZod(s)).toThrow(UnsupportedSchema);
  });
  it('type arrays, bounds and arrays', () => {
    const s = root({ a: { type: ['string', 'null'] }, n: { type: 'integer', minimum: 1, maximum: 3 }, l: { type: 'array', items: { type: 'string' }, maxItems: 1 } });
    expect(ok(s, { a: null, n: 2, l: ['x'] })).toBe(true);
    expect(ok(s, { n: 4 })).toBe(false);
    expect(ok(s, { l: ['x', 'y'] })).toBe(false);
    expect(ok(s, { a: 1 })).toBe(false);
  });
  it('shape returns the property map', () => {
    expect(Object.keys(jsonSchemaToZodShape(root({ a: { type: 'string' } })))).toEqual(['a']);
  });
});

describe('json-schema-zod against ajv (reference)', () => {
  // A seeded generator: the same table every run. Every schema the converter accepts must give the
  // same verdict as ajv on every value; a schema it refuses is not compared (reject is always safe).
  let seed = 20260101;
  const rnd = () => { seed = (seed * 1664525 + 1013904223) % 4294967296; return seed / 4294967296; };
  const pick = (list) => list[Math.floor(rnd() * list.length)];
  const STRINGS = ['', 'a', 'ab', 'abc', '\u{1F600}', '\u{1F600}\u{1F600}', 'é', 'constructor', '__proto__'];
  const NUMS = [0, 1, 1.5, -1, 2, 3, 10, 1e21];
  const KEYS = ['a', 'b', 'c', 'constructor', 'toString', '__proto__'];
  const VALUE_KEYS = KEYS.filter((k) => k !== '__proto__');   // an input __proto__ key is refused by design (own test)

  const genSchema = (depth) => {
    const kind = pick(['string', 'number', 'integer', 'boolean', 'null', 'array', 'object', 'enum', 'const', 'multi', 'bad']);
    const s = {};
    if (kind === 'string') { s.type = 'string'; if (rnd() < 0.5) s.minLength = pick([0, 1, 2]); if (rnd() < 0.5) s.maxLength = pick([0, 1, 2, 3]); }
    else if (kind === 'number' || kind === 'integer') { s.type = kind; if (rnd() < 0.5) s.minimum = pick([0, 1, 2]); if (rnd() < 0.5) s.maximum = pick([1, 2, 10]); }
    else if (kind === 'boolean' || kind === 'null') s.type = kind;
    else if (kind === 'array') { s.type = 'array'; if (depth < 2 && rnd() < 0.7) s.items = genSchema(depth + 1); if (rnd() < 0.4) s.minItems = pick([0, 1, 2]); if (rnd() < 0.4) s.maxItems = pick([1, 2]); }
    else if (kind === 'object') {
      s.type = 'object';
      const props = {};
      for (const k of KEYS) if (depth < 2 && rnd() < 0.35) Object.defineProperty(props, k, { value: genSchema(depth + 1), enumerable: true, writable: true, configurable: true });
      if (rnd() < 0.8) s.properties = props;
      if (rnd() < 0.5) s.required = KEYS.filter(() => rnd() < 0.3);
      if (rnd() < 0.4) s.additionalProperties = pick([false, true, { type: 'number' }]);
    } else if (kind === 'enum') {
      s.enum = [pick(STRINGS), pick(NUMS), pick([null, true])].filter(() => rnd() < 0.7);
      if (rnd() < 0.4) s.type = pick(['string', 'number', 'integer', ['string', 'null']]);
      if (rnd() < 0.2) s.const = pick(STRINGS);
    } else if (kind === 'const') { s.const = pick([...STRINGS, ...NUMS, null, false]); if (rnd() < 0.4) s.type = pick(['string', 'number', 'integer']); }
    else if (kind === 'multi') { s.type = pick([['string', 'null'], ['integer', 'boolean'], ['string', 'number']]); if (rnd() < 0.5) s.minLength = 1; if (rnd() < 0.5) s.minimum = 1; }
    else { s.type = pick(['constructor', '__proto__', 'toString', 'wat']); }
    return s;
  };
  const genValue = (depth) => {
    const kind = pick(['s', 'n', 'b', 'null', 'a', 'o']);
    if (kind === 's') return pick(STRINGS);
    if (kind === 'n') return pick(NUMS);
    if (kind === 'b') return pick([true, false]);
    if (kind === 'null') return null;
    if (kind === 'a') return depth < 2 ? Array.from({ length: Math.floor(rnd() * 4) }, () => genValue(depth + 1)) : [];
    const o = {};
    for (const k of VALUE_KEYS) if (depth < 2 && rnd() < 0.35) Object.defineProperty(o, k, { value: genValue(depth + 1), enumerable: true, writable: true, configurable: true });
    return o;
  };

  it('agrees with ajv on every accepted schema (or refuses it)', async () => {
    const { default: Ajv } = await import('ajv');
    const ajv = new Ajv({ strict: false, allErrors: false });
    let accepted = 0;
    for (let i = 0; i < 600; i++) {
      const schema = { type: 'object', properties: { x: genSchema(0), y: genSchema(0) }, required: pick([[], ['x'], ['x', 'y']]) };
      let zodSchema;
      try { zodSchema = jsonSchemaToZod(schema); } catch (err) { expect(err).toBeInstanceOf(UnsupportedSchema); continue; }
      accepted++;
      const validate = ajv.compile(schema);
      for (let j = 0; j < 25; j++) {
        const value = { x: genValue(1), y: genValue(1) };
        if (rnd() < 0.2) delete value.x;
        expect(zodSchema.safeParse(value).success, `${JSON.stringify(schema)} <- ${JSON.stringify(value)}`).toBe(validate(value));
      }
    }
    expect(accepted).toBeGreaterThan(100);
  });
  it('never drops an input __proto__ key silently: it refuses the input, and keeps other extra keys', () => {
    const own = JSON.parse('{"__proto__":1,"a":"x"}');
    expect(ok({ type: 'object' }, own)).toBe(false);
    expect(ok(root({ n: { type: 'object', additionalProperties: { type: 'number' } } }), { n: JSON.parse('{"__proto__":1}') })).toBe(false);
    expect(ok(root({ a: { type: 'string' } }, { additionalProperties: false }), own)).toBe(false);
    expect(jsonSchemaToZod({ type: 'object' }).parse({ k: 1, a: [1] })).toEqual({ k: 1, a: [1] });
    expect(jsonSchemaToZodShape({ type: 'object', properties: { a: { type: 'string' } } }).a).toBeDefined();
  });
  it('is exact where the review found gaps', () => {
    expect(ok(root({ a: { type: 'string', maxLength: 1 } }), { a: '\u{1F600}' })).toBe(true);
    expect(ok(root({ a: { type: 'string', minLength: 2 } }), { a: '\u{1F600}' })).toBe(false);
    expect(() => jsonSchemaToZod(root({ a: { enum: ['a'], const: 'b' } }))).toThrow(UnsupportedSchema);
    expect(() => jsonSchemaToZod(root({ a: { enum: 'abc' } }))).toThrow(UnsupportedSchema);
    expect(() => jsonSchemaToZod(root({ a: { type: 'constructor' } }))).toThrow(UnsupportedSchema);
    expect(() => jsonSchemaToZod(JSON.parse('{"type":"object","properties":{"__proto__":{"type":"string"}},"required":["__proto__"]}'))).toThrow(UnsupportedSchema);
    expect(() => jsonSchemaToZod(root({ constructor: { type: 'string' } }))).toThrow(UnsupportedSchema);
  });
});
