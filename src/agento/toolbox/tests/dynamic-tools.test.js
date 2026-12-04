import { describe, expect, it, vi } from 'vitest';
import { createDynamicCheck } from '../dynamic-tools.js';

const HASH = 'a'.repeat(40);
const DECLARED = { id: 11, module: 'mod', tool_name: 'gw__echo', requires: 'gw', contract_hash: HASH };
const LIVE = { id: 11, module: 'mod', tool_name: 'gw__echo', requires: 'gw', present: 1, reviewed: 1, contract_hash: HASH };

/** A snapshot whose `query` answers the live-row read and the reservation read. */
function check({ live = [LIVE], reserved = [], gates = new Map(), names = new Set() } = {}) {
  const query = vi.fn(async (sql) => (sql.includes('tool_key IN') ? [reserved] : [live]));
  const run = createDynamicCheck({ withSnapshot: (read) => read(query) });
  return { query, run: () => run(DECLARED, { dynamicGates: gates, manifestToolNames: names }) };
}

describe('createDynamicCheck', () => {
  it('accepts the declaration this session registered and returns the live pair', async () => {
    expect(await check().run()).toEqual({ ok: true, live: { id: 11, contract_hash: HASH }, gate: null });
  });

  it.each([
    ['a new row id (deleted and created again)', { id: 12 }],
    ['a row that is gone (present = 0)', { present: 0 }],
    ['a row the catalog did not approve', { reviewed: 0 }],
    ['a new contract hash', { contract_hash: 'b'.repeat(40) }],
    ['another module', { module: 'other' }],
  ])('refuses %s', async (_label, change) => {
    expect((await check({ live: [{ ...LIVE, ...change }] }).run()).ok).toBe(false);
  });

  it('refuses no row, and two rows', async () => {
    expect((await check({ live: [] }).run()).ok).toBe(false);
    expect((await check({ live: [LIVE, LIVE] }).run()).ok).toBe(false);
  });

  it('refuses a connector whose name a native tool now holds', async () => {
    const { run } = check({ names: new Set(['gw']), reserved: [{ tool_name: 'gw' }] });
    expect((await run()).ok).toBe(false);
  });

  it('runs the module gate on the same snapshot, and a gate that says no refuses', async () => {
    const gate = vi.fn(async () => ({ connectorId: 4 }));
    const { run, query } = check({ gates: new Map([['mod', gate]]) });
    expect(await run()).toEqual({ ok: true, live: { id: 11, contract_hash: HASH }, gate: { connectorId: 4 } });
    expect(gate).toHaveBeenCalledWith(LIVE, query);
    expect((await check({ gates: new Map([['mod', async () => null]]) }).run()).ok).toBe(false);
  });
});
