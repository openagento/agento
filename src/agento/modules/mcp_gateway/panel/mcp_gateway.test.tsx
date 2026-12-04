import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { renderAt, stubApi, teardown } from "../../../../../frontend/panel/src/routes/admin/testing";
import { CONNECTORS_REFETCH_MS, syncMissed, type Connector } from "./api";
import ConnectorForm from "./ConnectorForm";
import ConnectorsPage from "./ConnectorsPage";

const B = "/api/mcp_gateway/connectors";
const row = (id: number, name: string, extra: Partial<Connector> = {}): Connector => ({
  id, identifier: `c${id}`, name, url: "https://mcp.example.com/mcp", host: "mcp.example.com", auth_type: "bearer", status: "connected",
  last_error: null, last_connected_at: null, last_synced_at: new Date().toISOString(), synced: true, public_headers: {},
  secret_header_names: ["authorization"], has_secret: true, tool_count: 4, review_count: 1, enabled: true, ...extra,
});
const ToolsAt = () => <p>tools page {useLocation().search}</p>;
const at = (path: string) => renderAt(path, <Routes>
  <Route path="/connectors" element={<ConnectorsPage />} />
  <Route path="/connectors/:id" element={<ConnectorForm />} />
  <Route path="/admin/tools" element={<ToolsAt />} />
</Routes>);

afterEach(teardown);

describe("the connectors list", () => {
  it("shows a row with its status and flags a missed sync", async () => {
    await stubApi({ [B]: { connectors: [row(1, "Docs"), row(2, "Old", { last_synced_at: "2020-01-01T00:00:00Z" })] } });
    at("/connectors");
    expect(await screen.findByRole("link", { name: "Docs" })).toHaveAttribute("href", "/connectors/1");
    const old = screen.getByRole("link", { name: "Old" }).closest("tr")!;
    expect(within(old).getByText(/Sync missed/)).toBeInTheDocument();
    expect(within(screen.getByRole("link", { name: "Docs" }).closest("tr")!).queryByText(/Sync missed/)).toBeNull();
  });

  it("keeps Enabled and Actions as columns while name, identifier and host share one cell", async () => {
    await stubApi({ [B]: { connectors: [row(1, "Docs")] } });
    at("/connectors");
    const tr = (await screen.findByRole("link", { name: "Docs" })).closest("tr")!;
    expect(within(tr).getByText("c1")).toBeInTheDocument();
    expect(within(tr).getByText(/mcp\.example\.com/)).toBeInTheDocument();
    const heads = screen.getAllByRole("columnheader").map((h) => h.textContent);
    expect(heads).toEqual(expect.arrayContaining(["Enabled", "Actions"]));
    expect(heads).not.toContain("Host");
  });

  it("shows the skipped-tools note of a connected row as a note, and a failure of an errored row in red", async () => {
    await stubApi({ [B]: { connectors: [
      row(1, "Docs", { last_error: "unsupported: anyOf: a, b (+25)" }),
      row(2, "Bad", { status: "error", last_error: "connector_auth_failed" }),
    ] } });
    at("/connectors");
    const note = await screen.findByText(/Some tools are not available/);
    expect(note).not.toHaveClass("ag-field__error");
    expect(note).toHaveAttribute("title", "unsupported: anyOf: a, b (+25)");
    expect(screen.getByText("The server refused the credentials.")).toHaveClass("ag-field__error");
  });

  it("a Test shows work on its own row only: the switches of the other rows stay as they are", async () => {
    let release: (v: unknown) => void = () => {};
    await stubApi({ [B]: { connectors: [row(1, "Docs"), row(2, "Other")] },
      [`POST ${B}/1/test`]: () => new Promise((resolve) => { release = resolve; }) });
    at("/connectors");
    await screen.findByRole("link", { name: "Docs" });
    const switches = () => screen.getAllByRole("switch");
    fireEvent.click(screen.getAllByRole("button", { name: /actions|menu/i })[0]!);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Test" }));
    expect(await screen.findByText("Testing…")).toBeInTheDocument();
    expect(switches()[0]).toBeDisabled();
    expect(switches()[1]).toBeEnabled();
    expect(switches()[1]).toBeChecked();
    release({ result: { ok: true, code: null } });
    await waitFor(() => expect(screen.queryByText("Testing…")).toBeNull());
  });

  it("View tools opens the Tools screen filtered by the identifier", async () => {
    await stubApi({ [B]: { connectors: [row(1, "Docs")] } });
    at("/connectors");
    await screen.findByRole("link", { name: "Docs" });
    fireEvent.click(screen.getByRole("button", { name: /actions|menu/i }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "View tools" }));
    expect(await screen.findByText("tools page ?q=c1")).toBeInTheDocument();
  });

  it("syncMissed is false for a disabled connector and for one never synced", () => {
    expect(syncMissed(row(1, "x", { enabled: false, last_synced_at: "2020-01-01T00:00:00Z" }))).toBe(false);
    expect(syncMissed(row(1, "x", { last_synced_at: null }))).toBe(false);
  });

  it("asks for the counts before a delete, then deletes and refreshes", async () => {
    const api = await stubApi({
      [B]: { connectors: [row(1, "Docs")] }, [`${B}/1`]: { ...row(1, "Docs"), impact: { tool_count: 4, agent_views: 2 } },
      [`DELETE ${B}/1`]: null,
    });
    at("/connectors");
    await screen.findByRole("link", { name: "Docs" });
    fireEvent.click(screen.getByRole("button", { name: /actions|menu/i }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    expect(await screen.findByText(/removes 4 tools/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete connector" }));
    await waitFor(() => expect(api.calls("DELETE", `${B}/1`)).toHaveLength(1));
    await waitFor(() => expect(api.calls("GET", B).length).toBeGreaterThan(1));
  });
});

describe("the connector form", { timeout: 20_000 }, () => {
  it("sends the token once on create and never shows a secret back", async () => {
    const api = await stubApi({ [`POST ${B}`]: { connector: row(9, "Docs"), result: { ok: true, code: null } }, [B]: { connectors: [] } });
    at("/connectors/new");
    fireEvent.change(await screen.findByLabelText("Identifier"), { target: { value: "docs" } });
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Docs" } });
    fireEvent.change(screen.getByLabelText("URL"), { target: { value: "https://mcp.example.com/mcp" } });
    fireEvent.click(screen.getByLabelText("Authentication", { selector: "input" }));
    fireEvent.click(await screen.findByRole("option", { name: "Bearer token" }));
    const token = screen.getByLabelText("Token");
    expect(token).toHaveAttribute("type", "password");
    fireEvent.change(token, { target: { value: "s3cret" } });
    fireEvent.click(screen.getByRole("button", { name: "Add connector" }));
    await waitFor(() => expect(api.calls("POST", B)).toHaveLength(1));
    expect(api.calls("POST", B)[0]?.body).toMatchObject({ identifier: "docs", auth_type: "bearer", bearer_token: "s3cret" });
  });

  it("a create whose first sync fails opens the saved record, and a second save is an update", async () => {
    const api = await stubApi({
      [`POST ${B}`]: { connector: row(9, "Docs", { auth_type: "none", secret_header_names: [], has_secret: false }), result: { ok: false, code: "connector_unavailable" } },
      [`${B}/9`]: { ...row(9, "Docs", { auth_type: "none", secret_header_names: [], has_secret: false }), impact: { tool_count: 0, agent_views: 0 } },
      [`PATCH ${B}/9`]: { connector: row(9, "Docs"), result: null }, [`POST ${B}/9/sync`]: { connector: row(9, "Docs"), result: { ok: true, code: null } },
      [B]: { connectors: [] },
    });
    at("/connectors/new");
    fireEvent.change(await screen.findByLabelText("Identifier"), { target: { value: "docs" } });
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Docs" } });
    fireEvent.change(screen.getByLabelText("URL"), { target: { value: "https://mcp.example.com/mcp" } });
    fireEvent.click(screen.getByRole("button", { name: "Add connector" }));
    // The dialog says the connector is saved and why it did not connect; closing it opens the saved record
    // (no Identifier field: an existing connector cannot change it) with the failed sync shown.
    expect(await screen.findByText(/saved, but it could not connect/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Edit settings" }));
    expect(await screen.findByText(/The server did not answer/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Identifier")).toBeNull();
    // The retry runs the sync of the saved id, in the same dialog, and a good answer clears the note.
    fireEvent.click(screen.getByRole("button", { name: "Try the sync again" }));
    await waitFor(() => expect(api.calls("POST", `${B}/9/sync`)).toHaveLength(1));
    expect(await screen.findByText("Connected. 4 tools found.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await screen.findByRole("heading", { name: "Connectors" });
    expect(api.calls("POST", B)).toHaveLength(1); // the retry is a sync of the saved id, never a second create
  });

  it("a connected create shows the tick, says the connector is on, and Choose tools opens the filtered Tools screen", async () => {
    await stubApi({ [`POST ${B}`]: { connector: row(9, "Docs"), result: { ok: true, code: null } }, [B]: { connectors: [] } });
    at("/connectors/new");
    fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "Docs" } });
    fireEvent.change(screen.getByLabelText("URL"), { target: { value: "https://mcp.example.com/mcp" } });
    fireEvent.click(screen.getByRole("button", { name: "Add connector" }));
    expect(await screen.findByText("Connected. 4 tools found.")).toBeInTheDocument();
    expect(within(screen.getByRole("dialog")).getByText(/The connector is on/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Choose tools" }));
    expect(await screen.findByText("tools page ?q=c9")).toBeInTheDocument();
  });

  it("a refusal that names a field goes to the field and opens no dialog", async () => {
    await stubApi({ [`POST ${B}`]: () => new Response(JSON.stringify({ error: "x", code: "CONNECTOR_BAD_URL" }), { status: 400 }), [B]: { connectors: [] } });
    at("/connectors/new");
    fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "Docs" } });
    fireEvent.change(screen.getByLabelText("URL"), { target: { value: "nope" } });
    fireEvent.click(screen.getByRole("button", { name: "Add connector" }));
    expect(await screen.findByText("The URL is not valid.")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("an edit that needs no new sync saves with a note and goes back to the list", async () => {
    await stubApi({ [`${B}/3`]: { ...row(3, "Docs"), impact: { tool_count: 1, agent_views: 0 } }, [`PATCH ${B}/3`]: { connector: row(3, "Docs 2"), result: null }, [B]: { connectors: [] } });
    at("/connectors/3");
    fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "Docs 2" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Changes saved.")).toBeInTheDocument();
    await screen.findByRole("heading", { name: "Connectors" });
  });

  it("the identifier follows the name until the user types one", async () => {
    await stubApi({ [B]: { connectors: [] } });
    at("/connectors/new");
    const identifier = await screen.findByLabelText("Identifier");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Docs Server 2" } });
    expect(identifier).toHaveValue("docs_server_2");
    fireEvent.change(identifier, { target: { value: "mine" } });
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Other" } });
    expect(identifier).toHaveValue("mine");
  });

  it("offers the Secret switch of a header only under Secret headers", async () => {
    await stubApi({ [B]: { connectors: [] } });
    at("/connectors/new");
    fireEvent.click(await screen.findByRole("button", { name: /^Headers/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Add header" }));
    expect(screen.queryByLabelText("Secret")).toBeNull();
    fireEvent.click(screen.getByLabelText("Authentication", { selector: "input" }));
    fireEvent.click(await screen.findByRole("option", { name: "Secret headers" }));
    expect(screen.getByLabelText("Secret")).toBeInTheDocument();
  });

  it("an edit shows the secret header names, not values, and keeps the credentials unless replaced", async () => {
    const api = await stubApi({
      [`${B}/3`]: { ...row(3, "Docs"), impact: { tool_count: 1, agent_views: 0 } }, [`PATCH ${B}/3`]: { connector: row(3, "Docs 2"), result: null },
      [B]: { connectors: [] },
    });
    at("/connectors/3");
    expect(await screen.findByText(/Credentials are set for: authorization/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Token")).toBeNull();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Docs 2" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.calls("PATCH", `${B}/3`)).toHaveLength(1));
    expect(api.calls("PUT", `${B}/3/secrets`)).toHaveLength(0);
  });

  it("the edit page has its own text, the https hint, the tool and review state, and no Sync button while it works", async () => {
    await stubApi({ [`${B}/4`]: { ...row(4, "Docs"), impact: { tool_count: 4, agent_views: 0 } }, [B]: { connectors: [] } });
    at("/connectors/4");
    expect(await screen.findByText(/A change of the URL or the authentication syncs/)).toBeInTheDocument();
    expect(screen.queryByText(/The first sync runs when you save/)).toBeNull();
    expect(screen.getByText(/Use an https address\. http works only for a host on the private-hosts allow list, and only when the connector has no credentials/)).toBeInTheDocument();
    expect(screen.getByText("Status: Connected. Tools: 4. Waiting for review: 1. Connector: on.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Refresh tools" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Try the sync again" })).toBeNull();
  });

  it("the edit page of a failed connector offers the retry", async () => {
    await stubApi({ [`${B}/4`]: { ...row(4, "Docs", { status: "error", last_error: "connector_unavailable" }), impact: { tool_count: 0, agent_views: 0 } }, [B]: { connectors: [] } });
    at("/connectors/4");
    expect(await screen.findByRole("button", { name: "Try the sync again" })).toBeInTheDocument();
  });

  it.each([
    ["a stale sync", { last_synced_at: "2020-01-01T00:00:00Z" }, true],
    ["a fresh sync", {}, false],
  ] as const)("the edit page shows Sync missed only for %s", async (_name, extra, missed) => {
    await stubApi({ [`${B}/6`]: { ...row(6, "Docs", extra), impact: { tool_count: 1, agent_views: 0 } }, [B]: { connectors: [] } });
    at("/connectors/6");
    expect(await screen.findByText(/Status: Connected/)).toBeInTheDocument();
    expect(screen.queryByText("Sync missed") !== null).toBe(missed);
  });

  it("the edit page polls the connector and keeps what the user typed", async () => {
    let status = "connected";
    await stubApi({ [`${B}/5`]: () => ({ ...row(5, "Docs", { status }), impact: { tool_count: 4, agent_views: 0 } }), [B]: { connectors: [] } });
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    try {
      at("/connectors/5");
      expect(await screen.findByText(/Status: Connected/)).toBeInTheDocument();
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Typed" } });
      status = "error";
      await vi.advanceTimersByTimeAsync(CONNECTORS_REFETCH_MS);
      expect(await screen.findByText(/Status: Error/)).toBeInTheDocument();
      expect(screen.getByLabelText("Name")).toHaveValue("Typed");
    } finally { vi.useRealTimers(); }
  });
});
