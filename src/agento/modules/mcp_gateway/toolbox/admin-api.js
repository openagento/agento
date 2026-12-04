// The connector administration endpoints (plan §6), under the /admin guard: a viewless `internal_rest`
// capability that only the backend (web, cron, the CLI) can mint. The Python caller owns the rights, the
// admin change log and the `connector_status_change_after` event. Neither endpoint returns or logs a header value.
import { egressConfigOf } from './gateway.js';
import { closedRoot } from './discovery.js';
import { syncConnector, testConnector } from './sync.js';

const MODULE = 'mcp_gateway';

export function register(_server, context) {
  const { app, db, decrypt, jsonSchemaToZod, loadModuleConfigs, log } = context;
  if (!app) return;   // MCP sessions: nothing here is a tool

  const route = (work) => async (req, res) => {
    const cap = req.capability;
    // The guard admits only a viewless capability; this holds if a mount ever drifts.
    if (!cap || cap.agent_view_id !== null || typeof cap.subject_id !== 'string') return res.status(403).json({ error: 'forbidden' });
    const id = req.body?.connector_id;
    if (!Number.isInteger(id) || id < 1) return res.status(400).json({ error: 'invalid_request' });
    try {
      // The config is read per request: a change of the allow-list or the owner's approval applies at once.
      const modules = await loadModuleConfigs();
      return res.json(await work({
        pool: db.getCronPool(), connectorId: id, decrypt, ...egressConfigOf(modules[MODULE]),
        log: (area, level, text) => log?.(`${MODULE}.${area}`, level, `${text} (actor ${cap.subject_id})`),
      }));
    } catch (err) {
      log?.(MODULE, 'ERROR', `admin call failed: ${err?.name ?? 'Error'}`);
      return res.status(503).json({ error: 'unavailable' });
    }
  };

  app.post('/admin/mcp_gateway/test', route((args) => testConnector(args)));
  app.post('/admin/mcp_gateway/sync', route((args) => syncConnector({ ...args, convert: (schema) => jsonSchemaToZod(closedRoot(schema)) })));
}
