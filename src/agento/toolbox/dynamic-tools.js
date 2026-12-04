// The per-call check of a dynamic tool (a `module_tool` row), plan §1. One consistent snapshot reads the live
// declaration with the catalog approval, then the owning module's `dynamicToolGate` runs on the same
// snapshot, so the declaration, the approval and the module's state come from one moment.
import { withConsistentSnapshot, dynamicRowCollides } from './config-loader.js';

// SEC-9, byte for byte as `loadDynamicToolRows`: never by the column collation. `reviewed_hash` is the hash
// the admin approved, and it must equal the live hash, which the catalog mirror must also hold.
const LIVE_SQL =
  'SELECT mt.id, mt.module, mt.tool_name, mt.requires, mt.present, mt.contract_hash, ' +
  '(CAST(c.contract_hash AS BINARY) = CAST(mt.contract_hash AS BINARY) ' +
  'AND CAST(c.reviewed_hash AS BINARY) = CAST(mt.contract_hash AS BINARY)) AS reviewed ' +
  'FROM module_tool mt LEFT JOIN tool_catalog c ' +
  "ON c.source = CONCAT('module:', mt.module) AND c.tool_name = mt.tool_name WHERE mt.tool_name = ? LIMIT 2";

/**
 * `checkDynamic(declared, registry)` -> `{ ok: false }` or `{ ok: true, live, gate }`.
 * `declared` is what this session registered: `{ id, module, tool_name, requires, contract_hash }`.
 * A session that listed an older definition, or a row that was deleted and created again (a new id), is refused.
 */
export function createDynamicCheck({ withSnapshot = withConsistentSnapshot } = {}) {
  return (declared, registry) => withSnapshot(async (query) => {
    const [rows] = await query(LIVE_SQL, [declared.tool_name]);
    // `tool_name` is unique (ascii_bin, padded): more than one match is never a state to trust.
    if (rows.length !== 1) return { ok: false };
    const row = rows[0];
    if (Number(row.id) !== declared.id || Number(row.present) !== 1 || Number(row.reviewed) !== 1) return { ok: false };
    if (row.tool_name !== declared.tool_name || row.module !== declared.module) return { ok: false };
    if (typeof row.contract_hash !== 'string' || row.contract_hash !== declared.contract_hash) return { ok: false };
    if (await dynamicRowCollides(query, row, registry.manifestToolNames ?? new Set())) return { ok: false };
    const gate = registry.dynamicGates?.get(row.module);
    let gateContext = null;
    if (gate) {
      gateContext = await gate(row, query);
      if (!gateContext) return { ok: false };
    }
    return { ok: true, live: { id: Number(row.id), contract_hash: row.contract_hash }, gate: gateContext };
  });
}
