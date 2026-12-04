// A failure the gateway records or returns as a code and a fixed text, never as the upstream's own
// words (SEC-6). Shared by `egress.js`, `upstream.js` and `sync.js`.
export class UpstreamError extends Error {
  constructor(code) {
    super(code);
    this.name = 'UpstreamError';
    this.code = code;
  }
}
