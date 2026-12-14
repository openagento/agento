import { act, fireEvent, render, renderHook, screen, within } from "@testing-library/react";
import { Route, Routes } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { hub, queryClient as qc, type StreamEvent, type StreamHandlers } from "@agento/api";
import { switchLanguage } from "../../../../../frontend/panel/src/catalogStore";
import { SessionI18n } from "../../../../../frontend/panel/src/I18n";
import {
  Providers as wrapper, renderInLocale, servedCatalog, sessionLocale, stubApi, teardown,
} from "../../../../../frontend/panel/src/routes/admin/testing";
import ConversationsPage, { Composer, Rail, View } from "./ConversationsPage";
import { IDLE_POLL_MS, RUN_POLL_MS, type Message } from "./model";
import { MAX_EVENTS } from "./timeline";

// The cap's rules are proven in timeline.test.ts; a small cap keeps the screen tests from
// rendering 15 000 rows.
vi.mock("./timeline", async (actual) => {
  const m = await actual<typeof import("./timeline")>();
  return { ...m, MAX_EVENTS: 50, TimelineStore: class extends m.TimelineStore { constructor() { super(50); } } };
});
import { REFETCH_MS, useConversation } from "./useConversation";

const ev = (kind: string, execution_id: string | null, payload: Record<string, unknown> = {}, id = 1): StreamEvent =>
  ({ id, kind, execution_id, payload, created_at: null });
const page = (events: StreamEvent[], has_older = false) => ({ events, has_older, newest_id: events.at(-1)?.id ?? null });
const thread = (channel = "panel") => ({
  id: 5, agent_view_id: 1, title: null, status: "active", created_at: null, updated_at: null, channel,
  external_ref: null, last_activity_at: null, live: false, runs: [], jobs: [],
});

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
/** Answers like `answer` after the first call, which fails with a 500 — a write that may have committed. */
const failFirst = (answer: unknown) => {
  let failed = false;
  return () => (failed ? answer : (failed = true, json({ error: "boom" }, 500)));
};

function captureHub() {
  const opened: { handlers: StreamHandlers; after?: number }[] = [];
  vi.spyOn(hub, "open").mockImplementation((_id, handlers, after) => { opened.push({ handlers, after }); });
  return opened;
}

afterEach(() => { teardown(); vi.restoreAllMocks(); vi.useRealTimers(); });

describe("useConversation", () => {
  it("opens the stream after the newest page's id; a frame merges once; a persisted kind refetches over REST", async () => {
    vi.useFakeTimers();
    const opened = captureHub();
    const api = await stubApi({
      "/api/conversation/threads/5/timeline": () => page([ev("message.created", null, { content: "hi" }, 7)]),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    const setData = vi.spyOn(qc, "setQueryData");
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    const { result } = renderHook(() => useConversation(5), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(opened).toHaveLength(1);
    expect(opened[0].after).toBe(7);
    const before = api.calls("GET", "/api/conversation/threads/5/messages").length;

    act(() => {
      opened[0].handlers.onEvent(ev("assistant.text", "e", { text: "live" }, 8));
      opened[0].handlers.onEvent(ev("assistant.text", "e", { text: "live" }, 8));
    });
    expect(result.current.store.events().map((e) => e.id)).toEqual([7, 8]);

    // Events spread over the window share one refetch; the list is left to its own poll.
    act(() => { opened[0].handlers.onEvent(ev("assistant.message", "e", {}, 9)); });
    await act(async () => { await vi.advanceTimersByTimeAsync(REFETCH_MS / 2); });
    act(() => { opened[0].handlers.onEvent(ev("job.claimed", "e", {}, 10)); });
    await act(async () => { await vi.advanceTimersByTimeAsync(REFETCH_MS / 2 + 10); });
    expect(api.calls("GET", "/api/conversation/threads/5/messages").length).toBe(before + 1);
    await act(async () => { await vi.advanceTimersByTimeAsync(REFETCH_MS); });
    expect(api.calls("GET", "/api/conversation/threads/5/messages").length).toBe(before + 1);
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["threads"] });
    expect(setData).not.toHaveBeenCalled();
  });

  it("polls every 10 s while a run is in flight and 30 s after", async () => {
    vi.useFakeTimers();
    captureHub();
    const row = (job_state: Message["job_state"]): Message => ({
      id: 1, role: "user", content: "hi", client_message_id: null, job_id: 1, job_state, created_at: null,
      blocked: false, blocked_reason: null,
    });
    let rows = [row("published")];
    const api = await stubApi({
      "/api/conversation/threads/9/timeline": () => page([]),
      "/api/conversation/threads/9/messages": () => rows,
      "/api/conversation/threads/9": () => thread(),
    });
    const n = () => api.calls("GET", "/api/conversation/threads/9/messages").length;
    const { unmount } = renderHook(() => useConversation(9), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(n()).toBe(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(RUN_POLL_MS); });
    expect(n()).toBe(2);
    rows = [row("terminal")];
    await act(async () => { await vi.advanceTimersByTimeAsync(RUN_POLL_MS); });
    expect(n()).toBe(3);
    await act(async () => { await vi.advanceTimersByTimeAsync(RUN_POLL_MS); });
    expect(n()).toBe(3);
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_POLL_MS - RUN_POLL_MS); });
    expect(n()).toBe(4);

    const close = vi.spyOn(hub, "close");
    unmount();
    expect(close).toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_POLL_MS * 2); });
    expect(n()).toBe(4);
  });
});

describe("useConversation REST fallback", () => {
  it("with the stream down, a poll tick pages forward from the newest event and refetches the runs", async () => {
    vi.useFakeTimers();
    captureHub();
    const run = (status: string) => ({ ...thread(), runs: [{ execution_id: "x", job_id: 3, attempt: 1, status, started_at: null,
      finished_at: null, type: "conversation", harness: "claude", model: "m", input_tokens: 1, output_tokens: 2 }] });
    let detail = run("running");
    let replay: StreamEvent[] = [];
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([ev("run.started", "x", { job_id: 3 }, 4)]),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => detail,
      "GET /api/conversation/threads/5/events?after=4": () => replay,
      "GET /api/conversation/threads/5/events?after=6": () => [],
    });
    const { result } = renderHook(() => useConversation(5), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    replay = [ev("assistant.message", "x", { message_id: 1, content: "Done." }, 5), ev("run.finished", "x", { outcome: "succeeded" }, 6)];
    detail = run("succeeded");
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_POLL_MS); });
    expect(result.current.store.events().map((e) => e.id)).toEqual([4, 5, 6]);
    expect(result.current.thread.data?.runs[0].status).toBe("succeeded");
  });

  it("the replay cursor moves only by replay pages: a reconnect page merged meanwhile skips nothing", async () => {
    const opened = captureHub();
    let newest = [ev("run.started", "x", {}, 4)];
    let release!: (events: StreamEvent[]) => void;
    const asked: string[] = [];
    await stubApi({
      "/api/conversation/threads/5/events": (_b: unknown, u: URL) => {
        asked.push(u.search);
        if (u.search === "?after=4") return new Promise<StreamEvent[]>((r) => { release = r; });
        return u.search === "?after=6" ? [ev("assistant.text", "x", { text: "c" }, 7)] : [];
      },
      "/api/conversation/threads/5/timeline": () => page(newest),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    const { result } = renderHook(() => useConversation(5), { wrapper });
    await vi.waitFor(() => expect(asked).toEqual(["?after=4"]));
    // A reconnect merges the newest page while that replay is in flight.
    newest = [ev("assistant.text", "x", { text: "z" }, 50)];
    await act(async () => { opened[0].handlers.onResync(); opened[0].handlers.onResync(); });
    await vi.waitFor(() => expect(result.current.store.newestId()).toBe(50));
    await act(async () => { release([ev("assistant.text", "x", { text: "a" }, 5), ev("assistant.text", "x", { text: "b" }, 6)]); });
    await vi.waitFor(() => expect(asked).toEqual(["?after=4", "?after=6", "?after=7"]));
    expect(result.current.store.events().map((e) => e.id)).toEqual([4, 5, 6, 7, 50]);
  });

  it("a 409 on the forward page reloads the newest timeline page", async () => {
    vi.useFakeTimers();
    captureHub();
    let newest = [ev("run.started", "x", {}, 4)];
    await stubApi({
      "/api/conversation/threads/5/events": () => json({ error: "cursor_expired" }, 409),
      "/api/conversation/threads/5/timeline": () => page(newest),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    const { result } = renderHook(() => useConversation(5), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    newest = [ev("run.finished", "x", {}, 90)];
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_POLL_MS); });
    expect(result.current.store.events().map((e) => e.id)).toEqual([90]);
  });
});

describe("useConversation while scrolled up", () => {
  it("stops replay paging; following again reloads the newest page and moves the cursor to it", async () => {
    vi.useFakeTimers();
    captureHub();
    let newest = [ev("run.started", "x", {}, 4)];
    const api = await stubApi({
      "/api/conversation/threads/5/timeline": () => page(newest),
      "GET /api/conversation/threads/5/events?after=4": () => [],
      "GET /api/conversation/threads/5/events?after=90": () => [],
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    const { result } = renderHook(() => useConversation(5), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    const replays = api.calls("GET", "/api/conversation/threads/5/events").length;
    act(() => { result.current.store.follow(false); });
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_POLL_MS); });
    expect(api.calls("GET", "/api/conversation/threads/5/events").length).toBe(replays);

    newest = [ev("run.finished", "x", {}, 90)];
    await act(async () => { result.current.resume(); await vi.advanceTimersByTimeAsync(10); });
    expect(result.current.store.events().map((e) => e.id)).toEqual([90]);
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_POLL_MS); });
    expect(api.fetchMock.mock.calls.map(([u]) => String(u)).filter((u) => u.includes("/events")).at(-1)).toContain("after=90");
  });
});

describe("useConversation idle reconcile", () => {
  it("after a terminal-only snapshot, a turn whose events were missed shows within 30 s", async () => {
    vi.useFakeTimers();
    captureHub();
    const row = (id: number, content: string, job_state: Message["job_state"]): Message => ({
      id, role: "user", content, client_message_id: null, job_id: 1, job_state, created_at: null,
      blocked: false, blocked_reason: null,
    });
    let rows = [row(1, "hi", "terminal")];
    await stubApi({
      "/api/conversation/threads/11/timeline": () => page([]),
      "/api/conversation/threads/11/messages": () => rows,
      "/api/conversation/threads/11": () => thread(),
    });
    const { result } = renderHook(() => useConversation(11), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(result.current.messages.data).toHaveLength(1);
    rows = [row(1, "hi", "terminal"), row(2, "new turn", "published")];
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_POLL_MS); });
    expect(result.current.messages.data?.map((m) => m.content)).toEqual(["hi", "new turn"]);
  });
});

/** jsdom has no layout: each list item is 100 px high, the box shows 100 px. */
function layout(box: HTMLElement) {
  let top = 0;
  Object.defineProperty(box, "clientHeight", { configurable: true, get: () => 100 });
  Object.defineProperty(box, "scrollHeight", { configurable: true, get: () => box.querySelectorAll("li").length * 100 });
  Object.defineProperty(box, "scrollTop", { configurable: true, get: () => top, set: (v: number) => { top = v; } });
}

const user = (id: number) => ev("message.created", null, { content: `m${id}` }, id);

describe("the thread view", () => {
  it("follows new events at the bottom; scrolled up, it counts them in a button that resumes following", async () => {
    const opened = captureHub();
    let newest = [user(1), user(2)];
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page(newest),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("region", { name: "Timeline" });
    layout(box);

    act(() => { opened[0].handlers.onEvent(user(3)); });
    expect(box.scrollTop).toBe(300);

    box.scrollTop = 0;
    fireEvent.scroll(box);
    act(() => { opened[0].handlers.onEvent(user(4)); opened[0].handlers.onEvent(user(5)); });
    expect(box.scrollTop).toBe(0);
    expect(screen.queryByText("m4")).toBeNull();
    newest = [1, 2, 3, 4, 5].map(user);
    fireEvent.click(screen.getByRole("button", { name: "2 new events ↓" }));
    await screen.findByText("m5");
    expect(box.scrollTop).toBe(500);
    expect(screen.queryByRole("button", { name: /new events/ })).toBeNull();

    // A reconnect never scrolls.
    box.scrollTop = 0;
    fireEvent.scroll(box);
    act(() => { opened[0].handlers.onState("reconnecting"); opened[0].handlers.onState("live"); });
    expect(box.scrollTop).toBe(0);
  });

  it("an older page shows from where Load older was clicked: the viewport does not move", async () => {
    captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([user(10), user(11)], true),
      "GET /api/conversation/threads/5/timeline?before=10": () => page([user(8), user(9)], false),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("region", { name: "Timeline" });
    layout(box);
    box.scrollTop = 0;
    fireEvent.scroll(box);

    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    await screen.findByText("m8");
    expect(box.scrollTop).toBe(0);
    expect(box.querySelector("li")).toHaveTextContent("m8");
    expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
  });

  it("a channel thread has no composer and shows the run's trigger", async () => {
    captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([
        ev("run.started", "x", { job_id: 3, source: "jira", prompt: "PROJ-1 is due" }, 1),
        ev("assistant.message", "x", { content: "Done." }, 2),
      ]),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread("jira"),
    });
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByText("Read-only: this conversation comes from jira.")).toBeInTheDocument();
    expect(screen.getByText("PROJ-1 is due")).toBeInTheDocument();
    expect(await screen.findByText("Done.")).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "Message" })).toBeNull();
  });

  it("with run details the info icon names harness, provider, credential and model; Archive is in the row menu", async () => {
    captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([]),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => ({ ...thread(), run_details: true, runs: [{ execution_id: "x", attempt: 1,
        status: "failed", started_at: null, finished_at: null, harness: "codex", provider: "openai",
        credential: "team-1", model: "gpt-x" }] }),
    });
    render(<View threadId={5} />, { wrapper });
    // The header keeps one overflow menu (U9), not a row of icons.
    fireEvent.click(await screen.findByRole("button", { name: "Conversation actions" }));
    expect(await screen.findByRole("menuitem", { name: "Archive" })).toBeInTheDocument();
    expect(await screen.findByText("codex · openai")).toBeInTheDocument();
    expect(screen.getByText("team-1")).toBeInTheDocument();
    expect(screen.getByText("gpt-x")).toBeInTheDocument();
  });

  it("a refused stream offers Reconnect in the SAME menu, and the badge stays visible", async () => {
    const opened = captureHub();
    const reconnect = vi.spyOn(hub, "reconnect").mockImplementation(() => {});
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([]),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    render(<View threadId={5} />, { wrapper });
    await vi.waitFor(() => expect(opened).toHaveLength(1));
    act(() => { opened[0].handlers.onState("refused"); });

    expect(await screen.findByRole("status")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Conversation actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Reconnect" }));
    expect(reconnect).toHaveBeenCalled();
  });

});

describe("a channel turn", () => {
  const at = (e: StreamEvent, created_at: string) => ({ ...e, created_at });
  const clocks = (value: string) => document.querySelectorAll(`time[datetime="${value}"]`).length;
  const ASKED = "2026-12-10T09:00:40.000000Z";
  const channelThread = (events: StreamEvent[], older?: () => unknown) => stubApi({
    "/api/conversation/threads/5/timeline": () => page(events, older !== undefined),
    ...(older ? { "GET /api/conversation/threads/5/timeline?before=5": older } : {}),
    "/api/conversation/threads/5/messages": () => [],
    "/api/conversation/threads/5": () => thread("jira"),
  });
  const trigger = (extra: Record<string, unknown> = {}) =>
    at(ev("run.started", "x", { job_id: 3, attempt: 1, source: "jira", prompt: "PROJ-1 is due", queued_at: ASKED, ...extra }, 2),
      "2026-12-10T09:01:00.000000Z");

  it.each([
    ["alone", [], 2],
    ["after an ask of the same minute", [at(user(1), "2026-12-10T09:00:10.000000Z")], 1],
    ["after an ask of another minute", [at(user(1), "2026-12-10T08:59:10.000000Z")], 2],
  ])("shows when the channel asked, on its own line unless the line above says the same minute: %s",
    async (_, before, shown) => {
      captureHub();
      await channelThread([...before, trigger()]);
      render(<View threadId={5} />, { wrapper });
      await screen.findByText("PROJ-1 is due");
      expect(clocks(ASKED)).toBe(shown);
    });

  it("a run whose start is on an older page says so; Load older puts the trigger in its place", async () => {
    captureHub();
    await channelThread([ev("tool.completed", "x", { job_id: 3, tool_name: "Bash", data: { call_id: "c" } }, 5)],
      () => page([trigger({ job_id: undefined })], false));
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByText("The beginning of this run is not loaded. Load older events to see it.")).toBeInTheDocument();
    expect(screen.queryByText(/^From jira/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    expect(await screen.findByText("PROJ-1 is due")).toBeInTheDocument();
    expect(screen.queryByText(/beginning of this run/)).toBeNull();
  });

  it("Load older scrolls to what it added when a tall retained row hides it", async () => {
    const opened = captureHub();
    await channelThread([ev("tool.completed", "x", { tool_name: "Bash", data: { call_id: "c" } }, 5)],
      () => page([ev("assistant.message", "x", { message_id: 1, content: "Older note." }, 3)], true));
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("region", { name: "Timeline" });
    layout(box);
    // Each row of the timeline is 100 px; the run-start placeholder is 1000 px.
    const rows = () => [...(box.querySelector("ol[aria-live]")?.children ?? [])];
    const height = (row: Element) => (row.textContent?.includes("beginning of this run") ? 1000 : 100);
    const above = (at: number) => rows().slice(0, at).reduce((sum, row) => sum + height(row), 0);
    Object.defineProperty(box, "clientHeight", { configurable: true, get: () => 300 });
    Object.defineProperty(box, "scrollHeight", { configurable: true, get: () => above(rows().length) });
    let top = 0; // the browser clamps scrollTop to the content
    Object.defineProperty(box, "scrollTop", { configurable: true, get: () => top,
      set: (v: number) => { top = Math.max(0, Math.min(v, box.scrollHeight - box.clientHeight)); } });
    const rect = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      const at = rows().indexOf(this);
      return { top: at < 0 ? 0 : above(at) - box.scrollTop } as DOMRect;
    });
    box.scrollTop = 0;
    fireEvent.scroll(box);
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    await screen.findByText("Older note.");
    expect(box.scrollTop).toBe(900); // the note's top (1000), clamped to the bottom of 1200 px
    // The reveal's own scroll event (at the bottom) does not resume following: a live event
    // is counted, and the older page stays.
    fireEvent.scroll(box);
    act(() => { opened[0].handlers.onEvent(user(13)); });
    expect(screen.getByRole("button", { name: "1 new event ↓" })).toBeInTheDocument();
    expect(screen.getByText("Older note.")).toBeInTheDocument();
    rect.mockRestore();
  });

  it("an empty last page says the start is not available and hides Load older at once", async () => {
    captureHub();
    await channelThread([ev("tool.completed", "x", { tool_name: "Bash", data: { call_id: "c" } }, 5)], () => page([], false));
    render(<View threadId={5} />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Load older" }));
    expect(await screen.findByText("The beginning of this run is not available.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
  });

  it.each([
    ["the thread", null, 409, "Older events were removed."],
    ["the thread", null, 500, null],
    ["a sub-agent job", 3, 409, "Older events were removed."],
    ["a sub-agent job", 3, 500, null],
  ])("a failed older page shows its error and keeps the viewport in %s view (job %s, status %i)", async (_, job, status, text) => {
    captureHub();
    await channelThread([ev("tool.completed", "x", { tool_name: "Bash", data: { call_id: "c" } }, 5)],
      () => json({ error: "boom" }, status));
    render(<View threadId={5} job={job} />, { wrapper });
    const box = await screen.findByRole("region", { name: "Timeline" });
    layout(box);
    // 50 px of overflow: at the top the reader is still within the follow distance.
    Object.defineProperty(box, "clientHeight", { configurable: true, get: () => box.scrollHeight - 50 });
    box.scrollTop = 0;
    fireEvent.scroll(box);
    fireEvent.click(await screen.findByRole("button", { name: "Load older" }));
    const alert = await screen.findByRole("alert");
    if (text) expect(alert).toHaveTextContent(text);
    expect(box.scrollTop).toBe(0);
  });

  it("counts the loaded attempts it does not show", async () => {
    captureHub();
    await channelThread([trigger(), at(ev("run.started", "y", { job_id: 3, attempt: 2, source: "jira" }, 3), "2026-12-10T09:02:00.000000Z")]);
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByText("1 earlier attempt is not shown.")).toBeInTheDocument();
  });
});

describe("Load older and following", () => {
  /** `height`: the viewport's; each item is 100 px. */
  async function loaded(height: number, older: StreamEvent[], hasOlder = false) {
    const opened = captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([user(10), user(11)], true),
      "GET /api/conversation/threads/5/timeline?before=10": () => page(older, hasOlder),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("region", { name: "Timeline" });
    layout(box);
    Object.defineProperty(box, "clientHeight", { configurable: true, get: () => height });
    act(() => { opened[0].handlers.onEvent(user(12)); });
    box.scrollTop = Math.max(0, box.scrollHeight - height); // the browser clamps it
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    return { box, live: (e: StreamEvent) => act(() => { opened[0].handlers.onEvent(e); }) };
  }

  it("a timeline that still fits does not jump past what it loaded, and keeps following", async () => {
    const { box, live } = await loaded(1000, [user(8), user(9)]);
    await screen.findByText("m8");
    expect(box.scrollTop).toBe(0);
    live(user(13));
    expect(screen.getByText("m13")).toBeInTheDocument();
  });

  it.each([350, 450])("a timeline the page made scrollable stops following (viewport %i px of 500): a live event is counted, the top stays", async (height) => {
    const { box, live } = await loaded(height, [user(8), user(9)]);
    await screen.findByText("m8");
    live(user(13));
    expect(box.scrollTop).toBe(0);
    expect(screen.getByRole("button", { name: "1 new event ↓" })).toBeInTheDocument();
  });

  it("a page of events already held changes nothing: a live event still jumps to the bottom", async () => {
    const { box, live } = await loaded(100, [user(10)], true);
    await vi.waitFor(() => expect(screen.getByRole("button", { name: "Load older" })).toBeEnabled());
    live(user(13));
    expect(box.scrollTop).toBe(400);
  });
});

describe("the cap while reading history", () => {
  it("scrolled up, live events are counted and the history stays; following again reloads the newest page", async () => {
    const opened = captureHub();
    let newest = Array.from({ length: MAX_EVENTS }, (_, i) => user(1001 + i));
    const api = await stubApi({
      "/api/conversation/threads/5/timeline": () => page(newest, true),
      "GET /api/conversation/threads/5/timeline?before=1001": () => page([user(999), user(1000)], false),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("region", { name: "Timeline" });
    layout(box);
    box.scrollTop = 0;
    fireEvent.scroll(box);
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    const read = await screen.findByText("m999");
    expect(box.scrollTop).toBe(0);

    // Two live runs while scrolled up: counted, not held.
    const live = Array.from({ length: 2 * MAX_EVENTS }, (_, i) => user(1001 + MAX_EVENTS + i));
    act(() => { live.forEach((e) => opened[0].handlers.onEvent(e)); });
    expect(screen.getByText("m999")).toBe(read);
    expect(box.scrollTop).toBe(0);
    expect(box.querySelectorAll("li")).toHaveLength(MAX_EVENTS + 2);

    newest = live.slice(-MAX_EVENTS);
    const reloads = api.calls("GET", "/api/conversation/threads/5/timeline").length;
    fireEvent.click(screen.getByRole("button", { name: `${2 * MAX_EVENTS} new events ↓` }));
    await screen.findByText(`m${live.at(-1)!.id}`);
    expect(api.calls("GET", "/api/conversation/threads/5/timeline").length).toBe(reloads + 1);
    expect(screen.queryByText("m999")).toBeNull();
    const shown = [...box.querySelectorAll("li")].map((li) => Number(li.textContent!.match(/m(\d+)/)![1]));
    expect(shown).toEqual(newest.map((e) => e.id));
  });
});

describe("a reload held while the operator scrolls up again", () => {
  /** The newest page resolves at once until `hold` is set; then it waits for `release`. */
  async function held(events409: () => boolean) {
    let newest = [user(10), user(11)];
    let hold = false;
    let release: (() => void) | null = null;
    await stubApi({
      "/api/conversation/threads/5/events": () => (events409() ? json({ error: "cursor_expired" }, 409) : []),
      "GET /api/conversation/threads/5/timeline?before=10": () => page([user(8), user(9)]),
      "/api/conversation/threads/5/timeline": async () => {
        const body = page(newest, true);
        if (hold) { hold = false; await new Promise<void>((r) => { release = r; }); }
        return body;
      },
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
    });
    return {
      setNewest: (e: StreamEvent[]) => { newest = e; },
      hold: () => { hold = true; },
      held: () => release !== null,
      release: async () => { await act(async () => { release!(); }); },
    };
  }

  async function scrollUpAndLoadOlder(box: HTMLElement) {
    box.scrollTop = 0;
    fireEvent.scroll(box);
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    await screen.findByText("m8");
    expect(box.scrollTop).toBe(0);
  }

  async function expectUnchanged(box: HTMLElement, opened: { handlers: StreamHandlers }[], net: Awaited<ReturnType<typeof held>>) {
    await net.release();
    expect(screen.getByText("m8")).toBeInTheDocument();
    expect(box.scrollTop).toBe(0);
    // Still behind: a live event is counted, not shown.
    act(() => { opened[0].handlers.onEvent(user(13)); });
    expect(screen.queryByText("m13")).toBeNull();
    // A later resume still resets to the newest page.
    net.setNewest([10, 11, 12, 13].map(user));
    fireEvent.click(screen.getByRole("button", { name: /new events? ↓/ }));
    await screen.findByText("m13");
    expect(screen.queryByText("m8")).toBeNull();
  }

  it("a delayed resume reload does nothing", async () => {
    const opened = captureHub();
    const net = await held(() => false);
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("region", { name: "Timeline" });
    layout(box);
    box.scrollTop = 0;
    fireEvent.scroll(box);
    act(() => { opened[0].handlers.onEvent(user(12)); });
    net.hold();
    fireEvent.click(screen.getByRole("button", { name: "1 new event ↓" }));
    await vi.waitFor(() => expect(net.held()).toBe(true));
    await scrollUpAndLoadOlder(box);
    await expectUnchanged(box, opened, net);
  });

  it("a delayed 409 reload does nothing", async () => {
    const opened = captureHub();
    let expired = false;
    const net = await held(() => expired);
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("region", { name: "Timeline" });
    layout(box);
    expired = true;
    net.hold();
    await act(async () => { await qc.invalidateQueries({ queryKey: ["messages", 5] }); });
    await vi.waitFor(() => expect(net.held()).toBe(true));
    await scrollUpAndLoadOlder(box);
    await expectUnchanged(box, opened, net);
  });
});

describe("the thread view, history and triggers", () => {
  const msg = (id: number, role: "user" | "assistant", content: string): Message => ({
    id, role, content, client_message_id: null, job_id: null, job_state: null, created_at: "2026-01-01T00:00:00Z",
    blocked: false, blocked_reason: null,
  });

  it("shows retained messages whose events were pruned, and never twice", async () => {
    captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([ev("message.created", null, { message_id: 3, role: "user", content: "kept" }, 50)]),
      "/api/conversation/threads/5/messages": () => [msg(1, "user", "old question"), msg(2, "assistant", "old answer"), msg(3, "user", "kept")],
      "/api/conversation/threads/5": () => thread(),
    });
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByText("old question")).toBeInTheDocument();
    expect(await screen.findByText("old answer")).toBeInTheDocument();
    expect(screen.getAllByText("kept")).toHaveLength(1);
    expect(screen.queryByText("No messages yet")).toBeNull();
  });

  it("a channel trigger names who asked; a user turn names its author when it is not the reader", async () => {
    captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([
        ev("run.started", "x", { job_id: 3, source: "jira", reference_id: "PROJ-1", prompt: "PROJ-1 is due" }, 1),
        ev("assistant.message", "x", { content: "Done." }, 2),
      ]),
      "/api/conversation/threads/5/messages": () => [{ ...msg(7, "user", "from bob"), author: "bob" }, { ...msg(8, "user", "from me"), author: "ann" }],
      "/api/conversation/threads/5": () => ({ ...thread("jira"), runs: [{ execution_id: "x", attempt: 1, status: "succeeded",
        started_at: null, finished_at: null, requester: "Ann Smith" }] }),
    });
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByText("From jira · PROJ-1 · by Ann Smith")).toBeInTheDocument();
    expect(screen.getByText("bob")).toBeInTheDocument();
    // The reader's own message carries no name.
    expect(screen.queryByText("ann")).toBeNull();
  });

  it("an empty timeline still shows the messages", async () => {
    captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([]),
      "/api/conversation/threads/5/messages": () => [msg(1, "user", "old question")],
      "/api/conversation/threads/5": () => thread(),
    });
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByText("old question")).toBeInTheDocument();
    expect(screen.queryByText("No messages yet")).toBeNull();
  });

  it("a channel run shows the trigger from run.finished when run.started had none, in place", async () => {
    const opened = captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([ev("run.started", "x", { job_id: 3, source: "jira" }, 1)]),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread("jira"),
    });
    render(<View threadId={5} />, { wrapper });
    const sep = (await screen.findByText("From jira")).closest("li")!;
    act(() => { opened[0].handlers.onEvent(ev("run.finished", "x", { job_id: 3, outcome: "succeeded", prompt: "PROJ-2 is due" }, 2)); });
    expect(screen.getByText("PROJ-2 is due")).toBeInTheDocument();
    expect(screen.getByText("PROJ-2 is due").closest("li")).toBe(sep);
  });

  it("a follow-up that resumes a session says so instead of the source", async () => {
    captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([ev("run.started", "x", { job_id: 4, source: "jira", type: "followup", resume_job_id: 3 }, 1)]),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread("jira"),
    });
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByText("Follow-up · resumes #3")).toBeInTheDocument();
  });
});

describe("sub-agents in the timeline", () => {
  const started = (id: number, x: string, job: number, extra: Record<string, unknown> = {}) =>
    ev("run.started", x, { job_id: job, attempt: 1, max_attempts: 3, depth: 0, parent_job_id: null, source: "jira", ...extra }, id);
  const finished = (id: number, x: string, job: number) => ev("run.finished", x, { job_id: job, attempt: 1, outcome: "succeeded" }, id);
  const routes = (events: StreamEvent[], runs: unknown[] = []) => ({
    "/api/conversation/threads/5/timeline": () => page(events),
    "/api/conversation/threads/5/messages": () => [],
    "/api/conversation/threads/5": () => ({ ...thread("jira"), run_details: true, runs }),
  });

  it("a channel thread with a running turn shows Stop too: it has no user message", async () => {
    captureHub();
    const api = await stubApi({
      ...routes([started(1, "p", 10)]),
      "/api/conversation/threads/5": () => ({ ...thread("jira"), runs: [], stoppable: true }),
      "POST /api/conversation/threads/5/stop": { job_id: 10, status: "DEAD" },
    });
    render(<View threadId={5} />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Stop" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/stop")).toHaveLength(1));
  });

  it("a child job is a collapsed card in its parent's turn: number, view, harness, state; open, its answer", async () => {
    captureHub();
    await stubApi(routes([
      started(1, "p", 10),
      started(2, "c", 11, { depth: 1, parent_job_id: 10, agent_view: "reviewer" }),
      ev("assistant.message", "c", { message_id: 9, content: "Two findings." }, 3),
      finished(4, "c", 11),
    ], [{ execution_id: "c", attempt: 1, status: "succeeded", started_at: null, finished_at: null, harness: "claude" }]));
    render(<View threadId={5} />, { wrapper });
    const card = await screen.findByRole("button", { name: /Sub-agent #11 · reviewer · claude/ });
    expect(card).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText("Succeeded")).toBeInTheDocument();
    // One turn (the parent's trigger), not two.
    expect(screen.getAllByText(/^From jira/)).toHaveLength(1);
    fireEvent.click(card);
    expect(await screen.findByText("Two findings.")).toBeInTheDocument();
  });

  it("opened from the rail, a job shows only its own run: task, items, nested cards; no composer", async () => {
    captureHub();
    await stubApi(routes([
      started(1, "p", 10),
      ev("assistant.message", "p", { message_id: 8, content: "Parent answer." }, 2),
      started(3, "c", 11, { depth: 1, parent_job_id: 10, prompt: "Review it." }),
      started(4, "g", 12, { depth: 2, parent_job_id: 11 }),
      ev("assistant.message", "c", { message_id: 9, content: "Two findings." }, 5),
      finished(6, "c", 11),
    ]));
    render(<View threadId={5} job={11} />, { wrapper });
    expect(await screen.findByText("Two findings.")).toBeInTheDocument();
    expect(screen.getByText("Review it.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Sub-agent #12/ })).toBeInTheDocument();
    expect(screen.queryByText("Parent answer.")).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByRole("link", { name: "Back to the conversation" })).toHaveAttribute("href", "/conversations/5");
  });

  it.each([
    ["with its task", { prompt: "Review it." }],
    ["without run details (no task)", {}],
  ])("a job view counts the earlier attempts it does not show, %s", async (_, extra) => {
    captureHub();
    await stubApi(routes([
      started(1, "p", 10),
      started(2, "c1", 11, { depth: 1, parent_job_id: 10, ...extra }),
      started(3, "c2", 11, { depth: 1, parent_job_id: 10, attempt: 2, ...extra }),
    ]));
    render(<View threadId={5} job={11} />, { wrapper });
    expect(await screen.findByText("1 earlier attempt is not shown.")).toBeInTheDocument();
  });

  it("a job whose run is not loaded says so", async () => {
    captureHub();
    await stubApi(routes([started(1, "p", 10)]));
    render(<View threadId={5} job={99} />, { wrapper });
    expect(await screen.findByText("This run is not loaded")).toBeInTheDocument();
  });

  it.each([
    ["Running", [], 1],
    ["Succeeded", [{ outcome: "succeeded" }], 1],
    ["Failed", [{ outcome: "failed" }], 3],
    ["Failed", [{ outcome: "dead" }], 1],
    ["Blocked", [{ outcome: "abandoned" }], 1],
    ["Queued", [{ failed: true }], 1],
  ])("a child card says %s (%j, attempt %i of 3)", async (label, ends, attempt) => {
    captureHub();
    const end = ends.map((e: { outcome?: string; failed?: boolean }) => (e.failed
      ? ev("job.failed", "c", { job_id: 11, attempt: 1, kind: "harness" }, 3)
      : ev("run.finished", "c", { job_id: 11, attempt: 1, outcome: e.outcome }, 3)));
    await stubApi(routes([started(1, "p", 10), started(2, "c", 11, { depth: 1, parent_job_id: 10, attempt }), ...end]));
    render(<View threadId={5} />, { wrapper });
    await screen.findByRole("button", { name: /Sub-agent #11/ });
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it("with run details the card says which session it resumes; without, no view, harness or resume", async () => {
    captureHub();
    const events = [started(1, "p", 10), started(2, "c", 11, { depth: 1, parent_job_id: 10, agent_view: "reviewer", resume_job_id: 9 })];
    const runs = [{ execution_id: "c", attempt: 1, status: "running", started_at: null, finished_at: null, harness: "claude" }];
    await stubApi(routes(events, runs));
    const { unmount } = render(<View threadId={5} />, { wrapper });
    expect(await screen.findByRole("button", { name: /Sub-agent #11 · reviewer · claude · resumes #9/ })).toBeInTheDocument();
    unmount();
    teardown();
    captureHub();
    // The server strips `agent_view` and `resume_job_id` from the event without run details;
    // a run row that still names a harness is not shown either.
    const plain = [started(1, "p", 10), started(2, "c", 11, { depth: 1, parent_job_id: 10 })];
    await stubApi({ ...routes(plain, runs), "/api/conversation/threads/5": () => ({ ...thread("jira"), run_details: false, runs }) });
    render(<View threadId={5} />, { wrapper });
    const card = await screen.findByRole("button", { name: /Sub-agent #11/ });
    expect(card.textContent).not.toMatch(/claude|reviewer|resumes/);
  });

  it("a child whose parent run is not loaded names its parent", async () => {
    captureHub();
    await stubApi(routes([started(2, "c", 11, { depth: 1, parent_job_id: 10 })]));
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByRole("button", { name: /Sub-agent #11 of #10/ })).toBeInTheDocument();
    expect(screen.queryByText(/^From jira/)).toBeNull();
  });
});

describe("the chat turn", () => {
  const msg = (id: number, content: string, job_state: Message["job_state"]): Message => ({
    id, role: "user", content, client_message_id: null, job_id: 7, job_state, created_at: null,
    blocked: false, blocked_reason: null,
  });
  const routes = (events: StreamEvent[], rows: () => Message[]) => ({
    "/api/conversation/threads/5/timeline": () => page(events),
    "/api/conversation/threads/5/messages": rows,
    "/api/conversation/threads/5": () => thread(),
  });

  it("a queued turn says Queued; a running tool is one summary line and the status names it", async () => {
    const opened = captureHub();
    let rows = [msg(1, "list files", "pending")];
    await stubApi(routes([ev("message.created", null, { message_id: 1, content: "list files" }, 1)], () => rows));
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByText("Queued…")).toBeInTheDocument();

    rows = [msg(1, "list files", "published")];
    act(() => {
      opened[0].handlers.onEvent(ev("run.started", "x", { job_id: 7, attempt: 1, max_attempts: 3 }, 2));
      opened[0].handlers.onEvent(ev("tool.started", "x", { tool_name: "Bash", data: { call_id: "c1", input: JSON.stringify({ command: "ls -1" }) } }, 3));
    });
    await screen.findByText("Running ls -1…");
    expect(screen.getByRole("button", { name: /Running ls -1/ })).toBeInTheDocument();
    act(() => { opened[0].handlers.onEvent(ev("tool.completed", "x", { tool_name: "Bash", data: { call_id: "c1", output: "a\nb" } }, 4)); });
    expect(screen.getByRole("button", { name: /Ran ls -1/ })).toBeInTheDocument();

    act(() => { opened[0].handlers.onEvent(ev("assistant.partial", "x", { text: "Two fi" }, 5)); });
    expect(screen.getByText("Two fi")).toBeInTheDocument();
  });

  it("a turn that failed on its last attempt shows one error, and Retry re-asks the message", async () => {
    captureHub();
    const api = await stubApi({
      ...routes([
        ev("message.created", null, { message_id: 1, content: "why?" }, 1),
        ev("run.started", "x", { job_id: 7, attempt: 3, max_attempts: 3 }, 2),
        ev("error", "x", { text: "rate limited" }, 3),
        ev("job.failed", "x", { job_id: 7, attempt: 3, kind: "harness" }, 4),
      ], () => [msg(1, "why?", "terminal")]),
      "POST /api/conversation/threads/5/regenerate": {},
    });
    render(<View threadId={5} />, { wrapper });
    expect(await screen.findByText("The agent could not answer.")).toBeInTheDocument();
    expect(screen.getByText("The run failed after 3 of 3 attempts.")).toBeInTheDocument();
    expect(screen.getAllByText("The agent could not answer.")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    // The MESSAGE, not its text: that is what carries the turn's attachments over.
    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/regenerate")).toHaveLength(1));
    expect(api.calls("POST", "/api/conversation/threads/5/regenerate")[0].body).toMatchObject({ message_id: 1 });
  });

  it("Stop ends a running turn; a stopped turn asks for the next message, with no error", async () => {
    captureHub();
    let state: Message["job_state"] = "published";
    let stopped = false;
    const api = await stubApi({
      ...routes([
        ev("message.created", null, { message_id: 1, content: "long task" }, 1),
        ev("run.started", "x", { job_id: 7, attempt: 1, max_attempts: 3 }, 2),
      ], () => [{ ...msg(1, "long task", state), stopped }]),
      "/api/conversation/threads/5": () => ({ ...thread(), stoppable: !stopped }),
      "POST /api/conversation/threads/5/stop": () => { state = "terminal"; stopped = true; return { job_id: 7, status: "DEAD" }; },
    });
    render(<View threadId={5} />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Stop" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/stop")).toHaveLength(1));
    expect(await screen.findByText("Stopped. Write a message to continue.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop" })).not.toBeInTheDocument();
    expect(screen.queryByText("The agent could not answer.")).not.toBeInTheDocument();
  });
});

describe("the run's tool risk (admin only)", () => {
  const risk = (over: Record<string, unknown> = {}) => ({
    v: 1, trifecta: false, tool_coverage: "complete", coverage: "complete", direct: "recorded",
    categories: {}, uncovered: [], notes: [], ...over,
  });
  const TRIFECTA = risk({ trifecta: true, categories: {
    "private-data": ["mail_read"], "untrusted-content": ["web_fetch"], "external-communication": ["mail_send"],
  } });
  const run = (x: string, tool_risk: unknown) => ({ execution_id: x, attempt: 1, status: "succeeded", started_at: null, finished_at: null, tool_risk });
  /** Two turns: job 7 (execution x, "Answer one") and job 8 (execution y, "Answer two"). */
  const routes = (runs: () => unknown[]) => ({
    "/api/conversation/threads/5/timeline": () => page([
      ev("run.started", "x", { job_id: 7, attempt: 1 }, 1), ev("assistant.message", "x", { message_id: 1, content: "Answer one" }, 2),
      ev("run.started", "y", { job_id: 8, attempt: 1 }, 3), ev("assistant.message", "y", { message_id: 2, content: "Answer two" }, 4),
    ]),
    "/api/conversation/threads/5/messages": () => [],
    "/api/conversation/threads/5": () => ({ ...thread(), runs: runs() }),
  });
  const before = (a: Element, b: Element) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

  it("two runs of one thread show different warnings", async () => {
    captureHub();
    await stubApi(routes(() => [run("y", risk({ coverage: "incomplete", uncovered: ["github"] })), run("x", TRIFECTA)]));
    render(<View threadId={5} />, { wrapper });
    const alert = (await screen.findByText("Lethal trifecta")).closest("[role=alert]")!;
    expect(alert).toHaveTextContent("Private data access: mail_read");
    expect(alert).toHaveTextContent("External communication: mail_send");
    const note = screen.getByText("Assessment incomplete");
    expect(before(alert, screen.getByText("Answer one"))).toBe(true);
    expect(before(screen.getByText("Answer one"), note)).toBe(true);
    expect(before(note, screen.getByText("Answer two"))).toBe(true);
    expect(screen.getAllByText(/lethal trifecta/i)).toHaveLength(1);
  });

  it("the same risk again shows compact, a changed risk in full", async () => {
    captureHub();
    const OTHER = risk({ trifecta: true, categories: { ...TRIFECTA.categories, "external-communication": ["mail_send", "jira_add_comment"] } });
    await stubApi({
      ...routes(() => [run("z", OTHER), run("y", TRIFECTA), run("x", TRIFECTA)]),
      "/api/conversation/threads/5/timeline": () => page([
        ev("run.started", "x", { job_id: 7, attempt: 1 }, 1), ev("assistant.message", "x", { message_id: 1, content: "Answer one" }, 2),
        ev("run.started", "y", { job_id: 8, attempt: 1 }, 3), ev("assistant.message", "y", { message_id: 2, content: "Answer two" }, 4),
        ev("run.started", "z", { job_id: 9, attempt: 1 }, 5), ev("assistant.message", "z", { message_id: 3, content: "Answer three" }, 6),
      ]),
    });
    render(<View threadId={5} />, { wrapper });
    await screen.findByText("Answer three");
    const alerts = screen.getAllByText("Lethal trifecta").map((t) => t.closest("[role=alert]")!);
    expect(alerts).toHaveLength(3);
    expect(alerts.map((a) => a.querySelectorAll("li").length)).toEqual([3, 0, 3]);
    expect(alerts[1]).toHaveTextContent("Same risk as the last assessment.");
    expect(alerts[2]).toHaveTextContent("External communication: mail_send, jira_add_comment");
    fireEvent.click(within(alerts[1] as HTMLElement).getByRole("button", { name: "Show tools" }));
    expect(alerts[1]).toHaveTextContent("Private data access: mail_read");
  });

  it("a run with no assessment in between is skipped: the next alert compares with the last assessment", async () => {
    captureHub();
    await stubApi({
      ...routes(() => [run("z", TRIFECTA), run("y", null), run("x", TRIFECTA)]),
      "/api/conversation/threads/5/timeline": () => page([
        ev("run.started", "x", { job_id: 7, attempt: 1 }, 1), ev("assistant.message", "x", { message_id: 1, content: "Answer one" }, 2),
        ev("run.started", "y", { job_id: 8, attempt: 1 }, 3), ev("assistant.message", "y", { message_id: 2, content: "Answer two" }, 4),
        ev("run.started", "z", { job_id: 9, attempt: 1 }, 5), ev("assistant.message", "z", { message_id: 3, content: "Answer three" }, 6),
      ]),
    });
    render(<View threadId={5} />, { wrapper });
    await screen.findByText("Answer three");
    const alerts = screen.getAllByText("Lethal trifecta").map((t) => t.closest("[role=alert]")!);
    expect(alerts.map((a) => a.querySelectorAll("li").length)).toEqual([3, 0]);
    expect(alerts[1]).toHaveTextContent("Same risk as the last assessment.");
  });

  it("no warning for non-admin", async () => {
    captureHub();
    // The server sends `tool_risk` to the admin role only; the screen holds the line as well.
    await stubApi(routes(() => [run("x", TRIFECTA), run("y", risk({ coverage: "error" }))]), ["conversation.run_details"]);
    render(<View threadId={5} />, { wrapper });
    await screen.findByText("Answer two");
    expect(screen.queryByText(/lethal trifecta/i)).not.toBeInTheDocument();
    expect(screen.queryByText("Assessment incomplete")).not.toBeInTheDocument();
  });

  it.each([
    ["a direct MCP server", risk({ coverage: "incomplete", uncovered: ["github", "browser"] }), /github, browser/],
    ["a failed assessment", risk({ tool_coverage: "error", coverage: "error" }), /could not be assessed/],
    ["modules changed", risk({ tool_coverage: "incomplete", coverage: "incomplete", notes: ["modules_changed"] }), /modules changed/],
  ])("incomplete note: %s", async (_name, tool_risk, text) => {
    captureHub();
    await stubApi(routes(() => [run("x", tool_risk)]));
    render(<View threadId={5} />, { wrapper });
    const note = (await screen.findByText("Assessment incomplete")).closest("li")!;
    expect(note.textContent).toMatch(text);
    expect(screen.queryByText(/lethal trifecta/i)).not.toBeInTheDocument();
  });

  it("old run shows nothing", async () => {
    captureHub();
    await stubApi(routes(() => [run("x", null), run("y", undefined)]));
    render(<View threadId={5} />, { wrapper });
    await screen.findByText("Answer two");
    expect(screen.queryByText(/lethal trifecta/i)).not.toBeInTheDocument();
    expect(screen.queryByText("Assessment incomplete")).not.toBeInTheDocument();
  });

  it("pending then recorded on poll without reopening", async () => {
    vi.useFakeTimers();
    captureHub();
    let tool_risk = risk({ coverage: "incomplete", direct: "pending" });
    await stubApi(routes(() => [run("x", tool_risk)]));
    render(<View threadId={5} />, { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.getByText("Assessment incomplete").closest("li")!.textContent).toMatch(/not checked yet/);
    tool_risk = risk();
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_POLL_MS); });
    expect(screen.queryByText("Assessment incomplete")).not.toBeInTheDocument();
  });

  it("possible trifecta shown red with possible wording", async () => {
    captureHub();
    await stubApi(routes(() => [run("x", { ...TRIFECTA, trifecta: "possible", tool_coverage: "incomplete", coverage: "incomplete",
      notes: ["conditional_tools"] })]));
    render(<View threadId={5} />, { wrapper });
    const alert = (await screen.findByText("Possible lethal trifecta")).closest("[role=alert]")!;
    expect(alert).toHaveTextContent("Untrusted content: web_fetch");
    expect(screen.queryByText("Assessment incomplete")).not.toBeInTheDocument();
  });
});

describe("Composer", () => {
  it("Enter sends once; Shift+Enter does not send; busy keeps typing and disables Send", async () => {
    const { fetchMock } = await stubApi({ "POST /api/conversation/threads/3/messages": { message_id: 20, job_id: 21 } });
    fetchMock.mockClear();
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    const { rerender } = render(<Composer threadId={3} busy={false} />, { wrapper });
    const box = screen.getByRole("textbox", { name: "Message" });
    fireEvent.change(box, { target: { value: "hello" } });
    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    expect(fetchMock).not.toHaveBeenCalled();
    fireEvent.keyDown(box, { key: "Enter" });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [url, init] = fetchMock.mock.calls[0] as unknown as [URL, RequestInit];
    expect(String(url)).toContain("/api/conversation/threads/3/messages");
    expect(JSON.parse(String(init.body))).toMatchObject({ content: "hello" });
    // The list refetches: the first message titles the thread on the server (review impl-1 F5).
    await vi.waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["threads"] }));
    rerender(<Composer threadId={3} busy />);
    const busyBox = screen.getByRole("textbox", { name: "Message" });
    expect(busyBox).toBeEnabled();
    fireEvent.change(busyBox, { target: { value: "next" } });
    expect(busyBox).toHaveValue("next");
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
    fireEvent.keyDown(busyBox, { key: "Enter" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("Regenerate and the channel composer", () => {
  const answered = [
    { id: 11, role: "user", content: "pytanie", client_message_id: "c1", job_id: 7,
      job_state: "terminal", created_at: null, blocked: false, blocked_reason: null },
    { id: 12, role: "assistant", content: "odpowiedź", client_message_id: null, job_id: null,
      job_state: null, created_at: null, blocked: false, blocked_reason: null },
  ];

  const created = { message_id: 20, job_id: 21 };

  it("Regenerate names the message, and a retry keeps the same request id", async () => {
    captureHub();
    const api = await stubApi({
      "/api/conversation/threads/5/timeline": () => page([]),
      "/api/conversation/threads/5/messages": () => answered,
      "/api/conversation/threads/5": () => thread(),
      "POST /api/conversation/threads/5/regenerate": failFirst(created),
    });
    render(<View threadId={5} />, { wrapper });

    fireEvent.click(await screen.findByRole("button", { name: "Regenerate" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/regenerate")).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Regenerate" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/regenerate")).toHaveLength(2));

    const sent = api.calls("POST", "/api/conversation/threads/5/regenerate")
      .map((c) => c.body);
    expect(sent[0]).toMatchObject({ message_id: 11 });
    // The failed attempt and its retry are ONE regeneration, not two.
    expect(sent[1].client_message_id).toBe(sent[0].client_message_id);
  });

  it("a send that failed after committing retries with the same request id", async () => {
    captureHub();
    const api = await stubApi({
      "/api/conversation/threads/5/timeline": () => page([]),
      "GET /api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
      "POST /api/conversation/threads/5/messages": failFirst(created),
    });
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("textbox", { name: "Message" });

    fireEvent.change(box, { target: { value: "pytanie" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/messages")).toHaveLength(1));
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Message" }), { key: "Enter" });
    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/messages")).toHaveLength(2));

    const sent = api.calls("POST", "/api/conversation/threads/5/messages")
      .map((c) => c.body);
    // The server may have committed the first one: the retry must replay it, not duplicate it.
    expect(sent[1].client_message_id).toBe(sent[0].client_message_id);
  });

  it("an edited retry is a new submission, with a new request id", async () => {
    captureHub();
    const api = await stubApi({
      "/api/conversation/threads/5/timeline": () => page([]),
      "GET /api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
      "POST /api/conversation/threads/5/messages": failFirst(created),
    });
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("textbox", { name: "Message" });

    fireEvent.change(box, { target: { value: "pytanie" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/messages")).toHaveLength(1));
    fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: "inne pytanie" } });
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Message" }), { key: "Enter" });
    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/messages")).toHaveLength(2));

    const sent = api.calls("POST", "/api/conversation/threads/5/messages")
      .map((c) => c.body);
    // Different text is a different turn: replaying the first id would send the old text.
    expect(sent[1].content).toBe("inne pytanie");
    expect(sent[1].client_message_id).not.toBe(sent[0].client_message_id);
  });

  it("a channel thread shows no Regenerate", async () => {
    captureHub();
    await stubApi({
      "/api/conversation/threads/5/timeline": () => page([]),
      "/api/conversation/threads/5/messages": () => answered,
      "/api/conversation/threads/5": () => ({ ...thread("jira"), external_ref: "AI-7", channel_write: true }),
    });
    render(<View threadId={5} />, { wrapper });
    await screen.findByRole("textbox", { name: "Message" });
    expect(screen.queryByRole("button", { name: "Regenerate" })).toBeNull();
  });

  it("the channel composer appears only with the grant and a reference, and posts the reply", async () => {
    captureHub();
    const routes = {
      "/api/conversation/threads/5/timeline": () => page([]),
      "/api/conversation/threads/5/messages": () => [],
    };
    const detail = (extra: Record<string, unknown>) =>
      ({ ...thread("jira"), external_ref: "AI-7", ...extra });

    for (const missing of [{ channel_write: false }, { channel_write: true, external_ref: null }]) {
      await stubApi({ ...routes, "/api/conversation/threads/5": () => detail(missing) });
      const { unmount } = render(<View threadId={5} />, { wrapper });
      expect(await screen.findByText("Read-only: this conversation comes from jira.")).toBeInTheDocument();
      expect(screen.queryByRole("textbox", { name: "Message" })).toBeNull();
      unmount();
      teardown();
    }

    const api = await stubApi({ ...routes, "/api/conversation/threads/5": () => detail({ channel_write: true }),
      "POST /api/conversation/threads/5/messages": created });
    render(<View threadId={5} />, { wrapper });
    const box = await screen.findByRole("textbox", { name: "Message" });
    fireEvent.change(box, { target: { value: "odpowiedź operatora" } });
    fireEvent.keyDown(box, { key: "Enter" });

    await vi.waitFor(() => expect(api.calls("POST", "/api/conversation/threads/5/messages")).toHaveLength(1));
    expect(api.calls("POST", "/api/conversation/threads/5/messages")[0].body)
      .toMatchObject({ content: "odpowiedź operatora" });
  });
});


describe("the rail", () => {
  const row = (id: number, title: string, extra: Record<string, unknown> = {}) => ({
    id, agent_view_id: 1, title, status: "active", created_at: "2026-10-15T10:00:00Z",
    updated_at: "2026-10-15T10:00:00Z", channel: "panel", external_ref: null,
    last_activity_at: new Date().toISOString(), live: false, pinned: false, ...extra,
  });
  const views = { "/api/agent-views": () => [{ id: 1, code: "ops", label: "Ops" }] };
  /** A plain user (no admin leaf) with these threads; a rename or pin answers with the row. */
  const rail = (rows: unknown[]) => stubApi({ ...views, "/api/conversation/threads": () => rows,
    "PATCH /api/conversation/threads/1": () => rows[0] }, []);

  it("groups a pinned thread above the day groups", async () => {
    await rail([row(1, "Plain"), row(2, "Kept", { pinned: true })]);
    render(<Rail current={null} close={() => {}} />, { wrapper });
    expect(await screen.findByText("Pinned")).toBeInTheDocument();
    const labels = screen.getAllByText(/^(Pinned|Today|Kept|Plain)$/).map((e) => e.textContent);
    expect(labels.indexOf("Kept")).toBeLessThan(labels.indexOf("Plain"));
  });

  it("the search box filters the loaded list by title", async () => {
    await rail([row(1, "Invoice mail"), row(2, "Deploy notes")]);
    render(<Rail current={null} close={() => {}} />, { wrapper });
    expect(await screen.findByText("Deploy notes")).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "Search conversations" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Search conversations" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Search conversations" }), { target: { value: "invo" } });
    expect(screen.getByText("Invoice mail")).toBeInTheDocument();
    expect(screen.queryByText("Deploy notes")).toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: "Search conversations" }), { target: { value: "zzz" } });
    expect(await screen.findByText("No conversation matches that.")).toBeInTheDocument();
  });

  it("the row menu pins the conversation", async () => {
    const api = await rail([row(1, "Invoice mail")]);
    render(<Rail current={null} close={() => {}} />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Conversation actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Pin" }));
    const patch = () => api.calls("PATCH", "/api/conversation/threads/1");
    await vi.waitFor(() => expect(patch()).toHaveLength(1));
    expect(patch()[0].body).toEqual({ pinned: true });
  });

  it("renaming a row PATCHes the title", async () => {
    const api = await rail([row(1, "Invoice mail")]);
    render(<Rail current={null} close={() => {}} />, { wrapper });
    fireEvent.click(await screen.findByRole("button", { name: "Conversation actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
    const field = await screen.findByRole("textbox", { name: "Conversation title" });
    fireEvent.change(field, { target: { value: "PZU mail" } });
    fireEvent.keyDown(field, { key: "Enter" });
    const patch = () => api.calls("PATCH", "/api/conversation/threads/1");
    await vi.waitFor(() => expect(patch()).toHaveLength(1));
    expect(patch()[0].body).toEqual({ title: "PZU mail" });
  });

  it("the open conversation shows its sub-agent jobs as a tree; a click on the open row folds its children", async () => {
    // A depth-0 turn is not in `jobs`, so job 11 (its child) is a root; a queued job has a row too.
    await stubApi({ ...views, "/api/conversation/threads": () => [row(1, "Fan out"), row(2, "Other")],
      "/api/conversation/threads/1": () => ({ ...row(1, "Fan out"), runs: [], jobs: [
        { id: 13, parent_job_id: 11, depth: 2, status: "TODO" },
        { id: 12, parent_job_id: 11, depth: 2, status: "RUNNING" },
        { id: 11, parent_job_id: 10, depth: 1, status: "SUCCESS" }] }) }, []);
    const { rerender } = render(<Rail current={1} job={11} close={() => {}} />, { wrapper });
    const child = await screen.findByRole("button", { name: "Sub-agent #11" });
    expect(child).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("button", { name: "Sub-agent #12" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sub-agent #13" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Sub-agent #10" })).toBeNull();
    // The dot: the Jobs page tone of each job's status.
    const tone = (name: string) => screen.getByRole("button", { name }).querySelector("[data-tone]")?.getAttribute("data-tone");
    expect([tone("Sub-agent #11"), tone("Sub-agent #12"), tone("Sub-agent #13")]).toEqual(["succeeded", "running", "pending"]);
    // The open job folds on a click; a job that is not open is opened, not folded.
    fireEvent.click(child);
    expect(screen.queryByRole("button", { name: "Sub-agent #12" })).toBeNull();
    rerender(<Rail current={1} close={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: "Sub-agent #11" }));
    expect(screen.queryByRole("button", { name: "Sub-agent #12" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Fan out" }));
    expect(screen.queryByRole("button", { name: "Sub-agent #11" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Fan out" }));
    expect(screen.getByRole("button", { name: "Sub-agent #11" })).toHaveAttribute("aria-expanded", "false");
  });

  it("an admin sees no pin or rename on a channel thread of All channels (not its owner)", async () => {
    await stubApi({
      ...views,
      "GET /api/conversation/threads?scope=channels": () => [row(3, "PROJ-1", { channel: "jira" })],
      "/api/conversation/threads": () => [],
    });
    render(<Rail current={null} close={() => {}} />, { wrapper });
    fireEvent.click(screen.getByLabelText("Show", { selector: "input" }));
    fireEvent.click(await screen.findByRole("option", { name: "All channels" }));
    expect(await screen.findByText("PROJ-1")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Conversation actions" })).toBeNull();
  });

  it("a channel thread in Mine that the reader does not own (a linked requester) has no actions", async () => {
    await stubApi({ ...views, "/api/conversation/threads": () => [row(4, "PROJ-2", { channel: "jira", owned: false })] }, []);
    render(<Rail current={null} close={() => {}} />, { wrapper });
    expect(await screen.findByText("PROJ-2")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Conversation actions" })).toBeNull();
  });

  it("the owner of a schedule conversation manages it in Mine; a reader in Shared with me does not", async () => {
    const api = await stubApi({
      ...views, "/api/conversation/threads": () => [row(1, "My digest", { channel: "scheduler", owned: true })],
      "PATCH /api/conversation/threads/1": () => row(1, "My digest", { channel: "scheduler", owned: true }),
      "GET /api/conversation/threads?scope=shared": () => ({ conversations: [row(8, "Bob digest", { channel: "scheduler", owned: false })], next: null }),
    }, []);
    render(<Rail current={null} close={() => {}} />, { wrapper });
    expect(await screen.findByText("My digest")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Conversation actions" }));
    expect(await screen.findByRole("menuitem", { name: "Rename" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Archive" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: "Pin" }));
    await vi.waitFor(() => expect(api.calls("PATCH", "/api/conversation/threads/1")[0]?.body).toEqual({ pinned: true }));
    fireEvent.click(screen.getByLabelText("Show", { selector: "input" }));
    fireEvent.click(await screen.findByRole("option", { name: "Shared with me" }));
    expect(await screen.findByText("Bob digest")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Conversation actions" })).toBeNull();
  });

  it("a plain user picks Shared with me; Load more reads the next keyset page", async () => {
    const api = await stubApi({
      ...views, "/api/conversation/threads": () => [row(1, "Mine")],
      "GET /api/conversation/threads?scope=shared": () => ({ conversations: [row(8, "Shared digest", { channel: "scheduler" })], next: 8 }),
      "GET /api/conversation/threads?scope=shared&before=8": () => ({ conversations: [row(3, "Older share", { channel: "scheduler" })], next: null }),
    }, []);
    render(<Rail current={null} close={() => {}} />, { wrapper });
    expect(await screen.findByText("Mine")).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "All channels" })).toBeNull();
    fireEvent.click(screen.getByLabelText("Show", { selector: "input" }));
    expect(screen.queryByRole("option", { name: "All channels" })).toBeNull();
    fireEvent.click(await screen.findByRole("option", { name: "Shared with me" }));
    expect(await screen.findByText("Shared digest")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Older share")).toBeInTheDocument();
    expect(screen.getByText("Shared digest")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    expect(api.calls("GET", "/api/conversation/threads").map((c) => c.url.search)).toContain("?scope=shared&before=8");
  });
});

describe("staged uploads and the thread they belong to", () => {
  it("an upload that answers after the user left its thread does not wipe the open one", async () => {
    const settle: ((r: Response) => void)[] = [];
    const { fetchMock } = await stubApi({});
    fetchMock.mockImplementation(() => new Promise<Response>((res) => { settle.push(res); }));
    const { container, rerender } = render(<Composer threadId={3} busy={false} />, { wrapper });
    const pick = (name: string) => {
      const input = container.querySelector('input[type="file"]') as HTMLInputElement;
      fireEvent.change(input, { target: { files: [new File(["x"], name)] } });
    };
    pick("first.pdf");
    expect(await screen.findByText("first.pdf")).toBeInTheDocument();

    rerender(<Composer threadId={4} busy={false} />);
    pick("second.pdf");
    expect(await screen.findByText("second.pdf")).toBeInTheDocument();

    // The thread-3 upload answers now. Its write belongs to a thread the user has left.
    await act(async () => { settle[0](json({ upload_id: "u1" })); });
    expect(screen.getByText("second.pdf")).toBeInTheDocument();
    expect(screen.queryByText("first.pdf")).not.toBeInTheDocument();
  });
});

describe("the conversation screen in two languages", () => {
  const open = () => ({
    "/api/agent-views": () => [{ id: 1, code: "ops", label: "Ops" }],
    "/api/conversation/threads": () => [],
    "/api/conversation/threads/5/timeline": () => page([ev("message.created", null, { message_id: 1, content: "hi" }, 1)]),
    "/api/conversation/threads/5/messages": () => [{
      id: 1, role: "user", content: "hi", client_message_id: null, job_id: 7, job_state: "pending", created_at: null,
      blocked: false, blocked_reason: null,
    }],
    "/api/conversation/threads/5": () => thread(),
  });

  it.each([
    ["en", "Conversation 5", "Ask the agent…", "New conversation", "Queued…", "Conversations · Agento"],
    ["pl", "Rozmowa 5", "Zapytaj agenta…", "Nowa rozmowa", "W kolejce…", "Rozmowy · Agento"],
  ])("shows the rail and the open conversation in %s and names the tab", async (tag, title, placeholder, create, queued, tab) => {
    captureHub();
    await stubApi(open(), []);
    renderInLocale(tag, "/conversations/5", <Routes><Route path="/conversations/:threadId" element={<ConversationsPage />} /></Routes>);
    expect(await screen.findByRole("heading", { name: title })).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveAttribute("placeholder", placeholder);
    expect(screen.getByRole("button", { name: create })).toBeInTheDocument();
    expect(screen.getByText(queued)).toBeInTheDocument();
    expect(document.title).toBe(tab);
  });

  it.each([
    ["MESSAGE_TOO_LARGE", "Wiadomość jest zbyt długa."],
    ["A_CODE_FROM_TOMORROW", "Żądanie nie powiodło się."],
  ])("a refused send (%s) says why in Polish, never in the server's words", async (code, text) => {
    await stubApi({ "POST /api/conversation/threads/3/messages": () => json({ error: "server words", code }, 413) });
    renderInLocale("pl", "/", <Composer threadId={3} busy={false} />);
    const box = screen.getByRole("textbox");
    fireEvent.change(box, { target: { value: "hello" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.queryByText(/server words/)).toBeNull();
    expect(box).toHaveValue("hello");
  });

  it.each([
    ["en", "Pick a conversation", "Conversations · Agento"],
    ["pl", "Wybierz rozmowę", "Rozmowy · Agento"],
  ])("asks for a pick in %s when no conversation is open", async (tag, pick, tab) => {
    await stubApi(open(), []);
    renderInLocale(tag, "/conversations", <Routes><Route path="/conversations" element={<ConversationsPage />} /></Routes>);
    expect(await screen.findByText(pick)).toBeInTheDocument();
    expect(document.title).toBe(tab);
  });

  it("a refused pin says the limit in Polish, with the number the server sent", async () => {
    await stubApi({
      ...open(),
      "/api/conversation/threads": () => [{ ...thread(), id: 1, title: "Invoice mail", last_activity_at: new Date().toISOString(), live: false, pinned: false }],
      "PATCH /api/conversation/threads/1": () => json({ error: "server words", code: "PIN_LIMIT", params: { max: 50 } }, 409),
    }, []);
    renderInLocale("pl", "/", <Rail current={null} close={() => {}} />);
    fireEvent.click(await screen.findByRole("button", { name: "Akcje rozmowy" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Przypnij" }));
    expect(await screen.findByText("Liczba przypiętych rozmów nie może przekraczać 50.")).toBeInTheDocument();
    expect(screen.queryByText(/server words/)).toBeNull();
  });

  it("a running tool and a failed run are said in Polish", async () => {
    const opened = captureHub();
    await stubApi(open(), []);
    renderInLocale("pl", "/", <View threadId={5} />);
    await screen.findByText("W kolejce…");
    act(() => {
      opened[0].handlers.onEvent(ev("run.started", "x", { job_id: 7, attempt: 3, max_attempts: 3 }, 2));
      opened[0].handlers.onEvent(ev("tool.started", "x", { tool_name: "Bash", data: { call_id: "c1", input: JSON.stringify({ command: "ls -1" }) } }, 3));
    });
    expect(await screen.findByText("Uruchamianie ls -1…")).toBeInTheDocument();
    act(() => { opened[0].handlers.onEvent(ev("job.failed", "x", { job_id: 7, attempt: 3, kind: "harness" }, 4)); });
    expect(await screen.findByText("Agent nie mógł odpowiedzieć.")).toBeInTheDocument();
    expect(screen.getByText("Uruchomienie nie powiodło się po 3 z 3 prób.")).toBeInTheDocument();
  });
});

describe("a language change while a conversation is open", () => {
  it("shows the new language and remounts nothing: the draft, the stream and the timeline stay", async () => {
    const opened = captureHub();
    const api = await stubApi({
      "/api/conversation/threads/5/timeline": () => page([ev("message.created", null, { message_id: 1, content: "hi" }, 1)]),
      "/api/conversation/threads/5/messages": () => [],
      "/api/conversation/threads/5": () => thread(),
      "/api/panel/i18n/pl": servedCatalog("pl"),
      "PATCH /api/profile/locale": () => ({ ui_locale: "pl", locale: sessionLocale("pl") }),
    }, [], { ui_locale: null, locale: sessionLocale("en") });
    render(<SessionI18n><View threadId={5} /></SessionI18n>, { wrapper });
    const box = await screen.findByRole("textbox");
    expect(box).toHaveAttribute("placeholder", "Ask the agent…");
    fireEvent.change(box, { target: { value: "half a sentence" } });
    const timeline = screen.getByRole("region", { name: "Timeline" });
    const said = screen.getByText("hi");
    timeline.scrollTop = 40;
    const close = vi.spyOn(hub, "close");

    await act(() => switchLanguage("pl"));

    expect(screen.getByRole("heading", { name: "Rozmowa 5" })).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toBe(box);
    expect(box).toHaveAttribute("placeholder", "Zapytaj agenta…");
    expect(box).toHaveValue("half a sentence");
    expect(timeline.isConnected).toBe(true);
    expect(timeline.scrollTop).toBe(40);
    expect(said.isConnected).toBe(true);
    expect(opened).toHaveLength(1);
    expect(close).not.toHaveBeenCalled();
    expect(api.calls("GET", "/api/conversation/threads/5/timeline")).toHaveLength(1);
    expect(document.documentElement.lang).toBe("pl");
  });
});
