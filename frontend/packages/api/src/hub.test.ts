import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { backoff, BACKOFF_CEILING_MS, EventSourceHub, type StreamHandlers } from "./hub";
import { assertPanelModule, RegistryContractError } from "./contract";

class FakeES {
  static all: FakeES[] = [];
  readyState = 0;
  closed = false;
  onopen: (() => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  listeners = new Map<string, (e: MessageEvent) => void>();
  constructor(public url: string) { FakeES.all.push(this); }
  addEventListener(k: string, fn: (e: MessageEvent) => void) { this.listeners.set(k, fn); }
  close() { this.closed = true; this.readyState = 2; }
  /** Like a browser: a server event named `error` also reaches `onerror`. */
  emit(kind: string, data: unknown) {
    const e = new MessageEvent(kind, { data: JSON.stringify(data) });
    this.listeners.get(kind)?.(e);
    if (kind === "error") this.onerror?.(e);
  }
}

const handlers = (): StreamHandlers & Record<string, ReturnType<typeof vi.fn>> =>
  ({ onEvent: vi.fn(), onState: vi.fn(), onResync: vi.fn() });
let hub: EventSourceHub;
beforeEach(() => { FakeES.all = []; hub = new EventSourceHub((u) => new FakeES(u) as unknown as EventSource); });
afterEach(() => { hub.close(); vi.useRealTimers(); });

describe("EventSourceHub", () => {
  it("opens one stream per thread and resyncs on open", () => {
    const h = handlers();
    hub.open(7, h);
    hub.open(8, h);
    expect(FakeES.all[0].closed).toBe(true);
    expect(FakeES.all[1].url).toBe("/api/conversation/threads/8/events/stream");
    FakeES.all[1].onopen!();
    expect(h.onState).toHaveBeenLastCalledWith("live");
    expect(h.onResync).toHaveBeenCalledTimes(1);
  });

  it("delivers events and drops a malformed frame", () => {
    const h = handlers();
    hub.open(1, h);
    FakeES.all[0].emit("assistant.delta", { id: 1, kind: "assistant.delta", execution_id: "e", payload: {} });
    FakeES.all[0].listeners.get("tool.called")!(new MessageEvent("tool.called", { data: "{" }));
    expect(h.onEvent).toHaveBeenCalledTimes(1);
  });

  it("passes the caller's newest id as ?after=, and a hub reopen resumes after the last delivered event", () => {
    vi.useFakeTimers();
    const h = handlers();
    hub.open(3, h, 42);
    expect(FakeES.all[0].url).toBe("/api/conversation/threads/3/events/stream?after=42");
    FakeES.all[0].emit("assistant.text", { id: 50, kind: "assistant.text", execution_id: "e", payload: {} });
    FakeES.all[0].readyState = 2;
    FakeES.all[0].onerror!(new Event("error"));
    hub.reconnect();
    vi.advanceTimersByTime(BACKOFF_CEILING_MS);
    expect(FakeES.all[1].url).toBe("/api/conversation/threads/3/events/stream?after=50");
  });

  it("listens for every timeline kind", () => {
    hub.open(1, handlers());
    for (const k of ["assistant.text", "tool.started", "tool.completed", "error", "gap", "truncated", "run.started", "run.finished"]) {
      expect(FakeES.all[0].listeners.has(k), k).toBe(true);
    }
  });

  it("a run's error event is delivered and is not a lost connection", () => {
    const h = handlers();
    hub.open(1, h);
    const es = FakeES.all[0];
    es.readyState = 1;
    es.onopen!();
    es.emit("error", { id: 3, kind: "error", execution_id: "e", payload: { text: "429" } });
    expect(h.onEvent).toHaveBeenCalledWith(expect.objectContaining({ id: 3, kind: "error" }));
    expect(h.onState).toHaveBeenLastCalledWith("live");
  });

  it("does not retry a refused stream until asked, then waits the backoff", () => {
    vi.useFakeTimers();
    const h = handlers();
    hub.open(1, h);
    const es = FakeES.all[0];
    es.readyState = 2;
    es.onerror!(new Event("error"));
    expect(h.onState).toHaveBeenLastCalledWith("refused");
    vi.advanceTimersByTime(60_000);
    expect(FakeES.all).toHaveLength(1);
    hub.reconnect();
    vi.advanceTimersByTime(BACKOFF_CEILING_MS);
    expect(FakeES.all).toHaveLength(2);
  });

  it("reopens with no cursor on cursor_expired", () => {
    hub.open(1, handlers(), 9);
    FakeES.all[0].listeners.get("cursor_expired")!(new MessageEvent("cursor_expired"));
    expect(FakeES.all[0].closed).toBe(true);
    expect(FakeES.all).toHaveLength(2);
    expect(FakeES.all[1].url).toBe("/api/conversation/threads/1/events/stream");
  });

  it("ignores events from a closed stream", () => {
    const h = handlers();
    hub.open(1, h);
    const old = FakeES.all[0];
    hub.close();
    old.emit("assistant.delta", { id: 1 });
    expect(h.onEvent).not.toHaveBeenCalled();
  });

  it("backoff stays within 50–100 % of a 30 s ceiling", () => {
    expect(backoff(0, () => 0)).toBe(500);
    expect(backoff(0, () => 1)).toBe(1000);
    expect(backoff(20, () => 1)).toBe(BACKOFF_CEILING_MS);
  });
});

describe("assertPanelModule", () => {
  const ok = { contractVersion: 1, id: "x", routes: [{ path: "/x", load: async () => ({ default: () => null }) }], availability: { probe: "/api/x/ping" } };
  it("accepts a valid module", () => expect(assertPanelModule("x", ok)).toBe(ok));
  it.each([
    [{ ...ok, contractVersion: 2 }, /contractVersion/],
    [{ ...ok, id: "y" }, /directory/],
    [{ ...ok, routes: [] }, /no routes/],
    [{ ...ok, availability: { probe: "/api/other/ping" } }, /probe/],
  ])("names a bad module", (m, msg) => {
    expect(() => assertPanelModule("x", m)).toThrow(RegistryContractError);
    expect(() => assertPanelModule("x", m)).toThrow(msg);
  });
});

describe("assertPanelModule jobLink", () => {
  const base = { contractVersion: 1, id: "x", routes: [{ path: "/x", load: async () => ({ default: () => null }) }], availability: { probe: "/api/x/ping" } };
  const link = { label: "Open x", api: "/api/x/jobs/{job}", to: "/x/{id}" };
  it("accepts a link under the module's own prefix", () => {
    const m = { ...base, jobLink: link };
    expect(assertPanelModule("x", m)).toBe(m);
  });
  it.each([
    [{ api: "/api/other/jobs/{job}" }, /api must be a GET under \/api\/x\//],
    [{ api: "/api/x/../admin/{job}" }, /api must be a GET under/],
    [{ api: "/api/x/jobs" }, /\{job\} once/],
    [{ api: "/api/x/{job}/{job}" }, /\{job\} once/],
    [{ api: "api/x/jobs/{job}" }, /api must start with one \//],
    [{ to: "x/{id}" }, /to must start with one \//],
    [{ to: "//evil.example/{id}" }, /to must start with one \//],
    [{ to: "/x/{id}?a=1" }, /to must not hold/],
    [{ api: "/api/x/jobs/{job}#f" }, /api must not hold/],
    [{ to: "/x\\{id}" }, /to must not hold/],
    [{ label: "" }, /label/],
    [{ api: "/api/x/jobs/{job}/../current" }, /api must keep \{job\} as one whole path segment/],
    [{ to: "/x/{id}/../all" }, /to must keep \{id\} as one whole path segment/],
    [{ to: "/x/job-{id}" }, /to must keep \{id\} as one whole path segment/],
    [{ api: "/api/x/{job}/../%7Bjob%7D" }, /api must keep \{job\} as one whole path segment/],
    [{ to: "/x/{id}/../%7Bid%7D" }, /to must keep \{id\} as one whole path segment/],
    [{ api: "/api/x/{job}/../{jo\tb}" }, /api must keep \{job\} as one whole path segment/],
    [{ to: "/x/{id}/../{i\nd}" }, /to must keep \{id\} as one whole path segment/],
  ])("rejects %j", (patch, msg) => {
    expect(() => assertPanelModule("x", { ...base, jobLink: { ...link, ...patch } })).toThrow(msg);
  });
  it("rejects a slot inside the module segment, which only id 1 would keep under the prefix", () => {
    const x1 = { ...base, id: "x1", availability: { probe: "/api/x1/ping" } };
    expect(() => assertPanelModule("x1", { ...x1, jobLink: { ...link, api: "/api/x{job}/jobs" } }))
      .toThrow(/api must keep \{job\} as one whole path segment after \/api\/x1\//);
  });
});

describe("assertPanelModule toolsetAction", () => {
  const base = { contractVersion: 1, id: "x", routes: [{ path: "/x", load: async () => ({ default: () => null }) }], availability: { probe: "/api/x/ping" } };
  const action = { label: "Refresh", prefix: "conn_", api: "/api/x/by/{key}/sync" };
  it("accepts an action under the module's own prefix", () => {
    const m = { ...base, toolsetAction: action };
    expect(assertPanelModule("x", m)).toBe(m);
  });
  it.each([
    [{ label: "" }, /label/],
    [{ prefix: "conn" }, /prefix/],
    [{ api: "/api/other/{key}" }, /under \/api\/x\//],
    [{ api: "/api/x/by/sync" }, /\{key\} once/],
    [{ api: "/api/x/{key}/../{key}" }, /\{key\} once/],
    [{ api: "/api/x/by/{key}?a=1" }, /under \/api\/x\//],
    [{ api: "/api/x/by/k-{key}" }, /one whole path segment/],
    [{ api: "/api/x/{key}/../../admin" }, /one whole path segment/],
  ])("rejects %j", (patch, msg) => {
    expect(() => assertPanelModule("x", { ...base, toolsetAction: { ...action, ...patch } })).toThrow(msg);
  });
});
