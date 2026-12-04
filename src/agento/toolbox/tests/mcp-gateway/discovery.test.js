import { jsonSchemaToZod } from '../../json-schema-zod.js';
import { describe, expect, it } from 'vitest';
import {
  canonical, contractHash, describeTool, inputSchemaProblem, plainText, schemaProblem,
} from '../../../modules/mcp_gateway/toolbox/discovery.js';

const ok = { name: 'a', description: 'd', inputSchema: { type: 'object', properties: { q: { type: 'string' } } } };

const conv = jsonSchemaToZod;
describe('schemaProblem', () => {
  it('accepts the allow-list, with $schema on the root', () => {
    expect(schemaProblem({ $schema: 'x', type: 'object', properties: { a: { type: ['string', 'null'], enum: ['x'] } } })).toBeNull();
  });
  it.each([
    ['a keyword outside the list', { type: 'object', oneOf: [] }, 'oneOf'],
    ['it nested', { type: 'object', properties: { a: { $ref: '#' } } }, '$ref'],
    ['$schema nested', { type: 'object', properties: { a: { $schema: 'x' } } }, '$schema'],
    ['a bad shape', { type: 'object', required: [1] }, 'required'],
    ['a bad type', { type: 'date' }, 'type'],
    ['items in an array', { type: 'array', items: [] }, 'items'],
  ])('refuses %s', (_l, schema, key) => expect(schemaProblem(schema)).toBe(key));

  it('bounds the depth', () => {
    let deep = { type: 'string' };
    for (let i = 0; i < 20; i++) deep = { type: 'object', properties: { a: deep } };
    expect(schemaProblem(deep)).toBe('depth');
  });
});

describe('prototype keys are not allow-listed keywords', () => {
  it.each(['constructor', 'hasOwnProperty', 'toString', 'valueOf', 'isPrototypeOf'])('refuses %s', (key) => {
    expect(schemaProblem({ type: 'object', [key]: {} })).toBe(key);
    expect(inputSchemaProblem({ type: 'object', properties: { a: { type: 'string', [key]: 1 } } })).toBe(key);
  });
  it('refuses an own __proto__ key (JSON.parse makes one) without throwing', () => {
    const schema = JSON.parse('{"type":"object","__proto__":{"x":1}}');
    expect(schemaProblem(schema)).toBe('__proto__');
    expect(describeTool({ name: 'a', inputSchema: schema }, conv).reason).toBe('__proto__');
  });
  it('keeps a property named like a prototype key: it is data, not a keyword', () => {
    expect(schemaProblem({ type: 'object', properties: { constructor: { type: 'string' }, __proto__x: { type: 'string' } } })).toBeNull();
  });
});

describe('inputSchemaProblem', () => {
  it('needs an object root that adds no free keys', () => {
    expect(inputSchemaProblem({ type: 'array' })).toBe('type');
    expect(inputSchemaProblem({ type: 'object', additionalProperties: true })).toBe('additionalProperties');
    expect(inputSchemaProblem({ type: 'object', additionalProperties: { type: 'string' } })).toBe('additionalProperties');
    expect(inputSchemaProblem({ type: 'object', additionalProperties: false })).toBeNull();
    expect(inputSchemaProblem(null)).toBe('schema');
  });
});

describe('contractHash', () => {
  it('does not depend on key order and tracks every part of the contract', () => {
    const a = contractHash({ description: 'd', title: null, inputSchema: { type: 'object', properties: { a: {}, b: {} } } });
    const b = contractHash({ inputSchema: { properties: { b: {}, a: {} }, type: 'object' }, title: null, description: 'd' });
    expect(a).toBe(b);
    expect(contractHash({ description: 'e', title: null, inputSchema: { type: 'object' } })).not.toBe(a);
    expect(canonical({ b: 1, a: [2] })).toBe('{"a":[2],"b":1}');
  });
});

describe('describeTool', () => {
  it('describes a good tool, annotations outside the hash', () => {
    const a = describeTool({ ...ok, annotations: { readOnlyHint: true } }, conv);
    const b = describeTool({ ...ok, annotations: { readOnlyHint: false } }, conv);
    expect(a.reason).toBeUndefined();
    expect(a.contractHash).toBe(b.contractHash);
    expect(a.title).toBeNull();
  });
  it.each([
    ['not an object', 5, 'name'],
    ['no name', { ...ok, name: '' }, 'name'],
    ['big description', { ...ok, description: 'x'.repeat(16 * 1024 + 1) }, 'description'],
    ['bad description', { ...ok, description: 5 }, 'description'],
    ['bad title', { ...ok, title: 5 }, 'title'],
    ['bad schema key', { ...ok, inputSchema: { type: 'object', not: {} } }, 'not'],
    ['big output schema', { ...ok, outputSchema: { type: 'object', description: 'x'.repeat(70000) } }, 'size'],
    ['array output schema', { ...ok, outputSchema: [] }, 'size'],
  ])('gives a reason for %s', (_l, raw, reason) => expect(describeTool(raw, conv).reason).toBe(reason));
});

describe('plainText', () => {
  it('removes control chars and bounds the length', () => {
    expect(plainText('a\nb\u0000c')).toBe('a?b?c');
    expect(plainText('x'.repeat(100))).toHaveLength(40);
  });
});

describe('describeTool and the converter', () => {
  const ok = { name: 'a', inputSchema: { type: 'object', properties: { q: { type: 'string' } } } };
  it('refuses a schema the converter cannot enforce exactly', () => {
    const bad = { name: 'a', inputSchema: { type: 'object', properties: { q: { type: 'string', enum: ['a', 1] } } } };
    expect(describeTool(bad, conv).reason).toBe('schema');
    expect(describeTool({ name: 'a', inputSchema: { type: 'object', properties: { constructor: { type: 'string' } } } }, conv).reason).toBe('schema');
  });
  it('fails closed without a converter', () => {
    expect(describeTool(ok).reason).toBe('converter');
    expect(describeTool(ok, {}).reason).toBe('converter');
    expect(describeTool(ok, conv).reason).toBeUndefined();
  });
});

