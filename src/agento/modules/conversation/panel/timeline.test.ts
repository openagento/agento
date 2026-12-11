import { describe, expect, it } from "vitest";
import type { StreamEvent } from "@agento/api";
import { buildItems, foldTools, isSubagent, MAX_EVENTS, revealFirstNew, spawnedJob, TimelineStore, turns, type Item, type Run, type Turn } from "./timeline";

const ev = (id: number, kind: string, execution_id: string | null, payload: Record<string, unknown> = {}): StreamEvent =>
  ({ id, kind, execution_id, payload, created_at: null });
const text = (id: number, t: string, x = "e") => ev(id, "assistant.text", x, { seq: id, text: t });
const answer = (id: number, c: string, x = "e") => ev(id, "assistant.message", x, { message_id: id, content: c });
const run = (items: Item[], x = "e") => items.find((i): i is Run => i.type === "run" && i.executionId === x)!;
const shown = (events: StreamEvent[]) => run(buildItems(events)).items.map((i) =>
  (i.type === "text" ? `text:${i.text}` : i.type === "answer" ? `answer:${i.content}` : i.type));

describe("TimelineStore", () => {
  const ids = (s: TimelineStore) => s.events().map((e) => e.id);
  const span = (from: number, n: number) => Array.from({ length: n }, (_, i) => text(from + i, "."));

  it("renders an event once when a page, a replay and a stream frame all carry it", () => {
    const s = new TimelineStore();
    expect(s.merge("auto", [ev(1, "message.created", null, { content: "hi" }), text(2, "a")])).toBe(2);
    expect(s.merge("auto", [text(2, "a")])).toBe(0);
    expect(s.merge("auto", [text(2, "a"), text(3, "b")])).toBe(1);
    expect(ids(s)).toEqual([1, 2, 3]);
    expect(run(buildItems(s.events())).items).toHaveLength(2);
  });

  it("an older page at the cap is kept; the next auto merge trims back to the cap", () => {
    const s = new TimelineStore();
    s.reset({ events: span(1001, MAX_EVENTS), has_older: true, newest_id: 1000 + MAX_EVENTS });
    s.merge("older", [text(999, "a"), text(1000, "b")], true);
    expect(s.oldest()?.id).toBe(999);
    expect(s.events()).toHaveLength(MAX_EVENTS + 2);
    s.merge("auto", [text(1001 + MAX_EVENTS, "new")]);
    expect(s.events()).toHaveLength(MAX_EVENTS);
    expect(s.oldest()?.id).toBe(1002);
  });

  it("an older page that adds nothing but ends the history still notifies", () => {
    const s = new TimelineStore();
    s.reset({ events: [text(5, "a")], has_older: true, newest_id: 5 });
    const before = s.getVersion();
    expect(s.merge("older", [text(5, "a")], false)).toBe(0);
    expect([s.hasOlder, s.getVersion() > before]).toEqual([false, true]);
    const now = s.getVersion();
    s.merge("older", [], false);
    expect(s.getVersion()).toBe(now);
  });

  it("drops the oldest events past the cap and says there is more", () => {
    const s = new TimelineStore();
    s.merge("auto", span(1, MAX_EVENTS + 3));
    expect(s.events()).toHaveLength(MAX_EVENTS);
    expect(s.oldest()?.id).toBe(4);
    expect(s.hasOlder).toBe(true);
  });

  it("a replay of trimmed ids while following keeps the store at the cap", () => {
    const s = new TimelineStore();
    s.merge("auto", span(1, MAX_EVENTS + 3));
    s.merge("auto", span(1, 3));
    expect(s.events()).toHaveLength(MAX_EVENTS);
    expect(s.oldest()?.id).toBe(4);
  });

  it("scrolled up, live runs are counted, not held: the store size stays", () => {
    const s = new TimelineStore();
    s.merge("auto", span(1, 10));
    s.follow(false);
    for (let r = 0; r < 3; r++) s.merge("auto", span(11 + r * MAX_EVENTS, MAX_EVENTS));
    s.merge("auto", span(11, 5)); // a reconnect page carries counted ids again
    expect(ids(s)).toEqual(span(1, 10).map((e) => e.id));
    expect(s.unseen).toBe(3 * MAX_EVENTS);
    expect(s.behind).toBe(true);
  });

  it("holds events in time order: an imported run with high ids sorts before newer events", () => {
    const at = (e: StreamEvent, t: string): StreamEvent => ({ ...e, created_at: `2026-01-0${t}T00:00:00.000000Z` });
    const s = new TimelineStore();
    s.merge("auto", [at(text(1, "a"), "3"), at(text(2, "b"), "4")]);
    s.merge("older", [at(text(50, "old"), "1"), at(text(51, "old2"), "1")], false);
    expect(ids(s)).toEqual([50, 51, 1, 2]);
    expect(s.oldest()?.id).toBe(50);
    expect(s.newestId()).toBe(51);
    s.follow(false);
    s.merge("auto", [at(text(51, "old2"), "1"), at(text(52, "live"), "5")]);
    expect(s.unseen).toBe(1); // only the id above the highest held one counts
  });

  it("a reset holds the newest page and the held events newer than it, and follows again", () => {
    const s = new TimelineStore();
    s.merge("auto", span(1, 10));
    s.follow(false);
    s.merge("auto", span(11, 2));
    s.merge("older", [text(0, "old")], false);
    s.follow(true);
    s.merge("auto", span(30, 1)); // streamed after the page was read
    s.reset({ events: span(20, 10), has_older: true, newest_id: 29 });
    expect(ids(s)).toEqual(span(20, 11).map((e) => e.id));
    expect(s.hasOlder).toBe(true);
    expect(s.unseen).toBe(0);
    expect(s.behind).toBe(false);
  });
});

describe("buildItems", () => {
  it("pairs tool.started and tool.completed by call_id; a completed-only call renders alone", () => {
    const items = run(buildItems([
      ev(1, "tool.started", "e", { tool_name: "read", data: { call_id: "c1", input: { p: 1 } } }),
      ev(2, "tool.started", "e", { tool_name: "grep", data: { call_id: "c2" } }),
      ev(3, "tool.completed", "e", { tool_name: null, data: { call_id: "c1", output: "ok", is_error: false } }),
      ev(4, "tool.completed", "e", { tool_name: "ls", data: { call_id: "c3", is_error: true } }),
    ])).items;
    expect(items).toEqual([
      { type: "tool", key: "1", name: "read", input: { p: 1 }, output: "ok", done: true, isError: false },
      { type: "tool", key: "2", name: "grep", done: false, isError: false },
      { type: "tool", key: "4", name: "ls", done: true, isError: true },
    ]);
  });

  it("groups each execution under its run, so interleaved runs stay two runs", () => {
    const items = buildItems([
      ev(1, "message.created", null, { content: "go" }),
      ev(2, "run.started", "a", { job_id: 1, prompt: "PROJ-1" }),
      ev(3, "run.started", "b", { job_id: 2 }),
      text(4, "from a", "a"),
      text(5, "from b", "b"),
      ev(6, "run.finished", "a", { outcome: "succeeded" }),
      ev(7, "error", "b", { text: "boom" }),
      ev(8, "job.failed", null, { kind: "harness" }),
      ev(9, "gap", "b", { seq: 3 }),
      ev(10, "tool.called", "b", { tool_name: "jira_get", outcome: "ok" }),
    ]);
    expect(items.map((i) => i.type)).toEqual(["user", "run", "run", "error"]);
    expect(run(items, "a")).toMatchObject({ started: { prompt: "PROJ-1" }, finished: { outcome: "succeeded" } });
    expect(run(items, "a").items.map((i) => i.type)).toEqual(["text"]);
    expect(run(items, "b").items.map((i) => i.type)).toEqual(["text", "error", "marker"]);
  });

  it("renders the legacy assistant.delta as assistant text", () => {
    expect(shown([ev(1, "assistant.delta", "e", { text: "old" })])).toEqual(["text:old"]);
  });

  describe("final answer", () => {
    it("always shows the answer; hides the newest text of its run only when equal (trimmed)", () => {
      expect(shown([text(1, "draft"), text(2, " Done \n"), answer(3, "Done")])).toEqual(["text:draft", "answer:Done"]);
      expect(shown([text(1, "Done"), text(2, "other"), answer(3, "Done")])).toEqual(["text:Done", "text:other", "answer:Done"]);
    });

    it("never hides a text of another run", () => {
      expect(run(buildItems([text(1, "Done", "x"), answer(2, "Done", "e")]), "x").items).toHaveLength(1);
    });

    it("a page with text(B) + message(A\\nB) and an older page with text(A) hide nothing", () => {
      const s = new TimelineStore();
      s.merge("auto", [text(5, "B"), answer(6, "A\nB")]);
      expect(shown(s.events())).toEqual(["text:B", "answer:A\nB"]);
      s.merge("older", [text(4, "A")]);
      expect(shown(s.events())).toEqual(["text:A", "text:B", "answer:A\nB"]);
    });

    it("an older page with a gap, a truncated marker or an equal text changes nothing", () => {
      const s = new TimelineStore();
      s.merge("auto", [text(5, "X"), answer(6, "X")]);
      expect(shown(s.events())).toEqual(["answer:X"]);
      s.merge("older", [ev(2, "gap", "e"), ev(3, "truncated", "e"), text(4, "X")]);
      expect(shown(s.events())).toEqual(["marker", "marker", "text:X", "answer:X"]);
    });
  });
});

describe("partial segments (B1)", () => {
  const part = (id: number, t: string, kind = "assistant.partial") => ev(id, kind, "e", { text: t });
  const items = (events: StreamEvent[]) => run(buildItems(events)).items;

  it("partials grow one live text; the complete fragment takes its place", () => {
    expect(items([part(1, "Hel"), part(2, "lo")])).toEqual([{ type: "text", key: "1", text: "Hello", live: true }]);
    expect(items([part(1, "Hel"), part(2, "lo"), text(3, "Hello.")])).toEqual([{ type: "text", key: "1", text: "Hello.", live: false }]);
  });

  it("a complete fragment opens a new segment: later partials are a new text", () => {
    expect(shown([part(1, "a"), text(2, "a"), part(3, "b")])).toEqual(["text:a", "text:b"]);
  });

  it("a segment whose complete fragment equals the answer is hidden with its partials", () => {
    expect(shown([part(1, "Do"), part(2, "ne"), text(3, "Done"), answer(4, "Done")])).toEqual(["answer:Done"]);
  });

  it("reasoning partials close on assistant.reasoning; text and reasoning segments are separate", () => {
    expect(items([part(1, "hm", "reasoning.partial"), part(2, "Hi"), ev(3, "assistant.reasoning", "e", { text: "hmm" })]))
      .toEqual([
        { type: "reasoning", key: "1", text: "hmm", live: false },
        { type: "text", key: "2", text: "Hi", live: true },
      ]);
  });

  it("partials left by an ended run stay as its text, no longer live", () => {
    const left = items([part(1, "cut", "reasoning.partial"), part(2, "cut off"), ev(3, "run.finished", "e", { outcome: "failed" })]);
    expect(left).toMatchObject([{ type: "reasoning", live: false }, { type: "text", text: "cut off", live: false }]);
  });

  it("a tool of a stopped run stops spinning", () => {
    const left = items([ev(1, "tool.started", "e", { tool_name: "bash", data: { call_id: "c1" } }),
      ev(2, "run.finished", "e", { outcome: "abandoned" })]);
    expect(left).toMatchObject([{ type: "tool", done: true }]);
  });
});

describe("foldTools and turns", () => {
  const tool = (id: number, x = "e") => ev(id, "tool.started", x, { tool_name: "Bash", data: { call_id: `c${id}` } });
  const started = (id: number, x: string, attempt: number) => ev(id, "run.started", x, { job_id: 7, attempt, max_attempts: 3 });
  const failed = (id: number, x: string, attempt: number) => ev(id, "job.failed", x, { job_id: 7, attempt, kind: "harness" });
  const turn = (events: StreamEvent[]) => turns(buildItems(events)).find((i): i is Turn => i.type === "turn")!;

  it("two or more tools in a row fold into one group; a lone tool stays", () => {
    const folded = foldTools(run(buildItems([tool(1), tool(2), text(3, "x"), tool(4)])).items);
    expect(folded.map((i) => (i.type === "tools" ? `tools:${i.tools.length}` : i.type))).toEqual(["tools:2", "text", "tool"]);
  });

  it("the attempts of one job are one turn: the newest attempt's items, attempt n of m", () => {
    const t = turn([started(1, "a", 1), text(2, "first", "a"), failed(3, "a", 1), started(4, "b", 2), text(5, "second", "b")]);
    expect(t.items.map((i) => i.type === "text" && i.text)).toEqual(["second"]);
    expect([t.attempt, t.maxAttempts, t.failure]).toEqual([2, 3, null]);
  });

  it("a failed attempt with attempts left is retrying; the last one is a failure with every error counted", () => {
    expect(turn([started(1, "a", 1), ev(2, "error", "a", { text: "boom" }), failed(3, "a", 1)]).failure)
      .toEqual({ text: "", failedKind: "harness", count: 2, failed: true, retrying: true });
    const last = turn([started(1, "a", 1), failed(2, "a", 1), started(3, "b", 3), ev(4, "error", "b", { text: "boom" }), failed(5, "b", 3)]);
    expect(last.failure).toMatchObject({ failed: true, retrying: false, count: 3 });
    expect(last.items).toEqual([]);
  });

  const at = (e: StreamEvent, created_at: string, queued_at?: string) =>
    ({ ...e, created_at, payload: queued_at ? { ...e.payload, queued_at } : e.payload });
  it.each([
    ["a live retry: only attempt 2 is loaded", [at(started(4, "b", 2), "2026-12-10T09:05:00Z", "2026-12-10T09:00:00Z")], "2026-12-10T09:00:00Z"],
    ["an imported run of attempt 2", [at(ev(1, "run.started", "a", { job_id: 7, attempt: 2 }), "2026-12-10T09:07:00Z", "2026-12-10T08:00:00Z")], "2026-12-10T08:00:00Z"],
    ["an old event with no queued_at: the earliest loaded start",
      [at(started(1, "a", 1), "2026-12-10T09:01:00Z"), at(started(4, "b", 2), "2026-12-10T09:05:00Z")], "2026-12-10T09:01:00Z"],
    ["no start loaded", [text(5, "x", "b")], null],
  ])("the trigger is dated when the channel asked: %s", (_, events, asked) => {
    expect(turn(events).askedAt).toBe(asked);
  });

  it("counts the loaded attempts before the newest one", () => {
    expect(turn([started(1, "a", 1), failed(2, "a", 1), started(3, "b", 2)]).earlier).toBe(1);
    expect(turn([started(1, "a", 1)]).earlier).toBe(0);
  });

  it("an error in a run that did not fail is reported, not a failure", () => {
    expect(turn([started(1, "a", 1), ev(2, "error", "a", { text: "warn" }), ev(3, "run.finished", "a", { job_id: 7, outcome: "succeeded" })]).failure)
      .toEqual({ text: "warn", count: 1, failed: false, retrying: false });
  });
});

describe("sub-agents", () => {
  const start = (id: number, x: string, job: number, extra: Record<string, unknown> = {}) =>
    ev(id, "run.started", x, { job_id: job, attempt: 1, max_attempts: 3, depth: 0, parent_job_id: null, ...extra });
  const child = (id: number, x: string, job: number, parent: number, depth = 1) => start(id, x, job, { depth, parent_job_id: parent });
  const call = (id: number, x: string, output?: unknown) => ev(id, "tool.completed", x, {
    tool_name: "mcp__agento__agent_run", data: { call_id: `c${id}`, ...(output === undefined ? {} : { output }) } });
  const top = (events: StreamEvent[]) => turns(buildItems(events));
  const kinds = (t: Turn) => t.items.map((i) => (i.type === "subagent" ? `sub:${String(i.turn.first?.job_id)}` : i.type));

  it("a Jira issue with 7 rounds is 7 turns of one conversation", () => {
    const events = Array.from({ length: 7 }, (_, n) => [start(n * 2 + 1, `x${n}`, 100 + n), text(n * 2 + 2, `round ${n}`, `x${n}`)]).flat();
    expect(top(events).filter((i) => i.type === "turn")).toHaveLength(7);
  });

  it("a child sits after the agent_run call that returned its job id, not as a turn", () => {
    const t = top([start(1, "p", 10), call(2, "p", '{"job_id":11,"status":"TODO"}'), text(3, "waiting", "p"),
      child(4, "c", 11, 10), text(5, "child answer", "c")]);
    expect(t).toHaveLength(1);
    expect(kinds(t[0] as Turn)).toEqual(["tool", "sub:11", "text"]);
    const sub = (t[0] as Turn).items[1];
    expect(sub.type === "subagent" && sub.turn.items.map((i) => i.type === "text" && i.text)).toEqual(["child answer"]);
  });

  it("without run details (no tool output) a child goes to the end of the parent run", () => {
    const t = top([start(1, "p", 10), call(2, "p"), text(3, "waiting", "p"), child(4, "c", 11, 10)]);
    expect(kinds(t[0] as Turn)).toEqual(["tool", "text", "sub:11"]);
  });

  it("the attempts of one child are one card; a grandchild nests in its child", () => {
    const t = top([start(1, "p", 10), child(2, "c1", 11, 10), ev(3, "job.failed", "c1", { job_id: 11, attempt: 1, kind: "harness" }),
      child(4, "c2", 11, 10), child(5, "g", 12, 11, 2)]);
    expect(kinds(t[0] as Turn)).toEqual(["sub:11"]);
    const sub = (t[0] as Turn).items[0];
    expect(sub.type === "subagent" && kinds(sub.turn)).toEqual(["sub:12"]);
  });

  it("a child whose parent run is not loaded stays top-level and is a sub-agent turn", () => {
    const t = top([child(4, "c", 11, 10), text(5, "child answer", "c")]);
    expect(t).toHaveLength(1);
    expect(isSubagent(t[0] as Turn)).toBe(true);
  });

  it.each([
    ["mcp__agento__agent_run", '{"job_id":11}', 11],
    ["agent_run", [{ type: "text", text: '{"job_id":12,"status":"TODO","depth":1}' }], 12],
    ["agent_result", '{"job_id":11}', null],
    ["agent_run", "no id", null],
  ])("spawnedJob(%s, %j) is %s", (name, output, job) => {
    expect(spawnedJob({ type: "tool", key: "k", name, output, done: true, isError: false })).toBe(job);
  });
});

describe("revealFirstNew", () => {
  /** A 300 px viewport scrolled to the top, holding a `ChatList`; `tops`: where each row starts;
   *  `held`: rows shown before the page. The first row holds a nested list (Markdown, or a
   *  sub-agent card's `ChatList`) whose item is new and far below: never a timeline row. */
  function viewport(tops: number[], held: number) {
    const box = document.createElement("div");
    Object.defineProperty(box, "clientHeight", { value: 300 });
    box.getBoundingClientRect = () => ({ top: 0 }) as DOMRect;
    const list = box.appendChild(document.createElement("ol"));
    list.setAttribute("aria-live", "polite");
    const rows = tops.map((top) => {
      const li = list.appendChild(document.createElement("li"));
      li.getBoundingClientRect = () => ({ top }) as DOMRect;
      return li;
    });
    const nested = rows[0].appendChild(document.createElement("ol"));
    nested.setAttribute("aria-live", "polite");
    nested.appendChild(document.createElement("li")).getBoundingClientRect = () => ({ top: 5000 }) as DOMRect;
    return { box, before: new Set<Element>(rows.slice(0, held)) };
  }

  it.each([
    ["a new item below a tall message is scrolled to the top", [0, 900], 1, 900],
    ["a new item that starts exactly at the fold is scrolled to the top", [0, 300], 1, 300],
    ["a new item already in view moves nothing", [0, 100], 1, 0],
    ["no new row moves nothing, a new nested item does not count", [0, 900], 2, 0],
  ])("%s", (_, tops, held, scrolled) => {
    const { box, before } = viewport(tops, held);
    revealFirstNew(box, before);
    expect(box.scrollTop).toBe(scrolled);
  });
});
