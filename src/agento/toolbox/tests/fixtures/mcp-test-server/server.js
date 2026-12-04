import http from 'node:http';
import { Server } from '@modelcontextprotocol/sdk/server/index.js';
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js';
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js';

// A real MCP server on the SDK (stateless Streamable HTTP), for the gateway's tests. It fails the way
// a real server fails, so a test sees the SDK client's own behaviour, not a mock's. The test changes
// `state` between calls: `tools` (what `tools/list` offers), `pageSize`, and `mode`:
//   ok        answer
//   401, 429, 500   answer with that status
//   redirect  answer 302 to `redirectTo`
//   get_redirect  answer the POSTs, and answer the optional SSE GET with 302 to `redirectTo`
//   get_hang      answer the POSTs, and never send headers for the optional SSE GET
//   get_big       answer the POSTs, and answer the optional SSE GET with a Content-Length over any bound
//   get_close     answer the POSTs, and answer each optional SSE GET with an empty event stream that closes
//   hang      never answer (until the server closes)
// `tools/call` is answered by `state.onCall(params)` (its return value is the result; default: an echo of
// the arguments). `callStatus` answers a `tools/call` with that HTTP status (and `retry-after: 7`, or `state.retryAfter`), `callDelayMs`
// holds it. `rawResult` answers a `tools/call` with that JSON as the result, unvalidated. `calls` records every `tools/call` (name and arguments); `inFlight` / `maxInFlight` count them.
// `requests` records the headers of every request, for the auth and header assertions.
export async function startFixtureServer(initial = {}) {
  const state = { tools: [], pageSize: 100, mode: 'ok', redirectTo: null, requests: [], calls: [], inFlight: 0, maxInFlight: 0, callStatus: null, callDelayMs: 0, onCall: null, ...initial };
  const open = new Set();

  const handle = async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const raw = Buffer.concat(chunks).toString('utf8');
    const body = raw ? JSON.parse(raw) : undefined;
    state.requests.push({ method: body?.method ?? req.method, headers: { ...req.headers } });
    if (body?.method === 'initialize' && state.initDelayMs) await new Promise((resolve) => setTimeout(resolve, state.initDelayMs));
    if (body?.method === 'tools/call' && state.callStatus) {
      state.calls.push({ name: body.params?.name, arguments: body.params?.arguments });
      res.writeHead(state.callStatus, { 'retry-after': state.retryAfter ?? '7' }).end();
      return;
    }
    if (body?.method === 'tools/call' && state.rawResult) {
      // The result as the wire carries it, past the SDK server's own validation (an upstream may send any JSON).
      state.calls.push({ name: body.params?.name, arguments: body.params?.arguments });
      res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ jsonrpc: '2.0', id: body.id, result: state.rawResult }));
      return;
    }
    if (state.mode === 'get_redirect' && req.method === 'GET') {
      res.writeHead(302, { location: state.redirectTo }).end();
      return;
    }
    if (state.mode === 'get_big' && req.method === 'GET') {
      res.writeHead(200, { 'content-type': 'text/event-stream', 'content-length': String(9 * 1024 * 1024) });
      res.flushHeaders();
      return;
    }
    if (state.mode === 'get_close' && req.method === 'GET') {
      res.writeHead(200, { 'content-type': 'text/event-stream' }).end();
      return;
    }
    if (state.mode === 'get_hang' && req.method === 'GET') return;
    if (state.mode === 'hang') return;          // the socket stays open
    if (['401', '429', '500'].includes(state.mode)) {
      res.writeHead(Number(state.mode)).end();
      return;
    }
    if (state.mode === 'redirect') {
      res.writeHead(302, { location: state.redirectTo }).end();
      return;
    }
    const server = new Server({ name: 'fixture', version: '1.2.3' }, { capabilities: { tools: {} } });
    server.setRequestHandler(ListToolsRequestSchema, async (request) => {
      const start = Number(request.params?.cursor ?? 0);
      const next = start + state.pageSize;
      return { tools: state.tools.slice(start, next), ...(next < state.tools.length && { nextCursor: String(next) }) };
    });
    server.setRequestHandler(CallToolRequestSchema, async (request) => {
      state.calls.push({ name: request.params.name, arguments: request.params.arguments });
      state.maxInFlight = Math.max(state.maxInFlight, ++state.inFlight);
      try {
        if (state.callDelayMs) await new Promise((resolve) => setTimeout(resolve, state.callDelayMs));
        return state.onCall ? await state.onCall(request.params)
          : { content: [{ type: 'text', text: JSON.stringify(request.params.arguments ?? {}) }] };
      } finally {
        state.inFlight--;
      }
    });
    const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined });
    res.on('close', () => { transport.close(); server.close(); });
    await server.connect(transport);
    await transport.handleRequest(req, res, body);
  };

  const http_ = http.createServer((req, res) => {
    handle(req, res).catch(() => { if (!res.headersSent) res.writeHead(500); res.end(); });
  });
  http_.on('connection', (socket) => { open.add(socket); socket.on('close', () => open.delete(socket)); });
  await new Promise((resolve) => http_.listen(0, '127.0.0.1', resolve));
  return {
    state,
    openSockets: () => open.size,
    url: `http://127.0.0.1:${http_.address().port}/mcp`,
    close: async () => {
      for (const socket of open) socket.destroy();
      await new Promise((resolve) => http_.close(resolve));
    },
  };
}

/** A tool as a server lists it. */
export function tool(name, extra = {}) {
  return { name, description: `${name} tool`, inputSchema: { type: 'object', properties: { q: { type: 'string' } } }, ...extra };
}
