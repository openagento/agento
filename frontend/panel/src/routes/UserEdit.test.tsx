import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { onlineManager } from "@tanstack/react-query";
import { Link, Route, Routes } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { queryClient } from "@agento/api";
import { UserEdit } from "./UserEdit";
import { ALL_LEAVES, mutationCacheText, renderAt, stubApi, teardown } from "./admin/testing";

afterEach(teardown);

const ROLES = [
  { code: "admin", label: "Administrator", builtin: true, users: 1, scopes: 0 },
  { code: "user", label: "User", builtin: true, users: 1, scopes: 0 },
];
const person = (id: number, username: string, extra: object = {}) =>
  ({ id, username, role: "user", is_active: true, invite_status: "none", can_reset: true, ...extra });
// Session user "ann" has id 1 (see `sessionBody`).
const USERS = [person(1, "ann@example.com", { role: "admin" }), person(2, "bob@example.com"),
  person(3, "cy@example.com", { invite_status: "open" }), person(4, "legacy")];
const base = { "/api/admin/roles": ROLES, "/api/admin/users": USERS };
const ROUTES = (
  <Routes>
    <Route path="/users/:id" element={<UserEdit />} />
    <Route path="/users" element={<p>users list</p>} />
    <Route path="/profile" element={<p>profile page</p>} />
  </Routes>
);
const show = (id = 2) => renderAt(`/users/${id}`, ROUTES);
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const save = () => fireEvent.click(screen.getByRole("button", { name: "Save" }));
const refused = (status: number, code: string) => () => new Response(JSON.stringify({ error: "server words", code }), { status });

describe("Edit user", () => {
  it("sends only the changed fields with the admin's password, then goes back to the list", async () => {
    // Like the server: the answer is the user row, never the request.
    const api = await stubApi({ ...base, "PATCH /api/admin/users/2": () => ({ ...USERS[1], username: "robert@example.com", signed_out: true }) });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();  // nothing changed yet
    type("Login name", "  Robert@Example.com ");
    type("New password", "a-new-password");
    type("New password again", "a-new-password");
    type("Your password", "mine");
    save();
    await screen.findByText("users list");
    expect(api.calls("PATCH", "/api/admin/users/2").map((c) => c.body)).toEqual([
      { username: "robert@example.com", password: "a-new-password", current_password: "mine" },
    ]);
    expect(await screen.findByText(/robert@example.com is signed out on every device/)).toBeInTheDocument();
    expect(mutationCacheText()).not.toMatch(/a-new-password|"mine"/);
  });

  it("a wrong own password shows under Your password, empties it and keeps the other fields", async () => {
    await stubApi({ ...base, "PATCH /api/admin/users/2": refused(400, "PASSWORD_WRONG") });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("New password", "a-new-password");
    type("New password again", "a-new-password");
    type("Your password", "wrong");
    save();
    expect(await screen.findByText("The current password is wrong.")).toBeInTheDocument();
    expect(screen.getByLabelText("Your password")).toHaveValue("");
    expect(screen.getByLabelText("New password")).toHaveValue("a-new-password");
    await waitFor(() => expect(screen.getByLabelText("Your password")).toHaveFocus());
    expect(mutationCacheText()).not.toMatch(/a-new-password|"wrong"/);
  });

  it("a taken login name shows under Login name", async () => {
    await stubApi({ ...base, "PATCH /api/admin/users/2": refused(400, "USERNAME_TAKEN") });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("Login name", "ann@example.com");
    type("Your password", "mine");
    save();
    expect(await screen.findByText("A user with this username already exists.")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText("Login name")).toHaveFocus());
  });

  it("an unknown role shows under Role and reads the roles again", async () => {
    const api = await stubApi({ ...base, "PATCH /api/admin/users/2": refused(400, "ROLE_UNKNOWN") });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    fireEvent.click(screen.getByRole("combobox", { name: "Role" }));
    fireEvent.click(await screen.findByRole("option", { name: "Administrator" }));
    type("Your password", "mine");
    save();
    expect(await screen.findByText("This role does not exist.")).toBeInTheDocument();
    await waitFor(() => expect(api.calls("GET", "/api/admin/roles").length).toBeGreaterThan(1));
  });

  it("a role changed elsewhere during a password edit is not sent back", async () => {
    let role = "user";
    const api = await stubApi({
      ...base, "/api/admin/users": () => [USERS[0], { ...USERS[1], role }],
      "PATCH /api/admin/users/2": (body: unknown) => ({ ...USERS[1], role, signed_out: true, ...(body as object) }),
    });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("New password", "a-new-password");
    type("New password again", "a-new-password");
    role = "admin";
    await queryClient.invalidateQueries({ queryKey: ["users"] });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Role" })).toHaveValue("Administrator"));
    type("Your password", "mine");
    save();
    await screen.findByText("users list");
    expect(api.calls("PATCH", "/api/admin/users/2").map((c) => c.body)).toEqual([
      { password: "a-new-password", current_password: "mine" },
    ]);
  });

  it("too many wrong passwords say to wait, at Your password", async () => {
    await stubApi({ ...base, "PATCH /api/admin/users/2": refused(429, "AUTH_THROTTLED") });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("Login name", "robert@example.com");
    type("Your password", "mine");
    save();
    expect(await screen.findByText(/Wait a few minutes/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText("Your password")).toHaveFocus());
  });

  it("says only Saved. when the server signed nobody out", async () => {
    await stubApi({ ...base, "PATCH /api/admin/users/2": { ...USERS[1], signed_out: false } });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("Login name", "bob2@example.com");
    type("Your password", "mine");
    save();
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
  });

  it("a failed refresh keeps the form and what was typed", async () => {
    let fail = false;
    await stubApi({ ...base, "/api/admin/users": () => (fail ? refused(500, "INTERNAL")() : USERS) });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("Login name", "robert@example.com");
    fail = true;
    await queryClient.refetchQueries({ queryKey: ["users"] });
    expect(await screen.findByText(/Your changes are kept/)).toBeInTheDocument();
    expect(screen.getByLabelText("Login name")).toHaveValue("robert@example.com");
  });

  it("a refusal opens a closed section and focuses its field", async () => {
    await stubApi({ ...base, "PATCH /api/admin/users/2": refused(400, "USERNAME_TAKEN") });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("Login name", "ann@example.com");
    type("Your password", "mine");
    const account = screen.getByRole("button", { name: /^Account/ });
    fireEvent.click(account);
    await waitFor(() => expect(account).toHaveAttribute("aria-expanded", "false"));
    save();
    await waitFor(() => expect(account).toHaveAttribute("aria-expanded", "true"));
    await waitFor(() => expect(screen.getByLabelText("Login name")).toHaveFocus());
  });

    it("a slow save does not take the admin away from the next user they opened", async () => {
    let answer: (v: unknown) => void = () => undefined;
    const api = await stubApi({ ...base, "PATCH /api/admin/users/2": () => new Promise((resolve) => { answer = resolve; }) });
    renderAt("/users/2", <><Link to="/users/4">open legacy</Link>{ROUTES}</>);
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("Login name", "robert@example.com");
    type("Your password", "mine");
    save();
    await waitFor(() => expect(api.calls("PATCH", "/api/admin/users/2")).toHaveLength(1));  // sent, answer pending
    fireEvent.click(screen.getByText("open legacy"));
    await screen.findByRole("heading", { name: "legacy" });
    type("Login name", "legacy@example.com");
    answer({ ...USERS[1], username: "robert@example.com", signed_out: true });
    expect(await screen.findByText(/robert@example.com is signed out/)).toBeInTheDocument();
    expect(screen.queryByText("users list")).toBeNull();
    expect(screen.getByLabelText("Login name")).toHaveValue("legacy@example.com");
  });

  it("a save paused offline sends the passwords that were checked, not a later edit", async () => {
    const api = await stubApi({ ...base, "PATCH /api/admin/users/2": () => ({ ...USERS[1], signed_out: true }) });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("New password", "a long new password");
    type("New password again", "a long new password");
    type("Your password", "mine");
    onlineManager.setOnline(false);
    try {
      save();
      await waitFor(() => expect(queryClient.getMutationCache().getAll().some((m) => m.state.isPaused)).toBe(true));
      type("New password", "something else");
    } finally {
      onlineManager.setOnline(true);
    }
    await waitFor(() => expect(api.calls("PATCH", "/api/admin/users/2").map((c) => c.body)).toEqual([
      { password: "a long new password", current_password: "mine" },
    ]));
  });

    it("a save paused offline and then cancelled is never sent", async () => {
    const api = await stubApi({ ...base, "PATCH /api/admin/users/2": () => ({ ...USERS[1], signed_out: true }) });
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("New password", "a long new password");
    type("New password again", "a long new password");
    type("Your password", "mine");
    onlineManager.setOnline(false);
    try {
      save();
      await waitFor(() => expect(queryClient.getMutationCache().getAll().some((m) => m.state.isPaused)).toBe(true));
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      await screen.findByText("users list");
    } finally {
      onlineManager.setOnline(true);
    }
    await waitFor(() => expect(queryClient.getMutationCache().getAll().every((m) => m.state.status === "error")).toBe(true));
    expect(api.calls("PATCH", "/api/admin/users/2")).toEqual([]);
  });

  it("two different new passwords are refused before any request", async () => {
    const api = await stubApi(base);
    show();
    await screen.findByRole("heading", { name: "bob@example.com" });
    type("New password", "a-new-password");
    type("New password again", "another-one");
    save();
    expect(await screen.findByText("The two new passwords are not the same.")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText("New password")).toHaveFocus());
    expect(api.calls("PATCH", "/api/admin/users/2")).toEqual([]);
  });

  it("a pending invitation has no role field; a legacy name says to give an e-mail address", async () => {
    await stubApi(base);
    const { unmount } = show(3);
    await screen.findByRole("heading", { name: "cy@example.com" });
    expect(screen.queryByRole("combobox", { name: "Role" })).toBeNull();
    unmount();
    show(4);
    await screen.findByRole("heading", { name: "legacy" });
    expect(screen.getByText(/Give an e-mail address/)).toBeInTheDocument();
  });

  it("the own account goes to the Profile page; an unknown id says so", async () => {
    await stubApi(base);
    const { unmount } = show(1);
    expect(await screen.findByText("profile page")).toBeInTheDocument();
    unmount();
    show(99);
    expect(await screen.findByText("This user does not exist anymore.")).toBeInTheDocument();
  });

  it("a session that is not an admin gets no form, even with the leaves", async () => {
    const api = await stubApi(base, [...ALL_LEAVES]);  // a copy: the stub signs in as role "user"
    show();
    expect(await screen.findByText("You do not have the right to do this.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Your password")).toBeNull();
    expect(api.calls("GET", "/api/admin/users")).toEqual([]);
  });
});

describe("Edit user: channels", () => {
  const MAPPED = [{ id: 9, requester_key: "jira:acc-1", label: "Bob B", source: "jira", created_at: "2026-12-13T10:00:00Z" }];
  const OPTIONS = [{ requester_key: "github:bobby", label: "bobby", source: "github" }, { requester_key: "jira:acc-7", label: null, source: "jira" }];
  const channels = () => screen.getByRole("list", { name: "Channels" });
  const pick = async (name: string) => {
    fireEvent.click(await screen.findByRole("combobox", { name: "Add a channel account" }));
    fireEvent.click(await screen.findByRole("option", { name, hidden: true }));
  };

  it("puts Add level with the input: the label above and the hint below the row", async () => {
    await stubApi({ ...base, "/api/admin/users/2/identities": () => MAPPED, "/api/admin/requesters": () => OPTIONS });
    show();
    const row = (await screen.findByRole("button", { name: "Add" })).parentElement!;
    expect(row).toContainElement(screen.getByRole("combobox", { name: "Add a channel account" }));
    expect(row).not.toHaveTextContent("Add a channel account");
    expect(row).not.toHaveTextContent("The list shows the accounts");
  });

  it("lists the mapped accounts and adds one at once, with the count of linked jobs", async () => {
    let mapped = MAPPED;
    const api = await stubApi({
      ...base, "/api/admin/users/2/identities": () => mapped, "/api/admin/requesters": () => OPTIONS,
      "POST /api/admin/users/2/identities": () => {
        mapped = [...MAPPED, { id: 10, requester_key: "github:bobby", label: "bobby", source: "github", created_at: "x" }];
        return { identity: mapped[1], linked: 3 };
      },
    });
    show();
    expect(await within(await screen.findByRole("list", { name: "Channels" })).findByText(/Bob B · jira:acc-1/)).toBeInTheDocument();
    await pick("bobby · github:bobby");
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(await screen.findByText("Added. 3 jobs are now linked to this user.")).toBeInTheDocument();
    expect(api.calls("POST", "/api/admin/users/2/identities").map((c) => c.body)).toEqual([{ requester_key: "github:bobby" }]);
    expect(await within(channels()).findByText(/bobby · github:bobby/)).toBeInTheDocument();
    // Saved at once: the form's Save is still off.
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("an account another user has shows the refusal at the field", async () => {
    await stubApi({ ...base, "/api/admin/users/2/identities": () => [], "/api/admin/requesters": () => OPTIONS,
      "POST /api/admin/users/2/identities": refused(409, "IDENTITY_TAKEN") });
    show();
    expect(await screen.findByText("No channel account is mapped. Jobs link by the e-mail address only.")).toBeInTheDocument();
    await pick("jira:acc-7");
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(await screen.findByText("This channel account is already mapped to another user.")).toBeInTheDocument();
    expect(screen.queryByText("server words")).toBeNull();
  });

  it("removes a mapping and says how many jobs moved", async () => {
    let mapped = MAPPED;
    const api = await stubApi({ ...base, "/api/admin/users/2/identities": () => mapped,
      "DELETE /api/admin/users/2/identities/9": () => { mapped = []; return { moved: 2 }; } });
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Remove jira:acc-1" }));
    expect(await screen.findByText("Removed. 2 jobs are no longer linked to this user.")).toBeInTheDocument();
    expect(api.calls("DELETE", "/api/admin/users/2/identities/9")).toHaveLength(1);
    expect(await screen.findByText("No channel account is mapped. Jobs link by the e-mail address only.")).toBeInTheDocument();
  });

  it("after an add the options are read again, so the mapped account leaves the list", async () => {
    let options = OPTIONS;
    const api = await stubApi({ ...base, "/api/admin/users/2/identities": () => [], "/api/admin/requesters": () => options,
      "POST /api/admin/users/2/identities": () => { options = OPTIONS.slice(1); return { identity: MAPPED[0], linked: 0 }; } });
    show();
    await pick("bobby · github:bobby");
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    await screen.findByText("Added. 0 jobs are now linked to this user.");
    const before = api.calls("GET", "/api/admin/requesters").length;
    fireEvent.click(screen.getByRole("combobox", { name: "Add a channel account" }));
    await waitFor(() => expect(api.calls("GET", "/api/admin/requesters").length).toBeGreaterThan(before));
    expect(await screen.findByRole("option", { name: "jira:acc-7", hidden: true })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "bobby · github:bobby", hidden: true })).toBeNull();
  });

  it("reads the options again every 30 s while the list is open, and not when closed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const api = await stubApi({ ...base, "/api/admin/users/2/identities": () => [], "/api/admin/requesters": () => OPTIONS });
      show();
      await screen.findByText("No channel account is mapped. Jobs link by the e-mail address only.");
      await vi.advanceTimersByTimeAsync(31_000);
      expect(api.calls("GET", "/api/admin/requesters")).toHaveLength(0);
      fireEvent.click(screen.getByRole("combobox", { name: "Add a channel account" }));
      await waitFor(() => expect(api.calls("GET", "/api/admin/requesters")).toHaveLength(1));
      await vi.advanceTimersByTimeAsync(31_000);
      await waitFor(() => expect(api.calls("GET", "/api/admin/requesters")).toHaveLength(2));
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows every option the server found, even when its label lacks the search", async () => {
    const api = await stubApi({ ...base, "/api/admin/users/2/identities": () => [], "/api/admin/requesters": () => OPTIONS });
    show();
    await screen.findByText("No channel account is mapped. Jobs link by the e-mail address only.");
    const box = screen.getByRole("combobox", { name: "Add a channel account" });
    fireEvent.click(box);
    box.focus();  // Mantine takes a change on an unfocused input for autofill
    fireEvent.change(box, { target: { value: "bob@example.com" } });
    await waitFor(() => expect(api.calls("GET", "/api/admin/requesters").some((c) => c.url.searchParams.get("q") === "bob@example.com")).toBe(true));
    expect(await screen.findByRole("option", { name: "bobby · github:bobby", hidden: true })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "jira:acc-7", hidden: true })).toBeInTheDocument();
  });

  it("opening another user starts the channels section afresh", async () => {
    await stubApi({ ...base, "/api/admin/users/2/identities": () => [], "/api/admin/users/4/identities": () => [],
      "/api/admin/requesters": () => OPTIONS });
    renderAt("/users/2", <><Link to="/users/4">open legacy</Link>{ROUTES}</>);
    await pick("bobby · github:bobby");
    expect(screen.getByRole("combobox", { name: "Add a channel account" })).toHaveValue("bobby · github:bobby");
    fireEvent.click(screen.getByText("open legacy"));
    await screen.findByRole("heading", { name: "legacy" });
    expect(await screen.findByRole("combobox", { name: "Add a channel account" })).toHaveValue("");
    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
  });

  it("a pending invitation has no channels section", async () => {
    await stubApi(base);
    show(3);
    await screen.findByRole("heading", { name: "cy@example.com" });
    expect(screen.queryByText("Channels")).toBeNull();
  });
});
