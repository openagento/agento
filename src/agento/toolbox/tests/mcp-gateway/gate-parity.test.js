import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { dynamicToolGate } from '../../../modules/mcp_gateway/toolbox/gateway.js';

// ONE truth table for both languages: the Python side is tests/unit/modules/mcp_gateway/test_gate_parity.py (SEC-9).
const here = path.dirname(fileURLToPath(import.meta.url));
const { cases } = JSON.parse(readFileSync(path.join(here, '..', '..', '..', '..', '..', 'tests', 'fixtures', 'mcp_gate_parity.json'), 'utf8'));

// A fake of the two reads the batch gate makes.
const batchQuery = (c) => async (sql, params) => (sql.includes('FROM mcp_connector_tool')
  ? [Object.entries(c.bindings).filter(([id]) => params[0].includes(Number(id))).map(([id, identifier]) => ({ module_tool_id: Number(id), identifier }))]
  : [c.connectors.filter((x) => x.synced).map((x) => ({ identifier: x.identifier }))]);

// A fake of the per-call join: the connector named by the param, and the tool's remote name only when bound to it.
const callQuery = (c) => async (sql, [toolId, owner]) => {
  const conn = c.connectors.find((x) => x.identifier === owner);
  if (!conn) return [[]];
  return [[{ id: 7, config_revision: 1, synced_revision: conn.synced ? 1 : 0, url: 'u', auth_type: 'none',
    public_headers: '{}', secret_headers: null, remote_name: c.bindings[toolId] === owner ? 'r' : null }]];
};

describe('gate parity table', () => {
  for (const c of cases) {
    it(`batch: ${c.why}`, async () => {
      expect([...await dynamicToolGate.many(c.rows, batchQuery(c))].sort()).toEqual([...c.accepted].sort());
    });
    it(`per call: ${c.why}`, async () => {
      const accepted = [];
      for (const row of c.rows) if (await dynamicToolGate(row, callQuery(c))) accepted.push(row.tool_name);
      expect(accepted.sort()).toEqual([...c.accepted].sort());
    });
  }
});
