// The pages that need no session: the Login "forgot" link, /reset and /invite.
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { QueryClientProvider, getUser, queryClient } from "@agento/api";
import { AgentoUiProvider } from "@agento/ui";
import { ThemeAttribute } from "./App";
import { SessionI18n } from "./I18n";
import { routes } from "./router";
import { servedBootstrap, servedCatalog, sessionBody, sessionLocale, stubRoutes, teardown } from "./routes/admin/testing";

afterEach(() => { teardown(); window.history.replaceState(null, "", "/"); });
beforeEach(() => { window.history.replaceState(null, "", "/"); });

const refusal = (status: number, body: unknown) => () => new Response(JSON.stringify(body), { status });
const BOOT = (canReset: boolean, tag = "en") => ({ "GET /api/panel/bootstrap": () => servedBootstrap(tag, canReset) });

/** Opens `url` as a visitor does: the address bar holds it, then the router starts. */
function open(url: string) {
  window.history.replaceState(null, "", url);
  const router = createMemoryRouter(routes, { initialEntries: [url.split("#")[0]] });
  // The app renders under StrictMode (main.tsx): effects set up, clean up and set up again.
  render(
    <StrictMode>
      <AgentoUiProvider env="test">
        <QueryClientProvider client={queryClient}><SessionI18n><RouterProvider router={router} /></SessionI18n></QueryClientProvider>
      </AgentoUiProvider>
    </StrictMode>,
  );
  return router;
}
const type = (label: RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe("public pages: layout", () => {
  it.each(["/login", "/reset", "/invite#t"])("%s is a card in the middle with the product name", async (url) => {
    stubRoutes(BOOT(true));
    open(url);
    const name = await screen.findByText("Agento");
    expect(name.nextElementSibling?.tagName).toBe("DIV");
    expect((name.parentElement as HTMLElement).style.maxWidth).toBe("400px");
    expect((name.closest("main") as HTMLElement).style.minHeight).toBe("100dvh");
  });
});

describe("public pages: theme", () => {
  it("the kit stylesheet gets the theme outside the signed-in shell", () => {
    delete document.documentElement.dataset.theme;
    render(<AgentoUiProvider env="test" forceColorScheme="dark"><ThemeAttribute /></AgentoUiProvider>);
    expect(document.documentElement.dataset.theme).toBe("dark");
  });
});

describe("Login: forgot password", () => {
  it("shows the link when the server can mail a reset, and it opens /reset", async () => {
    stubRoutes(BOOT(true));
    const router = open("/login");
    fireEvent.click(await screen.findByRole("link", { name: "Forgot your password?" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/reset"));
  });

  it.each([["can_reset is false", false], ["the read failed", null]])("hides the link when %s", async (_name, canReset) => {
    stubRoutes(canReset === null ? { "GET /api/panel/bootstrap": refusal(500, { error: "x" }) } : BOOT(canReset));
    open("/login");
    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Forgot your password?" })).toBeNull();
  });

  it("reads in Polish", async () => {
    stubRoutes(BOOT(true, "pl"));
    open("/login");
    expect(await screen.findByRole("link", { name: "Nie pamiętasz hasła?" })).toBeInTheDocument();
  });
});

describe("/reset", () => {
  it("clears the fragment on load, before any form shows, and sends the token in the body only", async () => {
    const api = stubRoutes({ ...BOOT(false), "POST /api/password-reset/confirm": () => ({}) });
    open("/reset#secret-token");
    expect(window.location.hash).toBe("");
    expect(window.location.pathname).toBe("/reset");
    fireEvent.change(await screen.findByLabelText(/^New password(?! again)/), { target: { value: "a-long-password-1" } });
    type(/^New password again/, "a-long-password-1");
    fireEvent.click(screen.getByRole("button", { name: "Save password" }));
    expect(await screen.findByText("Password changed")).toBeInTheDocument();
    const call = api.fetchMock.mock.calls.find(([u]) => String(u).endsWith("/api/password-reset/confirm"))!;
    expect(String(call[0])).not.toContain("secret-token");
    expect(JSON.parse(String(call[1]?.body))).toEqual({ token: "secret-token", password: "a-long-password-1" });
    expect(screen.getByRole("link", { name: "Back to sign in" })).toHaveAttribute("href", "/login");
  });

  it("two passwords that differ send nothing", async () => {
    const api = stubRoutes({ ...BOOT(false), "POST /api/password-reset/confirm": () => ({}) });
    open("/reset#t");
    fireEvent.change(await screen.findByLabelText(/^New password(?! again)/), { target: { value: "a-long-password-1" } });
    type(/^New password again/, "a-long-password-2");
    fireEvent.click(screen.getByRole("button", { name: "Save password" }));
    // The mismatch belongs to the second field: it is marked invalid and its text is under it.
    const again = screen.getByLabelText(/^New password again/);
    await waitFor(() => expect(again).toHaveAttribute("aria-invalid", "true"));
    expect(screen.getByLabelText(/^New password(?! again)/)).not.toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("The two passwords are not the same.")).toBeInTheDocument();
    expect(api.paths()).not.toContain("POST /api/password-reset/confirm");
  });

  it("a refused token shows a clear 'not valid' state with a new link and the way back", async () => {
    stubRoutes({ ...BOOT(true), "POST /api/password-reset/confirm": refusal(400, { error: "x", code: "TOKEN_INVALID" }) });
    open("/reset#old");
    fireEvent.change(await screen.findByLabelText(/^New password(?! again)/), { target: { value: "a-long-password-1" } });
    type(/^New password again/, "a-long-password-1");
    fireEvent.click(screen.getByRole("button", { name: "Save password" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This link is not valid");
    expect(screen.getByRole("link", { name: "Back to sign in" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Send a new link" }));
    expect(await screen.findByRole("button", { name: "Send link" })).toBeInTheDocument();
  });

  it("a weak password shows the length rule from the server's params", async () => {
    stubRoutes({ ...BOOT(false), "POST /api/password-reset/confirm": refusal(400, { error: "x", code: "PASSWORD_INVALID", params: { min: 12, max: 1024 } }) });
    open("/reset#t");
    fireEvent.change(await screen.findByLabelText(/^New password(?! again)/), { target: { value: "short" } });
    type(/^New password again/, "short");
    fireEvent.click(screen.getByRole("button", { name: "Save password" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The password must have 12 to 1,024 characters.");
  });

  it("with no token it asks for the address and answers the same way for any address", async () => {
    const api = stubRoutes({ ...BOOT(true), "POST /api/password-reset/request": () => new Response("{}", { status: 202 }) });
    open("/reset");
    fireEvent.change(await screen.findByLabelText(/^E-mail address/), { target: { value: " Ann@Example.com " } });
    fireEvent.click(screen.getByRole("button", { name: "Send link" }));
    expect(await screen.findByText("Check your e-mail")).toBeInTheDocument();
    const call = api.fetchMock.mock.calls.find(([u]) => String(u).endsWith("/api/password-reset/request"))!;
    expect(JSON.parse(String(call[1]?.body))).toEqual({ username: "ann@example.com" });
  });

  it("with no token and no mail set up it says that reset is not available", async () => {
    stubRoutes(BOOT(false));
    open("/reset");
    expect(await screen.findByText("Password reset by e-mail is not set up. Ask an administrator.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Send link" })).toBeNull();
  });

  it("a rate limit on the request shows its text", async () => {
    stubRoutes({ ...BOOT(true), "POST /api/password-reset/request": refusal(429, { error: "x", code: "RATE_LIMITED" }) });
    open("/reset");
    fireEvent.change(await screen.findByLabelText(/^E-mail address/), { target: { value: "ann@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Send link" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Too many requests. Try again later.");
  });

  it("is open to a visitor with no session, in Polish too", async () => {
    stubRoutes(BOOT(true, "pl"));
    open("/reset");
    expect(await screen.findByRole("button", { name: "Wyślij link" })).toBeInTheDocument();
    expect(document.title).toBe("Reset hasła · Agento");
  });
});

describe("a second mailed link opened in a tab that is already on the page", () => {
  /** The browser changes only the fragment and fires `hashchange`; the router runs no loader. */
  const followLink = (url: string) => {
    window.history.replaceState(null, "", url);
    act(() => { window.dispatchEvent(new HashChangeEvent("hashchange")); });
  };
  const setPassword = (button: string) => {
    fireEvent.change(screen.getByLabelText(/^New password(?! again)/), { target: { value: "a-long-password-1" } });
    type(/^New password again/, "a-long-password-1");
    fireEvent.click(screen.getByRole("button", { name: button }));
  };

  it("/reset: the new token replaces the old one and the address bar is cleared", async () => {
    const api = stubRoutes({ ...BOOT(false), "POST /api/password-reset/confirm": () => ({}) });
    open("/reset#old-token");
    await screen.findByLabelText(/^New password(?! again)/);
    followLink("/reset#new-token");
    expect(window.location.hash).toBe("");
    setPassword("Save password");
    await screen.findByText("Password changed");
    const call = api.fetchMock.mock.calls.find(([u]) => String(u).endsWith("/api/password-reset/confirm"))!;
    expect(JSON.parse(String(call[1]?.body)).token).toBe("new-token");
  });

  it("/reset: a new link also replaces the request form", async () => {
    stubRoutes({ ...BOOT(true), "POST /api/password-reset/confirm": () => ({}) });
    open("/reset");
    await screen.findByRole("button", { name: "Send link" });
    followLink("/reset#new-token");
    expect(await screen.findByRole("button", { name: "Save password" })).toBeInTheDocument();
    expect(window.location.hash).toBe("");
  });

  it("/invite: the new token replaces the old one, also after 'not valid', and the address bar is cleared", async () => {
    const api = stubRoutes({
      ...BOOT(false),
      "POST /api/invitations/accept": () => sessionBody({ ui_locale: null, locale: sessionLocale("en") }),
      "GET /api/session": () => sessionBody({ ui_locale: null, locale: sessionLocale("en") }),
      "GET /api/panel/i18n/en": () => servedCatalog("en"),
    });
    open("/invite");
    await screen.findByRole("alert");
    followLink("/invite#new-token");
    expect(window.location.hash).toBe("");
    setPassword("Save password and sign in");
    await waitFor(() => expect(getUser()?.username).toBe("ann"));
    const call = api.fetchMock.mock.calls.find(([u]) => String(u).endsWith("/api/invitations/accept"))!;
    expect(JSON.parse(String(call[1]?.body)).token).toBe("new-token");
  });

  /** A request for the OLD link that answers after the new link is on the page. */
  const late = () => {
    let release: (r: Response) => void = () => {};
    const pending = new Promise<Response>((resolve) => { release = resolve; });
    // The request can start after the new link came (the sign-in waits one tick), so the promise exists first.
    return {
      answer: () => pending,
      /** Answers inside `act`, waits until the page has read the body, then lets the microtasks that follow run. */
      release: async (r: Response) => {
        const read = new Promise<void>((done) => { const json = r.json.bind(r); r.json = () => json().finally(done); });
        await act(async () => { release(r); await read; });
        await act(async () => { for (let i = 0; i < 25; i++) await Promise.resolve(); });
      },
    };
  };
  const refused = () => new Response(JSON.stringify({ error: "x", code: "TOKEN_INVALID" }), { status: 400 });

  it("/reset: a late 'not valid' for the old link keeps the new token and empties the fields", async () => {
    const old = late();
    let calls = 0;
    const api = stubRoutes({
      ...BOOT(true),
      "POST /api/password-reset/confirm": () => (++calls === 1 ? old.answer() : ({})),
    });
    open("/reset#old-token");
    await screen.findByLabelText(/^New password(?! again)/);
    setPassword("Save password");
    followLink("/reset#new-token");
    expect(screen.getByLabelText(/^New password(?! again)/)).toHaveValue("");
    await old.release(refused());
    expect(screen.getByRole("button", { name: "Save password" })).toBeInTheDocument();
    setPassword("Save password");
    await screen.findByText("Password changed");
    const bodies = api.fetchMock.mock.calls.filter(([u]) => String(u).endsWith("/confirm")).map(([, i]) => JSON.parse(String(i?.body)).token);
    expect(bodies).toEqual(["old-token", "new-token"]);
  });

  it("/reset: a late success for the old link does not end the page of the new link", async () => {
    const old = late();
    stubRoutes({ ...BOOT(false), "POST /api/password-reset/confirm": () => old.answer() });
    open("/reset#old-token");
    await screen.findByLabelText(/^New password(?! again)/);
    setPassword("Save password");
    followLink("/reset#new-token");
    await old.release(new Response("{}", { status: 200 }));
    expect(screen.queryByText("Password changed")).toBeNull();
    expect(screen.getByRole("button", { name: "Save password" })).toBeInTheDocument();
  });

  it("/reset: a late answer of the link request does not replace the form of the new link", async () => {
    const old = late();
    stubRoutes({ ...BOOT(true), "POST /api/password-reset/request": () => old.answer() });
    open("/reset");
    fireEvent.change(await screen.findByLabelText(/^E-mail address/), { target: { value: "ann@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Send link" }));
    followLink("/reset#new-token");
    await screen.findByRole("button", { name: "Save password" });
    await old.release(new Response("{}", { status: 200 }));
    expect(screen.getByRole("button", { name: "Save password" })).toBeInTheDocument();
  });

  it("/invite: a late 'not valid' for the old link keeps the new token", async () => {
    const old = late();
    let calls = 0;
    const api = stubRoutes({
      ...BOOT(false),
      "POST /api/invitations/accept": () => (++calls === 1 ? old.answer() : sessionBody({ ui_locale: null, locale: sessionLocale("en") })),
      "GET /api/panel/i18n/en": () => servedCatalog("en"),
    });
    open("/invite#old-token");
    await screen.findByLabelText(/^New password(?! again)/);
    setPassword("Save password and sign in");
    followLink("/invite#new-token");
    expect(screen.getByLabelText(/^New password(?! again)/)).toHaveValue("");
    await old.release(refused());
    expect(screen.queryByRole("alert")).toBeNull();
    setPassword("Save password and sign in");
    await waitFor(() => expect(getUser()?.username).toBe("ann"));
    const bodies = api.fetchMock.mock.calls.filter(([u]) => String(u).endsWith("/accept")).map(([, i]) => JSON.parse(String(i?.body)).token);
    expect(bodies).toEqual(["old-token", "new-token"]);
  });

  it("/invite: a late success for the old link adopts no session and does not navigate", async () => {
    const old = late();
    const api = stubRoutes({
      ...BOOT(false),
      "POST /api/invitations/accept": () => old.answer(),
      "GET /api/panel/i18n/en": () => servedCatalog("en"),
    });
    open("/invite#old-token");
    await screen.findByLabelText(/^New password(?! again)/);
    setPassword("Save password and sign in");
    followLink("/invite#new-token");
    await old.release(new Response(JSON.stringify(sessionBody({ ui_locale: null, locale: sessionLocale("en") })), { status: 200 }));
    expect(getUser()).toBeNull();
    expect(api.paths()).not.toContain("GET /api/panel/i18n/en");
    expect(window.location.pathname).toBe("/invite");
    expect(screen.getByRole("button", { name: "Save password and sign in" })).toBeInTheDocument();
  });

  /** The bootstrap (the public texts) answers late: the form is not on the page yet. */
  const slowBoot = () => {
    let release: () => void = () => {};
    const pending = new Promise<unknown>((resolve) => { release = () => resolve(servedBootstrap("en", true)); });
    return { answer: () => pending, release: () => act(async () => { release(); }) };
  };

  it("/reset: a link opened while the texts load is taken at once and its token is the one sent", async () => {
    const boot = slowBoot();
    const api = stubRoutes({ "GET /api/panel/bootstrap": () => boot.answer(), "POST /api/password-reset/confirm": () => ({}) });
    open("/reset#old-token");
    await waitFor(() => expect(document.querySelector("main[aria-busy]")).not.toBeNull());
    followLink("/reset#new-token");
    expect(window.location.hash).toBe("");
    await boot.release();
    await screen.findByLabelText(/^New password(?! again)/);
    expect(window.location.hash).toBe("");
    setPassword("Save password");
    await screen.findByText("Password changed");
    const call = api.fetchMock.mock.calls.find(([u]) => String(u).endsWith("/confirm"))!;
    expect(JSON.parse(String(call[1]?.body)).token).toBe("new-token");
  });

  it("/invite: a link opened while the texts load is taken at once and its token is the one sent", async () => {
    const boot = slowBoot();
    const api = stubRoutes({
      "GET /api/panel/bootstrap": () => boot.answer(),
      "POST /api/invitations/accept": () => sessionBody({ ui_locale: null, locale: sessionLocale("en") }),
      "GET /api/panel/i18n/en": () => servedCatalog("en"),
    });
    open("/invite#old-token");
    await waitFor(() => expect(document.querySelector("main[aria-busy]")).not.toBeNull());
    followLink("/invite#new-token");
    expect(window.location.hash).toBe("");
    await boot.release();
    await screen.findByLabelText(/^New password(?! again)/);
    setPassword("Save password and sign in");
    await waitFor(() => expect(getUser()?.username).toBe("ann"));
    const call = api.fetchMock.mock.calls.find(([u]) => String(u).endsWith("/accept"))!;
    expect(JSON.parse(String(call[1]?.body)).token).toBe("new-token");
  });

  it("an empty fragment changes nothing", async () => {
    stubRoutes({ ...BOOT(false) });
    open("/reset#old-token");
    await screen.findByRole("button", { name: "Save password" });
    followLink("/reset");
    expect(screen.getByRole("button", { name: "Save password" })).toBeInTheDocument();
  });
});

describe("/invite", () => {
  const accept = () => stubRoutes({
    ...BOOT(false),
    "POST /api/invitations/accept": () => sessionBody({ ui_locale: null, locale: sessionLocale("en") }),
    "GET /api/session": () => sessionBody({ ui_locale: null, locale: sessionLocale("en") }),
    "GET /api/panel/i18n/en": () => servedCatalog("en"),
  });

  it("clears the fragment on load, then signs the user in and lands on the home page", async () => {
    const api = accept();
    const router = open("/invite#invite-token");
    expect(window.location.hash).toBe("");
    fireEvent.change(await screen.findByLabelText(/^New password(?! again)/), { target: { value: "a-long-password-1" } });
    type(/^New password again/, "a-long-password-1");
    fireEvent.click(screen.getByRole("button", { name: "Save password and sign in" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/"));
    expect(getUser()?.username).toBe("ann");
    const call = api.fetchMock.mock.calls.find(([u]) => String(u).endsWith("/api/invitations/accept"))!;
    expect(String(call[0])).not.toContain("invite-token");
    expect(JSON.parse(String(call[1]?.body))).toEqual({ token: "invite-token", password: "a-long-password-1" });
  });

  it("with no token it shows 'not valid' and the way back, and no form", async () => {
    accept();
    open("/invite");
    expect(await screen.findByRole("alert")).toHaveTextContent("This link is not valid");
    expect(screen.getByRole("link", { name: "Back to sign in" })).toHaveAttribute("href", "/login");
    expect(screen.queryByLabelText(/^New password/)).toBeNull();
  });

  it("a refused token turns the form into 'not valid'", async () => {
    stubRoutes({ ...BOOT(false), "POST /api/invitations/accept": refusal(400, { error: "x", code: "TOKEN_INVALID" }) });
    open("/invite#old");
    fireEvent.change(await screen.findByLabelText(/^New password(?! again)/), { target: { value: "a-long-password-1" } });
    type(/^New password again/, "a-long-password-1");
    fireEvent.click(screen.getByRole("button", { name: "Save password and sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This link is not valid");
    expect(getUser()).toBeNull();
  });

  it("a weak password keeps the form and clears the fields", async () => {
    stubRoutes({ ...BOOT(false), "POST /api/invitations/accept": refusal(400, { error: "x", code: "PASSWORD_INVALID", params: { min: 12, max: 1024 } }) });
    open("/invite#t");
    fireEvent.change(await screen.findByLabelText(/^New password(?! again)/), { target: { value: "short" } });
    type(/^New password again/, "short");
    fireEvent.click(screen.getByRole("button", { name: "Save password and sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The password must have 12 to 1,024 characters.");
    await waitFor(() => expect(screen.getByLabelText(/^New password again/)).toHaveValue(""));
  });
});
