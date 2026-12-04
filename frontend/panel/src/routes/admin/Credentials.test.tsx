import { fireEvent, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Credentials, freeColor, isStale } from "./Credentials";
import { queryClient } from "@agento/api";
import { renderAt, renderInLocale, stubApi, teardown } from "./testing";

const cred = (id: number, over: object = {}) => ({
  id, scope: "claude", label: `c${id}`, status: "ok", enabled: true, error_source: null,
  used_at: null, expires_at: null, token_limit: 1000, tokens_used: 100, call_count: 3, pct_free: 90,
  type: "oauth", limits: null, limits_at: null, priority: 0, ...over,
});
const login = (over: object = {}) => ({
  status: "waiting", verify_url: null, user_code: null, needs_code: false, error_code: null,
  expires_at: "2026-10-04T12:15:00Z", credential_id: null, conflict_label: null, is_new: false, ...over,
});
const two = { windows: [
  { label: "5h", used_pct: 25, resets_at: "2026-10-04T15:00:00Z" },
  { label: "Week", used_pct: 92.4, resets_at: null }], balance_usd: null };
afterEach(teardown);

describe("freeColor", () => {
  it("is green from 50% free, yellow from 20% to 49%, red below 20%", () => {
    expect([100, 50, 49, 45, 20, 19, 0].map(freeColor))
      .toEqual(["green", "green", "yellow", "yellow", "yellow", "red", "red"]);
  });
});

describe("isStale", () => {
  it("is true only when the limits were last read more than 5 minutes ago", () => {
    const now = Date.parse("2026-10-04T12:05:00Z");
    expect(isStale("2026-10-04T12:00:00Z", now)).toBe(false);
    expect(isStale("2026-10-04T11:59:59Z", now)).toBe(true);
    expect(isStale(null, now)).toBe(false);
  });
});

describe("Credentials", () => {
  it("marks old limits stale and reads the list again every minute without a reload", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(new Date("2026-10-04T12:06:00Z"));
    try {
      const api = await stubApi({ "/api/admin/credentials": [
        cred(1, { limits: two, limits_at: "2026-10-04T12:00:00Z" }),
        cred(2, { limits: two, limits_at: "2026-10-04T12:04:00Z" }),
        cred(3, { limits: { windows: [], balance_usd: 5 }, limits_at: "2026-10-04T12:00:00Z" })] });
      renderAt("/admin/credentials", <Credentials />);
      await screen.findByRole("progressbar", { name: "c2 5h free" });
      expect(within(screen.getAllByRole("row")[1]).getByText("Stale")).toBeInTheDocument();
      expect(within(screen.getAllByRole("row")[2]).queryByText("Stale")).toBeNull();
      expect(within(screen.getAllByRole("row")[3]).getByText("Stale")).toBeInTheDocument();
      expect(api.calls("GET", "/api/admin/credentials")).toHaveLength(1);
      await vi.advanceTimersByTimeAsync(60_000);
      await vi.waitFor(() => expect(api.calls("GET", "/api/admin/credentials")).toHaveLength(2));
    } finally {
      vi.useRealTimers();
    }
  });


  it("Clear error shows only on an error row and POSTs after the confirm", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1), cred(2, { status: "error", error_source: "auto" })],
      "POST /api/admin/credentials/2/clear-error": null,
    });
    renderAt("/admin/credentials", <Credentials />);
    const buttons = await screen.findAllByRole("button", { name: "Clear error" });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    const dialog = await screen.findByRole("dialog");
    expect(api.calls("POST", "/api/admin/credentials/2/clear-error")).toEqual([]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Clear error" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credentials/2/clear-error")).toHaveLength(1));
    expect(await screen.findByText("Error cleared on c2.")).toBeInTheDocument();
  });

  it("Enable shows only on a disabled credential and POSTs at once", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1), cred(2, { enabled: false })],
      "POST /api/admin/credentials/2/enable": null,
    });
    renderAt("/admin/credentials", <Credentials />);
    const buttons = await screen.findAllByRole("button", { name: "Enable" });
    expect(buttons).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Disable" })).toHaveLength(1);
    fireEvent.click(buttons[0]);
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credentials/2/enable")).toHaveLength(1));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(await screen.findByText("Credential c2 enabled.")).toBeInTheDocument();
  });

  it("Disable sends nothing on cancel", async () => {
    const api = await stubApi({ "/api/admin/credentials": [cred(1)] });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Disable" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" }));
    expect(api.calls("POST", "/api/admin/credentials/1/disable")).toEqual([]);
  });

  it("an error row names the CLI and the TUI, never an error message", async () => {
    await stubApi({ "/api/admin/credentials": [
      // A server that leaked error_msg would still not get it rendered.
      { ...cred(3, { status: "error", error_source: "operator" }), error_msg: "sk-secret-leak" }] });
    renderAt("/admin/credentials", <Credentials />);
    expect(await screen.findByText(/bin\/agento credential:list\./)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Usage" }));
    expect(await within(await screen.findByRole("dialog")).findByText(/Set by an operator/)).toBeInTheDocument();
    expect(screen.queryByText(/sk-secret-leak/)).toBeNull();
  });

  it("Free shows one bar per window, a balance, or a dash", async () => {
    await stubApi({ "/api/admin/credentials": [
      cred(1, { limits: two, limits_at: "2026-10-04T12:00:00Z" }),
      cred(2, { type: "openrouter_api_key", limits: { windows: [], balance_usd: 12.3456 } }),
      cred(3, { type: "anthropic_api_key", used_at: "2026-10-04T11:00:00Z", expires_at: "2026-11-04T11:00:00Z" }),
      cred(4, { limits: { windows: [], balance_usd: null } }),
      cred(5, { limits: null, limits_at: "2026-10-05T08:00:00Z" })] });
    renderAt("/admin/credentials", <Credentials />);
    expect(await screen.findByRole("progressbar", { name: "c1 5h free" })).toHaveAttribute("aria-valuenow", "75");
    expect(screen.getByRole("progressbar", { name: "c1 Week free" })).toHaveAttribute("aria-valuenow", "8");
    expect(screen.getByText("75%")).toBeInTheDocument();
    expect(screen.getByText("8%")).toBeInTheDocument();
    expect(screen.getByText("$12.35")).toBeInTheDocument();
    // rows[0] is the header; c3 has no limits, and its Free cell is its only dash.
    expect(within(screen.getAllByRole("row")[3]).getAllByText("—")).toHaveLength(1);
    // A check that ran and failed is not "does not apply".
    expect(within(screen.getAllByRole("row")[5]).getByText("Check failed")).toBeInTheDocument();
    // The local 24h share is no longer a column.
    expect(screen.queryByText("90%")).toBeNull();
  });

  it("in a language with its own digits, no number of the grid or the drawer keeps an ASCII digit", async () => {
    await stubApi({ "/api/admin/credentials": [cred(1, { label: "main", priority: 12, tokens_used: 1234567, limits: two, limits_at: new Date().toISOString() })] });
    renderInLocale("fa", "/admin/credentials", <Credentials />);
    const numericCells = (await screen.findAllByRole("cell")).slice(6, 8).map((cell) => cell.textContent);
    expect(numericCells).toEqual(["۱٬۲۳۴٬۵۶۷", "5h۷۵٪Week۸٪"]);
    expect(screen.getAllByRole("cell")[3]).toHaveTextContent("۱۲");
    fireEvent.click(screen.getByRole("button", { name: "Usage" }));
    const d = within(await screen.findByRole("dialog"));
    const fact = (name: string) => d.getByRole("rowheader", { name }).nextElementSibling?.textContent;
    expect([fact("Token limit (24h)"), fact("Tokens used (24h)"), fact("Calls (24h)"), fact("Local limit (24h)")])
      .toEqual(["۱٬۰۰۰", "۱٬۲۳۴٬۵۶۷", "۳", "۹۰٪"]);
    expect(fact("Priority")).toBe("۱۲");
    expect(fact("Week")).toBe("۸٪ free, reset time unknown");
  });

  it("the drawer shows the local limit, each window with its reset, and when it was checked", async () => {
    await stubApi({ "/api/admin/credentials": [cred(1, { limits: two, limits_at: "2026-10-04T12:00:00Z" })] });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Usage" }));
    const d = within(await screen.findByRole("dialog"));
    expect(d.getByText("Local limit (24h)")).toBeInTheDocument();
    expect(d.getByText("90%")).toBeInTheDocument();
    expect(d.getByText("5h")).toBeInTheDocument();
    expect(d.getByText(/75% free, resets/)).toBeInTheDocument();
    expect(d.getByText(/8% free, reset time unknown/)).toBeInTheDocument();
    expect(d.getByText("Checked")).toBeInTheDocument();
    expect(d.getByRole("rowheader", { name: "Priority" }).nextElementSibling).toHaveTextContent("0");
  });

  it("Re-login shows only on an enabled OAuth credential", async () => {
    await stubApi({ "/api/admin/credentials": [
      cred(1), cred(2, { type: "anthropic_api_key" }), cred(3, { enabled: false })] });
    renderAt("/admin/credentials", <Credentials />);
    expect(await screen.findAllByRole("button", { name: "Re-login" })).toHaveLength(1);
  });

  it("a code flow posts the pasted code", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)],
      "POST /api/admin/credentials/1/login": { id: 7 },
      "/api/admin/credential-logins/7": login({ verify_url: "https://claude.ai/oauth/authorize?x=1", needs_code: true }),
      "POST /api/admin/credential-logins/7/code": null,
    });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Re-login" }));
    const d = within(await screen.findByRole("dialog"));
    const link = await d.findByRole("link", { name: "Open the login page" });
    expect(link).toHaveAttribute("href", "https://claude.ai/oauth/authorize?x=1");
    const field = d.getByLabelText("Paste the code from the login page");
    fireEvent.change(field, { target: { value: "has space" } });
    fireEvent.click(d.getByRole("button", { name: "Save" }));
    expect(await d.findByText(/no spaces/)).toBeInTheDocument();
    expect(api.calls("POST", "/api/admin/credential-logins/7/code")).toEqual([]);
    fireEvent.change(field, { target: { value: "abc#state" } });
    fireEvent.click(d.getByRole("button", { name: "Save" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credential-logins/7/code")).toHaveLength(1));
    expect(api.calls("POST", "/api/admin/credential-logins/7/code")[0].body).toEqual({ code: "abc#state" });
    expect(await d.findByText("Checking…")).toBeInTheDocument();
  });

  it("a device flow shows the link in a new tab and the user code", async () => {
    await stubApi({
      "/api/admin/credentials": [cred(1)],
      "POST /api/admin/credentials/1/login": { id: 8 },
      "/api/admin/credential-logins/8": login({ verify_url: "https://auth.openai.com/codex/device", user_code: "ABCD-EFGH" }),
    });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Re-login" }));
    const d = within(await screen.findByRole("dialog"));
    const link = await d.findByRole("link", { name: "Open the login page" });
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(d.getByText("ABCD-EFGH")).toBeInTheDocument();
    expect(d.getByRole("button", { name: "Copy" })).toBeInTheDocument();
    expect(d.queryByLabelText("Paste the code from the login page")).toBeNull();
  });

  it("done shows the success mark, refreshes the list, and reads it again on close", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)],
      "POST /api/admin/credentials/1/login": { id: 9 },
      "/api/admin/credential-logins/9": login({ status: "done" }),
    });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Re-login" }));
    expect(await screen.findByText("Signed in. The credential is saved.")).toBeInTheDocument();
    expect(within(screen.getByRole("dialog")).getByRole("status")).toContainElement(
      screen.getByText("Signed in. The credential is saved."));
    await vi.waitFor(() => expect(api.calls("GET", "/api/admin/credentials")).toHaveLength(2));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Close" }));
    expect(api.calls("POST", "/api/admin/credential-logins/9/cancel")).toEqual([]);
    await vi.waitFor(() => expect(api.calls("GET", "/api/admin/credentials")).toHaveLength(3));
  });

  it("a failed login shows a fixed sentence and Try again starts a new one", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)],
      "POST /api/admin/credentials/1/login": { id: 10 },
      "/api/admin/credential-logins/10": login({ status: "failed", error_code: "busy" }),
    });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Re-login" }));
    expect(await screen.findByText(/A run was using the credential/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credentials/1/login")).toHaveLength(2));
  });

  it.each([
    ["en", "a known code", { error: "server words", code: "LOGIN_ALREADY_RUNNING" }, "Re-login", "A sign-in for this credential is already in progress."],
    ["pl", "a known code", { error: "server words", code: "LOGIN_ALREADY_RUNNING" }, "Zaloguj ponownie", "Logowanie tego poświadczenia już trwa."],
    ["pl", "no code", { error: "server words" }, "Zaloguj ponownie", "Nie udało się rozpocząć logowania."],
  ])("a refused start shows in %s the text of %s, never the server's", async (tag, _name, body, relogin, text) => {
    await stubApi({
      "/api/admin/credentials": [cred(1)],
      "POST /api/admin/credentials/1/login": () => new Response(JSON.stringify(body), { status: 409 }),
    });
    renderInLocale(tag, "/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: relogin }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(await dialog.findByText(text)).toBeInTheDocument();
    expect(dialog.queryByText(/server words/)).toBeNull();
  });

  it.each([
    ["en", "Credentials", "Last used", "Usage", "Credentials · Agento"],
    ["pl", "Poświadczenia", "Ostatnie użycie", "Użycie", "Poświadczenia · Agento"],
  ])("shows the screen in %s", async (tag, title, column, action, tab) => {
    await stubApi({ "/api/admin/credentials": [cred(1)] });
    renderInLocale(tag, "/admin/credentials", <Credentials />);
    expect(await screen.findByRole("button", { name: action })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: title })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: column })).toBeInTheDocument();
    expect(document.title).toBe(tab);
  });

  it("shows the limits and a failed login in Polish", async () => {
    await stubApi({
      "/api/admin/credentials": [cred(1, { limits: two, limits_at: "2026-10-04T12:00:00Z" })],
      "POST /api/admin/credentials/1/login": { id: 31 },
      "/api/admin/credential-logins/31": login({ status: "failed", error_code: "expired" }),
    });
    renderInLocale("pl", "/admin/credentials", <Credentials />);
    expect(await screen.findByRole("progressbar", { name: "c1 Tydzień: wolne" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Zaloguj ponownie" }));
    const dialog = within(await screen.findByRole("dialog", { name: "Ponowne logowanie: c1" }));
    expect(await dialog.findByText("Logowanie trwało zbyt długo i wygasło.")).toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Spróbuj ponownie" })).toBeInTheDocument();
  });

  it("closing while active cancels the login", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)],
      "POST /api/admin/credentials/1/login": { id: 11 },
      "/api/admin/credential-logins/11": login({ verify_url: "https://auth.openai.com/x", user_code: "ABCD-EFGH" }),
      "POST /api/admin/credential-logins/11/cancel": null,
    });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Re-login" }));
    const d = within(await screen.findByRole("dialog"));
    await d.findByText("ABCD-EFGH");
    fireEvent.click(d.getByRole("button", { name: "Close" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credential-logins/11/cancel")).toHaveLength(1));
  });

  it("closing before the first status answer still cancels", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)],
      "POST /api/admin/credentials/1/login": { id: 12 },
      "/api/admin/credential-logins/12": new Promise(() => undefined),
      "POST /api/admin/credential-logins/12/cancel": null,
    });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Re-login" }));
    const d = within(await screen.findByRole("dialog"));
    await vi.waitFor(() => expect(api.calls("GET", "/api/admin/credential-logins/12")).toHaveLength(1));
    fireEvent.click(d.getByRole("button", { name: "Close" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credential-logins/12/cancel")).toHaveLength(1));
  });

  it("a start that answers after its modal closed is cancelled, even when the same credential was reopened", async () => {
    let first: (v: unknown) => void = () => undefined;
    let starts = 0;
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)],
      "POST /api/admin/credentials/1/login": () => (++starts === 1
        ? new Promise((resolve) => { first = resolve; })
        : new Response(JSON.stringify({ error: "server words", code: "LOGIN_ALREADY_RUNNING" }), { status: 409 })),
      "POST /api/admin/credential-logins/21/cancel": null,
    });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Re-login" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Close" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Re-login" }));
    await within(await screen.findByRole("dialog")).findByText("A sign-in for this credential is already in progress.");
    first({ id: 21 });
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credential-logins/21/cancel")).toHaveLength(1));
  });

  it("priority: Enter saves, Esc does not, the click does not open the drawer, out of range shows the error", async () => {
    const api = await stubApi({ "/api/admin/credentials": [cred(1, { priority: 3 })], "POST /api/admin/credentials/1/priority": null });
    renderAt("/admin/credentials", <Credentials />);
    const open = async () => {
      fireEvent.click(await screen.findByRole("button", { name: "Change the priority of c1 (3)" }));
      return screen.findByLabelText("Priority");
    };
    let field = await open();
    await vi.waitFor(() => expect(field).toHaveFocus());
    expect(screen.queryByRole("dialog", { name: "Credential c1" })).toBeNull();
    fireEvent.change(field, { target: { value: "9" } });
    fireEvent.keyDown(field, { key: "Escape" });
    await vi.waitFor(() => expect(screen.queryByLabelText("Priority")).toBeNull());
    field = await open();
    fireEvent.change(field, { target: { value: "1001" } });
    fireEvent.keyDown(field, { key: "Enter" });
    expect(await screen.findByText("The priority must be a whole number from 0 to 1000.")).toBeInTheDocument();
    fireEvent.change(field, { target: { value: "7" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credentials/1/priority")).toHaveLength(1));
    expect(api.calls("POST", "/api/admin/credentials/1/priority")[0].body).toEqual({ priority: 7 });
    await vi.waitFor(() => expect(api.calls("GET", "/api/admin/credentials")).toHaveLength(2));
    expect(screen.queryByRole("dialog", { name: "Credential c1" })).toBeNull();
  });

  it("priority: the hover tip shows on hover, and is gone while the popover is open", async () => {
    await stubApi({ "/api/admin/credentials": [cred(1, { priority: 3 })] });
    renderAt("/admin/credentials", <Credentials />);
    const btn = await screen.findByRole("button", { name: "Change the priority of c1 (3)" });
    await userEvent.hover(btn);
    expect(await screen.findByText("Change priority")).toBeInTheDocument();
    await userEvent.click(btn);
    await screen.findByLabelText("Priority");
    await vi.waitFor(() => expect(screen.queryByText("Change priority")).toBeNull());
  });

  it("without edit the priority is a number, not a button", async () => {
    await stubApi({ "/api/admin/credentials": [cred(1, { priority: 3 })] }, ["admin.credentials"]);
    renderAt("/admin/credentials", <Credentials />);
    expect(await screen.findByRole("columnheader", { name: "Priority" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Change the priority/ })).toBeNull();
    expect(screen.getAllByRole("cell")[3]).toHaveTextContent("3");
  });
});

const SCOPES = [
  { scope: "claude", modes: ["interactive_oauth"] },
  { scope: "codex", modes: ["api_key", "interactive_oauth"] },
  { scope: "openrouter", modes: ["api_key"] },
];
/** The key field; a Type control may also hold an "API key" radio. */
const KEY = { selector: "input[type=password]" };
const refused = (status: number, body: object) => () => new Response(JSON.stringify({ error: "server words", ...body }), { status });

/** Opens the add modal and fills the form; `secret` only for an API-key scope. */
async function fillForm({ scope, label, priority, secret, add = "Add credential", names = { scope: "Scope", label: "Label", priority: "Priority", secret: "API key" } }: {
  scope: string; label: string; priority?: string; secret?: string; add?: string;
  names?: { scope: string; label: string; priority: string; secret: string };
}) {
  fireEvent.click(await screen.findByRole("button", { name: add }));
  const dialog = await screen.findByRole("dialog", { name: add });
  const d = within(dialog);
  fireEvent.click(await d.findByRole("combobox", { name: names.scope }));
  fireEvent.click(await screen.findByRole("option", { name: scope, hidden: true }));
  fireEvent.change(d.getByLabelText(names.label), { target: { value: label } });
  if (priority !== undefined) fireEvent.change(d.getByLabelText(names.priority), { target: { value: priority } });
  if (secret !== undefined) fireEvent.change(d.getByLabelText(names.secret, KEY), { target: { value: secret } });
  return d;
}

describe("Add credential", () => {
  it("Add credential is hidden without admin.credentials.create", async () => {
    await stubApi({ "/api/admin/credentials": [cred(1)] }, ["admin.credentials", "admin.credentials.edit"]);
    renderAt("/admin/credentials", <Credentials />);
    await screen.findByText("c1");
    expect(screen.queryByRole("button", { name: "Add credential" })).toBeNull();
  });

  it("OAuth: the form POSTs scope, label, mode, priority and no secret, then shows the login URL in the same modal", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": { login_id: 40 },
      "/api/admin/credential-logins/40": login({ verify_url: "https://auth.openai.com/codex/device", user_code: "ABCD-EFGH", is_new: true }),
    });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Add credential" }));
    const continueButton = await within(await screen.findByRole("dialog", { name: "Add credential" })).findByRole("button", { name: "Continue" });
    expect(continueButton).toBeDisabled();
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const d = await fillForm({ scope: "claude", label: "  main ", priority: "5" });
    expect(d.queryByLabelText("API key", KEY)).toBeNull();
    fireEvent.click(d.getByRole("button", { name: "Continue" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credentials")).toHaveLength(1));
    expect(api.calls("POST", "/api/admin/credentials")[0].body).toEqual({ scope: "claude", label: "main", mode: "interactive_oauth", priority: 5 });
    const signIn = within(await screen.findByRole("dialog", { name: "Sign in — main" }));
    expect(await signIn.findByRole("link", { name: "Open the login page" })).toHaveAttribute("href", "https://auth.openai.com/codex/device");
    expect(signIn.getByText("ABCD-EFGH")).toBeInTheDocument();
  });

  it("API key: the form POSTs the trimmed secret, shows Saving…, then the wait text after 10 s (fake timers), and on done closes with the notification", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let status = "pending";
      const api = await stubApi({
        "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
        "POST /api/admin/credentials": { login_id: 41 },
        "/api/admin/credential-logins/41": () => login({ status, is_new: true, credential_id: status === "done" ? 5 : null }),
      });
      renderAt("/admin/credentials", <Credentials />);
      const d = await fillForm({ scope: "openrouter", label: "or", secret: "  sk-or-1  " });
      fireEvent.click(d.getByRole("button", { name: "Save" }));
      await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credentials")).toHaveLength(1));
      expect(api.calls("POST", "/api/admin/credentials")[0].body).toEqual({ scope: "openrouter", label: "or", mode: "api_key", priority: 0, secret: "sk-or-1" });
      expect(await d.findByText("Saving…")).toBeInTheDocument();
      expect(d.queryByText("Waiting for the worker. This can take up to a minute.")).toBeNull();
      await vi.advanceTimersByTimeAsync(10_000);
      expect(await d.findByText("Waiting for the worker. This can take up to a minute.")).toBeInTheDocument();
      status = "done";
      await vi.advanceTimersByTimeAsync(2_000);
      expect(await screen.findByText("Credential or added.")).toBeInTheDocument();
      await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      await vi.waitFor(() => expect(api.calls("GET", "/api/admin/credentials").length).toBeGreaterThan(1));
    } finally {
      vi.useRealTimers();
    }
  });

  it("API key: the secret is not kept in the mutation cache after the save", async () => {
    await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": { login_id: 44 },
      "/api/admin/credential-logins/44": login({ status: "waiting", is_new: true }),
    });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "openrouter", label: "or", secret: "sk-or-keep" });
    fireEvent.click(d.getByRole("button", { name: "Save" }));
    await vi.waitFor(() => expect(d.queryByLabelText("API key", KEY)).toBeNull());
    expect(JSON.stringify(queryClient.getMutationCache().getAll().map((m) => m.state.variables))).not.toContain("sk-or-keep");
  });

  it("Type shows only the modes of the chosen scope", async () => {
    await stubApi({ "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "codex", label: "x" });
    expect(d.getAllByRole("radio")).toHaveLength(2);
    expect(d.getByRole("radio", { name: "Sign in (OAuth)" })).toBeChecked();
    expect(d.queryByLabelText("API key", KEY)).toBeNull();
    fireEvent.click(d.getByRole("radio", { name: "API key" }));
    expect(d.getByLabelText("API key", KEY)).toHaveAttribute("autocomplete", "off");
    fireEvent.click(d.getByRole("combobox", { name: "Scope" }));
    fireEvent.click(await screen.findByRole("option", { name: "claude", hidden: true }));
    expect(d.queryByRole("radio")).toBeNull();
    expect(d.getByText("Sign in (OAuth)")).toBeInTheDocument();
    expect(d.queryByLabelText("API key", KEY)).toBeNull();
  });

  it.each([
    ["en", { add: "Add credential", scope: "Scope", label: "Label", priority: "Priority", secret: "API key" }, "Continue", "Name taken by credential id: 3"],
    ["pl", { add: "Dodaj poświadczenie", scope: "Zakres", label: "Etykieta", priority: "Priorytet", secret: "Klucz API" }, "Dalej", "Nazwa zajęta w poświadczeniu (credential id: 3)"],
  ])("label taken: in %s the text with the holder id under Label", async (tag, names, submit, text) => {
    await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": refused(409, { code: "CREDENTIAL_LABEL_TAKEN", params: { id: 3 }, credential_id: 3 }),
    });
    renderInLocale(tag, "/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "claude", label: "main", add: names.add, names });
    fireEvent.click(d.getByRole("button", { name: submit }));
    await vi.waitFor(() => expect(d.getByLabelText(names.label)).toHaveAccessibleDescription(text));
    await vi.waitFor(() => expect(d.getByLabelText(names.label)).toHaveFocus());
    expect(d.queryByText(/server words/)).toBeNull();
  });

  it("invalid_secret: back to step 1, key field empty, error shown", async () => {
    await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": { login_id: 42 },
      "/api/admin/credential-logins/42": login({ status: "failed", error_code: "invalid_secret", is_new: true }),
    });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "openrouter", label: "or", priority: "4", secret: "sk-bad" });
    fireEvent.click(d.getByRole("button", { name: "Save" }));
    await vi.waitFor(() => expect(d.getByLabelText("API key", KEY)).toHaveAccessibleDescription("The API key was refused. Check it and paste it again."));
    expect(d.getByLabelText("API key", KEY)).toHaveValue("");
    expect(d.getByLabelText("API key", KEY)).toHaveFocus();
    expect(d.getByLabelText("Label")).toHaveValue("or");
    expect(d.getByLabelText("Priority")).toHaveValue("4");
    expect(screen.getByRole("dialog", { name: "Add credential" })).toBeInTheDocument();
  });

  it("label_taken at save: Change name returns to the form with fields kept", async () => {
    await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": { login_id: 43 },
      "/api/admin/credential-logins/43": login({ status: "failed", error_code: "label_taken", credential_id: 4, is_new: true }),
    });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "claude", label: "main", priority: "5" });
    fireEvent.click(d.getByRole("button", { name: "Continue" }));
    expect(await d.findByText("Name taken by credential id: 4")).toBeInTheDocument();
    fireEvent.click(d.getByRole("button", { name: "Change name" }));
    const label = await d.findByLabelText("Label");
    expect(label).toHaveValue("main");
    expect(label).toHaveAccessibleDescription("Name taken by credential id: 4");
    expect(d.getByLabelText("Priority")).toHaveValue("5");
    expect(d.getByRole("combobox", { name: "Scope" })).toHaveValue("claude");
  });

  it("conflict: warning with Disable the new one, which POSTs /disable", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": { login_id: 44 },
      "/api/admin/credential-logins/44": login({ status: "done", credential_id: 6, conflict_label: "old", is_new: true }),
      "POST /api/admin/credentials/6/disable": null,
    });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "claude", label: "main" });
    fireEvent.click(d.getByRole("button", { name: "Continue" }));
    expect(await d.findByText("This account already backs «old». Two credentials on one account race on the refresh token."))
      .toBeInTheDocument();
    expect(d.getByRole("button", { name: "Keep both" })).toBeInTheDocument();
    fireEvent.click(d.getByRole("button", { name: "Disable the new one" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credentials/6/disable")).toHaveLength(1));
    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("conflict without edit offers only Keep both, which closes with the notification", async () => {
    await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": { login_id: 45 },
      "/api/admin/credential-logins/45": login({ status: "done", credential_id: 6, conflict_label: "old", is_new: true }),
    }, ["admin.credentials", "admin.credentials.create"]);
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "claude", label: "main" });
    fireEvent.click(d.getByRole("button", { name: "Continue" }));
    fireEvent.click(await d.findByRole("button", { name: "Keep both" }));
    expect(screen.queryByRole("button", { name: "Disable the new one" })).toBeNull();
    expect(await screen.findByText("Credential main added.")).toBeInTheDocument();
  });

  it("closing during a login cancels it, and the list is not read again", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": { login_id: 46 },
      "/api/admin/credential-logins/46": login({ verify_url: "https://auth.openai.com/x", user_code: "ABCD-EFGH", is_new: true }),
      "POST /api/admin/credential-logins/46/cancel": null,
    });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "claude", label: "main" });
    fireEvent.click(d.getByRole("button", { name: "Continue" }));
    await d.findByText("ABCD-EFGH");
    fireEvent.click(d.getByRole("button", { name: "Close" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credential-logins/46/cancel")).toHaveLength(1));
    expect(screen.queryByText("Credential main added.")).toBeNull();
    expect(api.calls("GET", "/api/admin/credentials")).toHaveLength(1);
  });

  it("a register that answers after its modal closed is cancelled", async () => {
    let answer: (v: unknown) => void = () => undefined;
    const api = await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": () => new Promise((resolve) => { answer = resolve; }),
      "POST /api/admin/credential-logins/47/cancel": null,
    });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "claude", label: "main" });
    fireEvent.click(d.getByRole("button", { name: "Continue" }));
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credentials")).toHaveLength(1));
    fireEvent.click(d.getByRole("button", { name: "Close" }));
    answer({ login_id: 47 });
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credential-logins/47/cancel")).toHaveLength(1));
  });

  it("a refusal on an API-key form keeps the key; a form-level refusal takes the focus and is announced", async () => {
    await stubApi({
      "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES,
      "POST /api/admin/credentials": refused(409, { code: "LOGIN_ALREADY_RUNNING" }),
    });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "openrouter", label: "or", secret: "sk-or-1" });
    fireEvent.click(d.getByRole("button", { name: "Save" }));
    const alert = await d.findByRole("alert");
    expect(alert).toHaveTextContent("A sign-in for this credential is already in progress.");
    await vi.waitFor(() => expect(alert).toHaveFocus());
    expect(d.getByLabelText("API key", KEY)).toHaveValue("sk-or-1");
    expect(d.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("Type shows the default sign-in first, whatever the server's order", async () => {
    await stubApi({ "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "codex", label: "x" });
    expect(d.getAllByRole("radio").map((r) => r.getAttribute("value"))).toEqual(["interactive_oauth", "api_key"]);
  });

  it("an empty priority says why the form cannot be sent", async () => {
    await stubApi({ "/api/admin/credentials": [cred(1)], "/api/admin/credential-scopes": SCOPES });
    renderAt("/admin/credentials", <Credentials />);
    const d = await fillForm({ scope: "claude", label: "main", priority: "" });
    expect(d.getByLabelText("Priority")).toHaveAccessibleDescription(expect.stringContaining("The priority must be a whole number from 0 to 1000."));
    expect(d.getByRole("button", { name: "Continue" })).toBeDisabled();
  });

  it("two quick Enters on a priority send one request", async () => {
    const api = await stubApi({
      "/api/admin/credentials": [cred(1, { priority: 3 })],
      "POST /api/admin/credentials/1/priority": () => new Promise(() => undefined),
    });
    renderAt("/admin/credentials", <Credentials />);
    fireEvent.click(await screen.findByRole("button", { name: "Change the priority of c1 (3)" }));
    const field = await screen.findByLabelText("Priority");
    fireEvent.change(field, { target: { value: "7" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await vi.waitFor(() => expect(api.calls("POST", "/api/admin/credentials/1/priority")).toHaveLength(1));
    fireEvent.keyDown(field, { key: "Enter" });
    await new Promise((r) => setTimeout(r, 50));
    expect(api.calls("POST", "/api/admin/credentials/1/priority")).toHaveLength(1);
  });
});
