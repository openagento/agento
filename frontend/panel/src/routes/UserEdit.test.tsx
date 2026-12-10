import { fireEvent, screen, waitFor } from "@testing-library/react";
import { onlineManager } from "@tanstack/react-query";
import { Link, Route, Routes } from "react-router";
import { afterEach, describe, expect, it } from "vitest";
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
