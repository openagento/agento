import { fireEvent, screen, within } from "@testing-library/react";
import { LIVE_REFETCH_MS, PanelModulesProvider, type PanelModule } from "@agento/api";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Tools } from "./Tools";
import { renderAt, stubApi, teardown } from "./testing";

const SCOPES = { workspaces: [{ id: 2, code: "ws", label: "WS", is_active: true }],
  agent_views: [{ id: 3, code: "av", label: "AV", workspace_id: 2, is_active: true }] };
const tool = (name: string, enabled: boolean, explicit_here: boolean, blocked_by: string | null = null) =>
  ({ name, path: `tools/${name}/is_enabled`, enabled, explicit_here, blocked_by });
const TOOLS = [{ toolset: "jira", tools: [
  tool("jira_search", false, false), tool("jira_comment", true, true), tool("jira_get", true, false),
  tool("jira_delete", true, false, "jira"),
] }];

afterEach(teardown);

const LABELS = [
  { id: 1, key: "private-data", name: "Private data access", protected: true, usage: 1 },
  { id: 2, key: "untrusted-content", name: "Untrusted content", protected: true, usage: 1 },
  { id: 3, key: "external-communication", name: "External communication", protected: true, usage: 1 },
  { id: 4, key: "stub-in-test", name: "Stub in test", protected: true, usage: 0 },
];
const labelled = (name: string, enabled: boolean, labels: string[], requires: string | null = null) =>
  ({ ...tool(name, enabled, true), requires, catalog: { id: name.length, source: "module:m", labels, reviewed: true, revision: 1 } });
const RISKY = [
  { toolset: "mail", tools: [labelled("mail_read", true, ["private-data"]), labelled("mail_send", false, ["external-communication"], "mail_read")] },
  { toolset: "web", tools: [labelled("web_fetch", true, ["untrusted-content"])] },
];
const ADMIN_TOOLS = { "/api/admin/scopes": SCOPES, "/api/admin/tools": RISKY, "/api/admin/tool-labels": LABELS };
const WARNING = "Lethal trifecta";

const save = () => fireEvent.click(screen.getByRole("button", { name: "Save" }));

// The save contract itself (drafts, batching, failures, scope binding) and the URL scope live in
// enablementScreens.test.tsx, which runs it against a server double that remembers writes.
const GATEWAY: PanelModule = {
  contractVersion: 1, id: "gw", availability: { probe: "/api/gw/connectors" }, routes: [{ path: "/c", load: async () => ({ default: () => null }) }],
  toolsetAction: { label: "Refresh tools", prefix: "connector_", api: "/api/gw/connectors/by/{key}/sync" },
};

describe("Tools", () => {
  it("a connector group row has a refresh icon that syncs it and reads the list again; other rows have none", async () => {
    const list = [{ toolset: "connector_nr", tools: [tool("nr__a", true, true)] }, ...TOOLS];
    const api = await stubApi({ "/api/admin/scopes": SCOPES, "/api/admin/tools": list, "/api/gw/connectors": {},
      "POST /api/gw/connectors/by/nr/sync": { connector: {}, result: { ok: true } } });
    renderAt("/admin/tools", <PanelModulesProvider modules={[GATEWAY]}><Tools /></PanelModulesProvider>);
    const icon = await screen.findByRole("button", { name: "Refresh tools" });
    expect(screen.getAllByRole("button", { name: "Refresh tools" })).toHaveLength(1);
    fireEvent.click(icon);
    expect(await screen.findByText("Tools refreshed.")).toBeInTheDocument();
    expect(api.calls("POST", "/api/gw/connectors/by/nr/sync")).toHaveLength(1);
  });

  it("shows no refresh icon while the module's probe is refused", async () => {
    await stubApi({ "/api/admin/scopes": SCOPES, "/api/admin/tools": [{ toolset: "connector_nr", tools: [tool("nr__a", true, true)] }] });
    renderAt("/admin/tools", <PanelModulesProvider modules={[GATEWAY]}><Tools /></PanelModulesProvider>);
    await screen.findByRole("checkbox", { name: "nr__a" });
    expect(screen.queryByRole("button", { name: "Refresh tools" })).toBeNull();
  });

  it("opens already filtered by ?q= (a connector's View tools), and typing keeps the search in the URL", async () => {
    await stubApi({ "/api/admin/scopes": SCOPES, "/api/admin/tools": TOOLS });
    renderAt("/admin/tools?q=jira_get", <Tools />);
    expect(await screen.findByRole("checkbox", { name: "jira_get" })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "jira_search" })).toBeNull();
    expect(screen.getByRole("textbox", { name: "Search resources" })).toHaveValue("jira_get");
    fireEvent.change(screen.getByRole("textbox", { name: "Search resources" }), { target: { value: "" } });
    expect(await screen.findByRole("checkbox", { name: "jira_search" })).toBeInTheDocument();
  });

  it("a blocked tool cannot be toggled; only an inherited enable is marked (TUI prompt_label)", async () => {
    await stubApi({ "/api/admin/scopes": SCOPES, "/api/admin/tools": TOOLS });
    renderAt("/admin/tools", <Tools />);
    expect(await screen.findByRole("checkbox", { name: "jira_delete" })).toBeDisabled();
    expect(screen.getAllByText("Inherited")).toHaveLength(1);
    expect(screen.getByRole("checkbox", { name: "jira_get" }).closest("[role=treeitem]")).toHaveTextContent("Inherited");
  });

  it("says Review needed only when the backend sends that state; a pending sync stays a plain Blocked", async () => {
    const gw = (name: string, review_needed: boolean) => ({ ...tool(name, false, false, name), review_needed });
    await stubApi({ "/api/admin/scopes": SCOPES, "/api/admin/tools": [{ toolset: "gw", tools: [gw("gw__changed", true), gw("gw__pending", false)] }] });
    renderAt("/admin/tools", <Tools />);
    const changed = (await screen.findByRole("checkbox", { name: "gw__changed" })).closest("[role=treeitem]")!;
    expect(changed).toHaveTextContent("Review needed");
    const pending = screen.getByRole("checkbox", { name: "gw__pending" }).closest("[role=treeitem]")!;
    expect(pending).toHaveTextContent("Blocked");
    expect(pending).not.toHaveTextContent("Review needed");
  });

  it("polls the tool states and keeps the open draft", async () => {
    let blocked: string | null = "gw__x";
    await stubApi({ "/api/admin/scopes": SCOPES, "/api/admin/tools": () => [{ toolset: "gw", tools: [
      { ...tool("gw__x", false, false, blocked), review_needed: true }, tool("gw__y", false, true)] }] });
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    try {
      renderAt("/admin/tools", <Tools />);
      const x = await screen.findByRole("checkbox", { name: "gw__x" });
      expect(x).toBeDisabled();
      fireEvent.click(screen.getByRole("checkbox", { name: "gw__y" }));
      blocked = null;
      await vi.advanceTimersByTimeAsync(LIVE_REFETCH_MS);
      await vi.waitFor(() => expect(screen.getByRole("checkbox", { name: "gw__x" })).not.toBeDisabled());
      expect(screen.getByRole("checkbox", { name: "gw__y" })).toBeChecked();
    } finally { vi.useRealTimers(); }
  });

  it("a poll never turns an untouched tool into a change: a save sends only the user's edit", async () => {
    let bEnabled = true;
    const api = await stubApi({
      "/api/admin/scopes": SCOPES,
      "/api/admin/tools": () => [{ toolset: "gw", tools: [tool("gw_a", false, true), tool("gw_b", bEnabled, true)] }],
      "PUT /api/admin/config": { path: "x", reset: [] },
    });
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    try {
      renderAt("/admin/tools", <Tools />);
      fireEvent.click(await screen.findByRole("checkbox", { name: "gw_a" }));
      bEnabled = false;
      await vi.advanceTimersByTimeAsync(LIVE_REFETCH_MS);
      await vi.waitFor(() => expect(screen.getByRole("checkbox", { name: "gw_b" })).not.toBeChecked());
      save();
    } finally { vi.useRealTimers(); }
    await vi.waitFor(() => expect(api.calls("PUT", "/api/admin/config")).toHaveLength(1));
    expect(api.calls("PUT", "/api/admin/config")[0].body).toMatchObject({ path: "tools/gw_a/is_enabled", value: "1" });
  });

  it("an edit of a tool that a poll removed is dropped; the other edit is still sent", async () => {
    let both = true;
    const api = await stubApi({
      "/api/admin/scopes": SCOPES,
      "/api/admin/tools": () => [{ toolset: "gw", tools: [tool("gw_a", false, true), ...(both ? [tool("gw_gone", false, true)] : [])] }],
      "PUT /api/admin/config": { path: "x", reset: [] },
    });
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    try {
      renderAt("/admin/tools", <Tools />);
      fireEvent.click(await screen.findByRole("checkbox", { name: "gw_gone" }));
      fireEvent.click(screen.getByRole("checkbox", { name: "gw_a" }));
      both = false;
      await vi.advanceTimersByTimeAsync(LIVE_REFETCH_MS);
      await vi.waitFor(() => expect(screen.queryByRole("checkbox", { name: "gw_gone" })).toBeNull());
      expect(screen.getByText("1 change not saved")).toBeInTheDocument();
      // The path comes back with a later poll: the old edit must not come back with it.
      both = true;
      await vi.advanceTimersByTimeAsync(LIVE_REFETCH_MS);
      expect(await screen.findByRole("checkbox", { name: "gw_gone" })).not.toBeChecked();
      expect(screen.getByText("1 change not saved")).toBeInTheDocument();
      save();
    } finally { vi.useRealTimers(); }
    await vi.waitFor(() => expect(api.calls("PUT", "/api/admin/config")).toHaveLength(1));
    expect(api.calls("PUT", "/api/admin/config")[0].body).toMatchObject({ path: "tools/gw_a/is_enabled", value: "1" });
  });

  it("a prune during a pending save does not leave the saved edit in the draft", async () => {
    let aOn = false;
    let gone = false;
    let release: () => void = () => {};
    const gate = new Promise<void>((r) => { release = r; });
    await stubApi({
      "/api/admin/scopes": SCOPES,
      "/api/admin/tools": () => [{ toolset: "gw", tools: [tool("gw_a", aOn, true), ...(gone ? [] : [tool("gw_g", false, true)])] }],
      "PUT /api/admin/config": async (body: unknown) => { await gate; if ((body as { path: string }).path === "tools/gw_a/is_enabled") aOn = true; return { path: "x", reset: [] }; },
    });
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    try {
      renderAt("/admin/tools", <Tools />);
      fireEvent.click(await screen.findByRole("checkbox", { name: "gw_a" }));
      fireEvent.click(screen.getByRole("checkbox", { name: "gw_g" }));
      save();                                              // the PUTs wait on the gate
      gone = true;
      await vi.advanceTimersByTimeAsync(LIVE_REFETCH_MS);  // a poll prunes gw_g while the save is pending
      await vi.waitFor(() => expect(screen.queryByRole("checkbox", { name: "gw_g" })).toBeNull());
      release();
      await vi.waitFor(() => expect(screen.queryByText(/not saved/)).toBeNull());
      aOn = false;                                         // another admin turns gw_a off
      await vi.advanceTimersByTimeAsync(LIVE_REFETCH_MS);
      await vi.waitFor(() => expect(screen.getByRole("checkbox", { name: "gw_a" })).not.toBeChecked());
      expect(screen.queryByText(/not saved/)).toBeNull();
    } finally { vi.useRealTimers(); }
  });

  it("a draft entry that already matched the server at Save is cleared too", async () => {
    let aOn = false;
    const api = await stubApi({
      "/api/admin/scopes": SCOPES,
      "/api/admin/tools": () => [{ toolset: "gw", tools: [tool("gw_a", aOn, true), tool("gw_b", false, true)] }],
      "PUT /api/admin/config": { path: "x", reset: [] },
    });
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    try {
      renderAt("/admin/tools", <Tools />);
      fireEvent.click(await screen.findByRole("checkbox", { name: "gw_a" }));
      fireEvent.click(screen.getByRole("checkbox", { name: "gw_b" }));
      aOn = true;                                          // a poll makes the server match the edit of gw_a
      await vi.advanceTimersByTimeAsync(LIVE_REFETCH_MS);
      await vi.waitFor(() => expect(screen.getByText("1 change not saved")).toBeInTheDocument());
      save();
      await vi.waitFor(() => expect(screen.queryByText(/not saved/)).toBeNull());
      aOn = false;                                         // another admin turns gw_a off
      await vi.advanceTimersByTimeAsync(LIVE_REFETCH_MS);
      await vi.waitFor(() => expect(screen.getByRole("checkbox", { name: "gw_a" })).not.toBeChecked());
      expect(screen.queryByText(/not saved/)).toBeNull();
    } finally { vi.useRealTimers(); }
    expect(api.calls("PUT", "/api/admin/config")).toHaveLength(1);
  });

  it("shows the reset list of a PUT as a notification", async () => {
    await stubApi({
      "/api/admin/scopes": SCOPES, "/api/admin/tools": TOOLS,
      "PUT /api/admin/config": { path: "tools/jira_search/is_enabled", reset: ["jira/other"] },
    });
    renderAt("/admin/tools", <Tools />);
    fireEvent.click(await screen.findByRole("checkbox", { name: "jira_search" }));
    save();
    expect(await screen.findByText("Also reset: jira/other")).toBeInTheDocument();
  });

  it("warning updates on draft toggle without save", async () => {
    const api = await stubApi(ADMIN_TOOLS);
    renderAt("/admin/tools", <Tools />);
    const send = await screen.findByRole("checkbox", { name: "mail_send" });
    expect(screen.queryByText(WARNING)).not.toBeInTheDocument();
    fireEvent.click(send);
    expect(await screen.findByText(WARNING)).toBeInTheDocument();
    expect(within(screen.getByRole("alert")).getByText(/mail_send/)).toBeInTheDocument();
    // The master off in the draft turns its dependant off too.
    fireEvent.click(screen.getByRole("checkbox", { name: "mail_read" }));
    expect(screen.queryByText(WARNING)).not.toBeInTheDocument();
    expect(api.calls("PUT", "/api/admin/config")).toHaveLength(0);
  });

  it("filtered group does not change result", async () => {
    await stubApi(ADMIN_TOOLS);
    renderAt("/admin/tools", <Tools />);
    fireEvent.click(await screen.findByRole("checkbox", { name: "mail_send" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Search resources" }), { target: { value: "mail" } });
    expect(screen.queryByRole("checkbox", { name: "web_fetch" })).not.toBeInTheDocument();
    expect(screen.getByText(WARNING)).toBeInTheDocument();
  });

  it("labels shown on leaves", async () => {
    await stubApi(ADMIN_TOOLS);
    renderAt("/admin/tools", <Tools />);
    const leaf = (await screen.findByRole("checkbox", { name: "mail_read" })).closest("[role=treeitem]")!;
    expect(await within(leaf as HTMLElement).findByText("Private data access")).toBeInTheDocument();
    expect(leaf.querySelector("svg[data-risk='private-data']")).not.toBeNull();
  });

  it("no warning and no labels for non-admin", async () => {
    // A server never sends `catalog` to such a reader; the screen must not show it even if it did.
    const api = await stubApi({ ...ADMIN_TOOLS, "/api/admin/tools": RISKY }, ["admin.tools", "admin.config"]);
    renderAt("/admin/tools", <Tools />);
    fireEvent.click(await screen.findByRole("checkbox", { name: "mail_send" }));
    expect(screen.queryByText(WARNING)).not.toBeInTheDocument();
    expect(screen.queryByText("Private data access")).not.toBeInTheDocument();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(api.calls("GET", "/api/admin/tool-labels")).toHaveLength(0);
  });

  it("an admin gets the Catalog and Labels tabs; the Enablement draft survives a tab switch", async () => {
    await stubApi(ADMIN_TOOLS);
    renderAt("/admin/tools", <Tools />);
    fireEvent.click(await screen.findByRole("checkbox", { name: "mail_send" }));
    fireEvent.click(screen.getByRole("tab", { name: "Labels" }));
    expect(await screen.findByRole("table", { name: "Tool labels" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Enablement" }));
    expect(screen.getByRole("checkbox", { name: "mail_send" })).toBeChecked();
  });
});
