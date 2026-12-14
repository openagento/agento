import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { Route, Routes } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Users } from "./Users";
import { ALL_LEAVES, renderAt, renderInLocale, sessionLocale, stubApi, teardown } from "./admin/testing";

afterEach(() => { teardown(); vi.useRealTimers(); });

const ROLES = [
  { code: "admin", label: "Administrator", builtin: true, users: 1, scopes: 0 },
  { code: "user", label: "User", builtin: true, users: 0, scopes: 2 },
  { code: "ops", label: "Ops", builtin: false, users: 3, scopes: 1 },
];
const person = (id: number, username: string, extra: object = {}) =>
  ({ id, username, role: "user", is_active: true, invite_status: "none", can_reset: true, ...extra });
// Session user "ann" has id 1 (see `sessionBody`).
const USERS = [
  person(1, "ann@example.com", { role: "admin" }),
  person(2, "bob@example.com"),
  person(3, "cy@example.com", { invite_status: "open", is_active: true }),
  person(4, "di@example.com", { invite_status: "expired" }),
  person(5, "ed@example.com", { is_active: false }),
  person(6, "legacy"),
];
const base = { "/api/admin/roles": ROLES, "/api/admin/users": USERS };
const ROUTES = <Routes><Route path="/users" element={<Users />} /></Routes>;
const show = () => renderAt("/users", ROUTES);
const rowOf = (name: string) => screen.getByText(name).closest("tr") as HTMLElement;
const refused = (status: number, code: string) => () => new Response(JSON.stringify({ error: "server words", code }), { status });

describe("Users: status and row actions", () => {
  it("the signed-in user cannot deactivate themselves, and the row says why", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    const own = within(rowOf("ann@example.com")).getByRole("button", { name: "Deactivate" });
    expect(own).toBeDisabled();
    expect(own).toHaveAccessibleDescription("You cannot deactivate yourself.");
    expect(within(rowOf("bob@example.com")).getByRole("button", { name: "Deactivate" })).toBeEnabled();
  });

  it("names each state from invite_status and is_active", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    expect(within(rowOf("bob@example.com")).getByText("Active")).toBeInTheDocument();
    expect(within(rowOf("cy@example.com")).getByText("Invited")).toBeInTheDocument();
    expect(within(rowOf("di@example.com")).getByText("Invite expired")).toBeInTheDocument();
    expect(within(rowOf("ed@example.com")).getByText("Inactive")).toBeInTheDocument();
  });

  it("gives each row only the actions that fit it, each with a title", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    const names = (name: string) => within(rowOf(name)).getAllByRole("button").map((b) => b.getAttribute("aria-label")).filter(Boolean);
    expect(names("bob@example.com")).toEqual(expect.arrayContaining(["Send a password reset link", "Deactivate"]));
    expect(names("bob@example.com")).not.toContain("Send the invitation again");
    expect(names("cy@example.com")).toEqual(expect.arrayContaining(["Send the invitation again", "Revoke the invitation"]));
    expect(names("cy@example.com")).not.toContain("Send a password reset link");
    // No e-mail-shaped name: the reset stays in its slot, disabled, and says why and what to do.
    const legacy = within(rowOf("legacy")).getByRole("button", { name: "Send a password reset link" });
    expect(legacy).toBeDisabled();
    expect(legacy).toHaveAccessibleDescription(/Edit the user/);
  });

  it("an admin edits another user from the name or the pencil, never their own row", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    expect(within(rowOf("bob@example.com")).getByRole("link", { name: "bob@example.com" })).toHaveAttribute("href", "/users/2");
    expect(within(rowOf("bob@example.com")).getByRole("button", { name: "Edit bob@example.com" })).toBeEnabled();
    expect(within(rowOf("ann@example.com")).queryByRole("link")).toBeNull();
    expect(within(rowOf("ann@example.com")).queryByRole("button", { name: /^Edit / })).toBeNull();
  });

  it("a session that is not an admin gets no edit link, even with the leaves", async () => {
    await stubApi(base, [...ALL_LEAVES]);
    show();
    await screen.findByText("bob@example.com");
    expect(screen.queryByRole("link", { name: "bob@example.com" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit bob@example.com" })).toBeNull();
    // With no Edit user page, the reason names the CLI.
    expect(within(rowOf("legacy")).getByRole("button", { name: "Send a password reset link" })).toHaveAccessibleDescription(/user:rename/);
  });

  it("disables resend and reset while the account is inactive", async () => {
    await stubApi({ ...base, "/api/admin/users": [person(7, "gil@example.com", { invite_status: "expired", is_active: false }), person(8, "hal@example.com", { is_active: false })] });
    show();
    await screen.findByText("gil@example.com");
    // Two separate states: the account is inactive, and its invitation has ended.
    expect(within(rowOf("gil@example.com")).getByText("Inactive")).toBeInTheDocument();
    expect(within(rowOf("gil@example.com")).getByText("Invite expired")).toBeInTheDocument();
    expect(within(rowOf("hal@example.com")).getByText("Inactive")).toBeInTheDocument();
    expect(within(rowOf("hal@example.com")).queryByText("Invite expired")).toBeNull();
    expect(within(rowOf("gil@example.com")).getByRole("button", { name: "Send the invitation again" })).toBeDisabled();
    expect(within(rowOf("gil@example.com")).getByRole("button", { name: "Revoke the invitation" })).toBeEnabled();
    expect(within(rowOf("hal@example.com")).getByRole("button", { name: "Send a password reset link" })).toBeDisabled();
  });

  it("resends an invitation and says so", async () => {
    const api = await stubApi({ ...base, "POST /api/admin/users/3/invite": person(3, "cy@example.com", { invite_status: "open" }) });
    show();
    await screen.findByText("cy@example.com");
    fireEvent.click(within(rowOf("cy@example.com")).getByRole("button", { name: "Send the invitation again" }));
    expect(await screen.findByText(/^Invitation sent again to cy@example.com\. If the mail does not arrive/)).toBeInTheDocument();
    expect(api.calls("POST", "/api/admin/users/3/invite")).toHaveLength(1);
  });

  it("sends a reset link and says so", async () => {
    const api = await stubApi({ ...base, "POST /api/admin/users/2/reset": {} });
    show();
    await screen.findByText("bob@example.com");
    fireEvent.click(within(rowOf("bob@example.com")).getByRole("button", { name: "Send a password reset link" }));
    expect(await screen.findByText("Password reset link sent to bob@example.com.")).toBeInTheDocument();
    expect(api.calls("POST", "/api/admin/users/2/reset")).toHaveLength(1);
  });

  it("revokes an invitation only after the user confirms, and refetches the list", async () => {
    const api = await stubApi({ ...base, "DELETE /api/admin/users/4": {} });
    show();
    await screen.findByText("di@example.com");
    fireEvent.click(within(rowOf("di@example.com")).getByRole("button", { name: "Revoke the invitation" }));
    const dialog = await screen.findByRole("dialog", { name: "Revoke this invitation?" });
    expect(api.calls("DELETE", "/api/admin/users/4")).toHaveLength(0);
    fireEvent.click(within(dialog).getByRole("button", { name: "Revoke the invitation" }));
    expect(await screen.findByText("Invitation for di@example.com revoked.")).toBeInTheDocument();
    await waitFor(() => expect(api.calls("GET", "/api/admin/users").length).toBeGreaterThan(1));
  });

  it.each([
    ["MAIL_NOT_CONFIGURED", "The server cannot send e-mail yet. Ask an administrator to set up e-mail."],
    ["MAIL_BUSY", "The server is busy with e-mail. Try again in a moment."],
    ["USER_INACTIVE", "This account is inactive. Activate it first."],
    ["NOT_INVITED", "This account was not made by an invitation."],
  ])("a refused action (%s) shows its own text, never the server's", async (code, text) => {
    await stubApi({ ...base, "POST /api/admin/users/3/invite": refused(409, code) });
    show();
    await screen.findByText("cy@example.com");
    fireEvent.click(within(rowOf("cy@example.com")).getByRole("button", { name: "Send the invitation again" }));
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.queryByText("server words")).toBeNull();
  });

  it("offers the reset link only for an account the server would reset (can_reset)", async () => {
    await stubApi({ ...base, "/api/admin/users": [person(2, "bob@example.com"), person(9, "old@example.com", { can_reset: false }), person(10, "nof@example.com", { can_reset: undefined })] });
    show();
    await screen.findByText("bob@example.com");
    const reset = (name: string) => within(rowOf(name)).getByRole("button", { name: "Send a password reset link" });
    expect(reset("bob@example.com")).toBeEnabled();
    expect(reset("old@example.com")).toBeDisabled();
    expect(reset("nof@example.com")).toBeDisabled();
  });

  it("revoke of an account that is still in use shows the code text", async () => {
    await stubApi({ ...base, "DELETE /api/admin/users/4": refused(409, "ACCOUNT_IN_USE") });
    show();
    await screen.findByText("di@example.com");
    fireEvent.click(within(rowOf("di@example.com")).getByRole("button", { name: "Revoke the invitation" }));
    const dialog = await screen.findByRole("dialog", { name: "Revoke this invitation?" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Revoke the invitation" }));
    expect(await screen.findByText("This account is used by other data, for example a schedule. Remove that first.")).toBeInTheDocument();
    expect(screen.queryByText("server words")).toBeNull();
  });

  it("reads the list again every 30 seconds, because an invitation ends outside this page", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const api = await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    const before = api.calls("GET", "/api/admin/users").length;
    await vi.advanceTimersByTimeAsync(30_000);
    await waitFor(() => expect(api.calls("GET", "/api/admin/users").length).toBeGreaterThan(before));
  });
});

describe("Users: a name that is not an e-mail address", () => {
  it("says the jobs of that person link only through a mapping, and only on that row", async () => {
    await stubApi(base);
    show();
    await screen.findByText("legacy");
    const hint = "Not an e-mail address: the jobs of this person link to this account only through a channel mapping.";
    expect(within(rowOf("legacy")).getByText(hint)).toBeInTheDocument();
    expect(screen.getAllByText(hint)).toHaveLength(1);
  });
});

describe("Users: invite", () => {
  const fill = (name: string) => {
    fireEvent.change(screen.getByRole("textbox", { name: /^E-mail address/ }), { target: { value: name } });
    fireEvent.click(screen.getByRole("button", { name: "Send invitation" }));
  };

  it("has no password field", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    expect(document.querySelector("input[type=password]")).toBeNull();
    expect(screen.queryByText("Add a user")).toBeNull();
  });

  it("invites with the role and the language of the e-mail, says so, and refetches", async () => {
    const api = await stubApi({ ...base, "POST /api/admin/users:invite": person(9, "new@example.com", { invite_status: "open" }) }, undefined,
      { ui_locale: null, locale: sessionLocale("en") });
    show();
    await screen.findByText("bob@example.com");
    fill(" New@Example.com ");
    expect(await screen.findByText(/^Invitation sent to new@example.com\. If the mail does not arrive, use "Send the invitation again" in the list\.$/)).toBeInTheDocument();
    expect(api.calls("POST", "/api/admin/users:invite").map((c) => c.body)).toEqual([{ username: "new@example.com", role: "user", locale: "en" }]);
    await waitFor(() => expect(api.calls("GET", "/api/admin/users").length).toBeGreaterThan(1));
    expect(screen.getByRole("textbox", { name: /^E-mail address/ })).toHaveValue("");
  });

  it.each([
    ["MAIL_NOT_CONFIGURED", 409, "The server cannot send e-mail yet. Ask an administrator to set up e-mail."],
    ["MAIL_BUSY", 503, "The server is busy with e-mail. Try again in a moment."],
    ["USERNAME_TAKEN", 409, "A user with this e-mail address already exists."],
    ["USERNAME_INVALID", 400, "Use one e-mail address, for example name@example.com."],
  ])("a refused invitation (%s) shows its own text", async (code, status, text) => {
    await stubApi({ ...base, "POST /api/admin/users:invite": refused(status, code) });
    show();
    await screen.findByText("bob@example.com");
    fill("x@example.com");
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
  });
});

describe("Users: set the role of many", () => {
  const pick = async (name: string) => {
    const box = await screen.findByRole("combobox", { name: "New role" });
    fireEvent.click(box);
    const list = document.getElementById(box.getAttribute("aria-controls")!)!;
    fireEvent.click(await within(list).findByRole("option", { name, hidden: true }));
  };

  it("shows no bar until a row is selected, and cannot select the signed-in user", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    expect(screen.queryByRole("button", { name: "Set role" })).toBeNull();
    expect(screen.getByRole("checkbox", { name: "Select ann@example.com" })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select bob@example.com" }));
    expect(screen.getByText("Selected: 1")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Set role" })).toBeDisabled();
  });

  it("sends the chosen ids and role, and shows a result for each id", async () => {
    const api = await stubApi({
      ...base,
      "POST /api/admin/users:set-role": { results: [
        { id: 2, status: "changed" },
        { id: 3, status: "skipped", code: "LAST_ADMIN" },
        { id: 6, status: "skipped", code: "USER_NOT_FOUND" },
      ] },
    });
    show();
    await screen.findByText("bob@example.com");
    for (const id of ["bob@example.com", "cy@example.com", "legacy"]) fireEvent.click(screen.getByRole("checkbox", { name: `Select ${id}` }));
    await pick("Ops");
    fireEvent.click(screen.getByRole("button", { name: "Set role" }));
    expect(await screen.findByText("bob@example.com: role changed.")).toBeInTheDocument();
    expect(screen.getByText("cy@example.com: skipped. The system must keep one active administrator who has a password.")).toBeInTheDocument();
    expect(screen.getByText("legacy: skipped. This user does not exist.")).toBeInTheDocument();
    expect(api.calls("POST", "/api/admin/users:set-role").map((c) => c.body)).toEqual([{ ids: [2, 3, 6], role: "ops" }]);
    // The result is brought into view and takes the focus, so a keyboard user and a screen reader find it.
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement).toContainElement(screen.getByText("bob@example.com: role changed."));
    // The selection is cleared, and the list is read again.
    expect(screen.queryByText(/^Selected:/)).toBeNull();
    await waitFor(() => expect(api.calls("GET", "/api/admin/users").length).toBeGreaterThan(1));
  });

  it("Select all picks every row but the signed-in user, and Clear selection drops them", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    fireEvent.click(screen.getByRole("button", { name: /^Select all \(\d+\)$/ }));
    expect(screen.getByText("Selected: 5")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
    expect(screen.queryByText(/^Selected:/)).toBeNull();
  });

  it("a refused request shows its text and keeps the selection", async () => {
    await stubApi({ ...base, "POST /api/admin/users:set-role": refused(403, "FORBIDDEN") });
    show();
    await screen.findByText("bob@example.com");
    fireEvent.click(screen.getByRole("checkbox", { name: "Select bob@example.com" }));
    await pick("Ops");
    fireEvent.click(screen.getByRole("button", { name: "Set role" }));
    expect(await screen.findByText("You do not have the right to do this.")).toBeInTheDocument();
    expect(screen.getByText("Selected: 1")).toBeInTheDocument();
  });
});

describe("Users: the 200-user cap of a set-role request", () => {
  // Session user "ann" has id 1. Ids 2..206 are 205 other users; every 7th is inactive.
  const MANY = [person(1, "ann@example.com", { role: "admin" }),
    ...Array.from({ length: 205 }, (_, i) => person(i + 2, `u${i + 2}@example.com`, { is_active: (i + 2) % 7 !== 0 }))];
  const boxes = () => screen.getAllByRole("checkbox") as HTMLInputElement[];

  it("Select all picks 200, never the signed-in user, inactive rows included, and says the limit is reached", async () => {
    await stubApi({ ...base, "/api/admin/users": MANY });
    show();
    await screen.findByText("u2@example.com");
    fireEvent.click(screen.getByRole("button", { name: /^Select all \(\d+\)$/ }));
    expect(screen.getByText("Selected: 200")).toBeInTheDocument();
    expect(screen.getByText("The limit is reached: at most 200 users at one time.")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Select ann@example.com" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select u7@example.com" })).toBeChecked(); // inactive
  }, 60_000);

  it("a checkbox cannot go past 200: the unselected ones turn disabled, and free again at 199", async () => {
    await stubApi({ ...base, "/api/admin/users": MANY });
    show();
    await screen.findByText("u2@example.com");
    expect(screen.queryByText(/limit is reached/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Select all \(\d+\)$/ })); // u2..u201
    const box = (id: number) => screen.getByRole("checkbox", { name: `Select u${id}@example.com` });
    expect(box(201)).toBeEnabled(); // a chosen one can always be cleared
    expect(box(202)).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "Select ann@example.com" })).toBeDisabled();
    expect(boxes().filter((b) => b.checked)).toHaveLength(200);
    fireEvent.click(box(201));
    expect(screen.getByText("Selected: 199")).toBeInTheDocument();
    expect(screen.queryByText(/limit is reached/)).toBeNull();
    expect(box(202)).toBeEnabled();
    fireEvent.click(box(202));
    expect(screen.getByText("Selected: 200")).toBeInTheDocument();
    expect(box(201)).toBeDisabled();
    expect(box(203)).toBeDisabled();
  }, 60_000);

  it("says the limit in Polish", async () => {
    await stubApi({ ...base, "/api/admin/users": MANY });
    renderInLocale("pl", "/users", ROUTES);
    await screen.findByText("u2@example.com");
    fireEvent.click(screen.getByRole("button", { name: /^Zaznacz wszystko \(\d+\)$/ }));
    expect(screen.getByText("Osiągnięto limit: najwyżej 200 użytkowników naraz.")).toBeInTheDocument();
  }, 60_000);
});

describe("Users in Polish", () => {
  it("shows the status, the actions and the invite form in Polish", async () => {
    await stubApi(base);
    renderInLocale("pl", "/users", ROUTES);
    await screen.findByText("bob@example.com");
    expect(within(rowOf("cy@example.com")).getByText("Zaproszony")).toBeInTheDocument();
    expect(within(rowOf("di@example.com")).getByText("Zaproszenie wygasło")).toBeInTheDocument();
    expect(within(rowOf("di@example.com")).getByRole("button", { name: "Cofnij zaproszenie" })).toBeInTheDocument();
    expect(within(rowOf("bob@example.com")).getByRole("button", { name: "Wyślij link do resetu hasła" })).toBeInTheDocument();
    expect(screen.getByText("Zaproś użytkownika")).toBeInTheDocument();
  });
});

describe("Users: the action leaves", () => {
  // The list needs admin.users. Invite, resend and revoke need admin.users.invite. Send reset,
  // set-role, role change and (de)activate need admin.users.edit.
  const combos: [string, string[], { invite: boolean; edit: boolean }][] = [
    ["view only", ["admin.users"], { invite: false, edit: false }],
    ["view and invite", ["admin.users", "admin.users.invite"], { invite: true, edit: false }],
    ["view and edit", ["admin.users", "admin.users.edit"], { invite: false, edit: true }],
    ["view, invite and edit", ["admin.users", "admin.users.invite", "admin.users.edit"], { invite: true, edit: true }],
  ];
  it.each(combos)("%s", async (_name, acl, can) => {
    await stubApi(base, acl);
    show();
    await screen.findByText("bob@example.com");
    const names = (name: string) => within(rowOf(name)).queryAllByRole("button").map((b) => b.getAttribute("aria-label")).filter(Boolean);
    expect(screen.queryByRole("button", { name: "Send invitation" }) !== null).toBe(can.invite);
    expect(names("cy@example.com").includes("Send the invitation again")).toBe(can.invite);
    expect(names("cy@example.com").includes("Revoke the invitation")).toBe(can.invite);
    expect(names("bob@example.com").includes("Send a password reset link")).toBe(can.edit);
    expect(names("bob@example.com").includes("Deactivate")).toBe(can.edit);
    expect(screen.queryByRole("button", { name: /^Select all \(\d+\)$/ }) !== null).toBe(can.edit);
    expect(screen.queryByLabelText("Select bob@example.com") !== null).toBe(can.edit);
    const role = within(rowOf("bob@example.com")).getAllByLabelText("Role of bob@example.com").find((e) => (e as HTMLInputElement).type !== "hidden")!;
    if (can.edit) expect(role).toBeEnabled(); else expect(role).toBeDisabled();
  });
});

describe("Users: the page for each of the leaves admin.users and admin.users.invite", () => {
  const combos: [string, string[], { list: boolean; form: boolean }][] = [
    ["neither", [], { list: false, form: false }],
    ["view only", ["admin.users"], { list: true, form: false }],
    ["invite only", ["admin.users.invite"], { list: false, form: true }],
    ["view and invite", ["admin.users", "admin.users.invite"], { list: true, form: true }],
  ];
  it.each(combos)("%s", async (_name, acl, can) => {
    const api = await stubApi(base, acl);
    show();
    if (can.list) await screen.findByText("bob@example.com");
    else if (can.form) await screen.findByRole("button", { name: "Send invitation" });
    else await screen.findByText("You do not have the right to do this.");
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByText("bob@example.com") !== null).toBe(can.list);
    expect(screen.queryByRole("button", { name: "Send invitation" }) !== null).toBe(can.form);
    expect(api.calls("GET", "/api/admin/users")).toHaveLength(can.list ? 1 : 0);
  });
});

describe("Users: layout and wording", () => {
  const slots = (name: string) => rowOf(name).querySelectorAll("[data-slot]").length;

  it("every row has the same four action slots, so icons do not move", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    expect(["bob@example.com", "cy@example.com", "ed@example.com", "legacy", "ann@example.com"].map(slots)).toEqual([4, 4, 4, 4, 4]);
  });

  it("the role of an invited row shows and does not change; the select column has no header text", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    // An invited row shows its role as text; a normal row has the select.
    expect(within(rowOf("cy@example.com")).queryByRole("combobox")).toBeNull();
    expect(within(rowOf("cy@example.com")).getByText("User")).toBeInTheDocument();
    expect(within(rowOf("bob@example.com")).getByRole("combobox")).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "Select" })).toBeNull();
  });

  it("the invite form comes before the list, in a card of limited width", async () => {
    await stubApi(base);
    show();
    await screen.findByText("bob@example.com");
    const form = screen.getByRole("button", { name: "Send invitation" }).closest("form")!;
    expect(form.compareDocumentPosition(rowOf("bob@example.com")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect((form.closest("[style*='max-width']") as HTMLElement).style.maxWidth).toBe("480px");
  });

  it("a new submit clears the old success toast", async () => {
    await stubApi({ ...base, "POST /api/admin/users:invite": (() => { let n = 0; return () => (++n === 1 ? person(20, "new@example.com") : refused(409, "USERNAME_TAKEN")()); })() });
    show();
    await screen.findByText("bob@example.com");
    const send = (mail: string) => {
      fireEvent.change(screen.getByRole("textbox", { name: /^E-mail address/ }), { target: { value: mail } });
      fireEvent.click(screen.getByRole("button", { name: "Send invitation" }));
    };
    send("new@example.com");
    await screen.findByText(/^Invitation sent to new@example.com\./);
    send("bob@example.com");
    await screen.findByText("A user with this e-mail address already exists.");
    await waitFor(() => expect(screen.queryByText(/^Invitation sent to new@example.com\./)).toBeNull());
  });

  describe("under 640px", () => {
    it("shows each user as a card with the name, role, status and actions", async () => {
      vi.stubGlobal("matchMedia", (query: string) => ({
        matches: query.includes("max-width: 640px"), media: query, onchange: null,
        addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false,
      }));
      await stubApi(base);
      show();
      const list = await screen.findByRole("list", { name: "Users" });
      expect(screen.queryByRole("table")).toBeNull();
      const card = within(list).getByText("cy@example.com").closest("li")!;
      expect(within(card).getByText("Invited")).toBeInTheDocument();
      expect(within(card).getByRole("button", { name: "Revoke the invitation" })).toBeInTheDocument();
      expect(within(card).getByRole("checkbox", { name: "Select cy@example.com" })).toBeInTheDocument();
      expect(within(list).getAllByText("bob@example.com")).toHaveLength(1);
      vi.unstubAllGlobals();
    });
  });
});
