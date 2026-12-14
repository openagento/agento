import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Route, Routes } from "react-router";
import { afterEach, describe, expect, it } from "vitest";
import { onlineManager } from "@tanstack/react-query";
import { getLocale, getUser, queryClient } from "@agento/api";
import { SessionI18n } from "../I18n";
import { mutationCacheText, Providers, renderInLocale, servedCatalog, sessionLocale, stubApi, teardown, CATALOG_VERSION, type SessionExtras } from "./admin/testing";
import { Profile } from "./Profile";

afterEach(teardown);

const english: SessionExtras = { ui_locale: null, locale: sessionLocale("en") };
const refusal = (status: number, body: unknown) => () => new Response(JSON.stringify(body), { status });
const savedAs = (tag: string) => () => ({ ui_locale: tag, locale: sessionLocale(tag) });
const PAGE = <Routes><Route path="/profile" element={<Profile />} /><Route path="/other" element={<p>other page</p>} /></Routes>;
const show = (path = "/profile") => render(<SessionI18n><Providers path={path}>{PAGE}</Providers></SessionI18n>);

const pickPolishAndSave = async () => {
  const card = screen.getByRole("group", { name: "Panel language" });
  fireEvent.click(within(card).getByRole("combobox", { name: "Language" }));
  fireEvent.click(await screen.findByRole("option", { name: "Polski", hidden: true }));
  fireEvent.click(within(card).getByRole("button", { name: "Save" }));
  return card;
};

describe("the profile page: language", () => {
  it.each([
    ["en", "Profile", "Panel language", "Language", "English", "Save", "Password"],
    ["pl", "Profil", "Język panelu", "Język", "Polski", "Zapisz", "Hasło"],
  ])("shows two cards in %s: language and password", async (tag, title, section, label, own, save, password) => {
    await stubApi({}, [], { ui_locale: tag, locale: sessionLocale(tag) });
    renderInLocale(tag, "/profile", PAGE);
    expect(screen.getByRole("heading", { name: title })).toBeInTheDocument();
    expect(document.title).toBe(`${title} · Agento`);
    const card = screen.getByRole("group", { name: section });
    expect(within(card).getByRole("combobox", { name: label })).toHaveValue(own);
    expect(within(card).getByRole("button", { name: save })).toBeDisabled();
    expect(screen.getByRole("group", { name: password })).toBeInTheDocument();
  });

  it("with no stored language and nothing changed there is nothing to save", async () => {
    await stubApi({}, [], english);
    show();
    expect(await screen.findByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("a language change shows the new language at once, stays on the page, and saves with the catalog version", async () => {
    const api = await stubApi({ "/api/panel/i18n/pl": servedCatalog("pl"), "PATCH /api/profile/locale": savedAs("pl") }, [], english);
    show();
    await pickPolishAndSave();
    expect(await screen.findByRole("heading", { name: "Profil" })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Język" })).toHaveValue("Polski");
    expect(screen.getByRole("button", { name: "Zapisz" })).toBeDisabled();
    expect(document.documentElement.lang).toBe("pl");
    expect(await screen.findByText("Język panelu to teraz Polski.")).toBeInTheDocument();
    expect(api.calls("PATCH", "/api/profile/locale").map((c) => [c.body, c.headers["If-Match"]]))
      .toEqual([[{ ui_locale: "pl" }, `"${CATALOG_VERSION}"`]]);
    expect(getUser()?.ui_locale).toBe("pl");
  });

  it("a refused save keeps the language and says so with the text of its code, never the server's", async () => {
    await stubApi({
      "/api/panel/i18n/pl": servedCatalog("pl"),
      "PATCH /api/profile/locale": refusal(400, { error: "server words", code: "LOCALE_UNSUPPORTED" }),
    }, [], english);
    show();
    const card = await pickPolishAndSave();
    expect(await within(card.closest("form")!).findByRole("alert")).toHaveTextContent("This language is not available.");
    expect(screen.queryByText(/server words/)).toBeNull();
    expect(document.documentElement.lang).toBe("en");
    expect(getLocale()?.effective).toBe("en");
  });

  it("a catalog that cannot be read sends no save", async () => {
    const api = await stubApi({ "PATCH /api/profile/locale": savedAs("pl") }, [], english);
    show();
    const card = await pickPolishAndSave();
    expect(await within(card.closest("form")!).findByRole("alert")).toBeInTheDocument();
    expect(api.calls("PATCH", "/api/profile/locale")).toHaveLength(0);
  });

  it("a save that fails while the user is on another page says so on return, and the next leave forgets it", async () => {
    let answer: (refused: Response) => void = () => undefined;
    const api = await stubApi({
      "/api/panel/i18n/pl": servedCatalog("pl"),
      "PATCH /api/profile/locale": () => new Promise<Response>((resolve) => { answer = resolve; }),
    }, [], english);
    const { unmount } = show();
    await pickPolishAndSave();
    await waitFor(() => expect(api.calls("PATCH", "/api/profile/locale")).toHaveLength(1));
    unmount();
    answer(refusal(400, { error: "server words", code: "LOCALE_UNSUPPORTED" })());
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent("This language is not available.");
    expect(screen.getByRole("combobox", { name: "Language" })).toHaveValue("Polski");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("says when the stored language is not installed, and which one the panel uses", async () => {
    await stubApi({}, [], { ui_locale: "fr", locale: sessionLocale("en") });
    renderInLocale("en", "/profile", PAGE);
    expect(screen.getByRole("alert")).toHaveTextContent("Your saved language (fr) is not installed here. The panel uses English.");
  });
});

describe("the profile page: password", () => {
  const fill = (current: string, next: string, again: string) => {
    fireEvent.change(screen.getByLabelText(/^Current password/), { target: { value: current } });
    fireEvent.change(screen.getByLabelText(/^New password(?! again)/), { target: { value: next } });
    fireEvent.change(screen.getByLabelText(/^New password again/), { target: { value: again } });
    fireEvent.click(screen.getByRole("button", { name: "Change password" }));
  };

  it("changes the password, says so, and clears every field", async () => {
    const api = await stubApi({ "POST /api/profile/password": {} }, [], english);
    show();
    fill("old-password-1", "new-password-12", "new-password-12");
    expect(await screen.findByText("Your password is changed.")).toBeInTheDocument();
    expect(api.calls("POST", "/api/profile/password").map((c) => c.body))
      .toEqual([{ current_password: "old-password-1", new_password: "new-password-12" }]);
    await waitFor(() => expect(screen.getByLabelText(/^Current password/)).toHaveValue(""));
    expect(screen.getByLabelText(/^New password again/)).toHaveValue("");
    expect(mutationCacheText()).not.toMatch(/old-password-1|new-password-12/);
  });

  it("a change paused offline and then left is never sent", async () => {
    const api = await stubApi({ "POST /api/profile/password": {} }, [], english);
    const { unmount } = show();
    onlineManager.setOnline(false);
    try {
      fill("old-password-1", "new-password-12", "new-password-12");
      await waitFor(() => expect(queryClient.getMutationCache().getAll().some((m) => m.state.isPaused)).toBe(true));
      unmount();
    } finally {
      onlineManager.setOnline(true);
    }
    // The test's provider left with the page; the app's provider stays and resumes on reconnect.
    void queryClient.resumePausedMutations();
    await waitFor(() => expect(queryClient.getMutationCache().getAll().every((m) => m.state.status === "error")).toBe(true));
    expect(api.calls("POST", "/api/profile/password")).toEqual([]);
  });

  it("two new passwords that differ send nothing and say so", async () => {
    const api = await stubApi({ "POST /api/profile/password": {} }, [], english);
    show();
    fill("old-password-1", "new-password-12", "new-password-13");
    const again = await screen.findByLabelText(/^New password again/);
    await waitFor(() => expect(again).toHaveAttribute("aria-invalid", "true"));
    expect(screen.getByText("The two new passwords are not the same.")).toBeInTheDocument();
    expect(api.calls("POST", "/api/profile/password")).toHaveLength(0);
  });

  it.each([
    ["PASSWORD_WRONG", { error: "server words", code: "PASSWORD_WRONG" }, "The current password is wrong."],
    ["PASSWORD_INVALID", { error: "server words", code: "PASSWORD_INVALID", params: { min: 12, max: 1024 } }, "The password must have 12 to 1,024 characters."],
    ["a code the panel does not know", { error: "server words", code: "BRAND_NEW" }, "The password could not be changed."],
  ])("%s shows its own text, never the server's", async (_name, body, text) => {
    await stubApi({ "POST /api/profile/password": refusal(400, body) }, [], english);
    show();
    fill("old-password-1", "new-password-12", "new-password-12");
    // A wrong current password sits at its field; the other refusals sit under the form.
    if (_name === "PASSWORD_WRONG") expect(await screen.findByText(text)).toBeInTheDocument();
    else expect(await screen.findByRole("alert")).toHaveTextContent(text);
    expect(screen.queryByText(/server words/)).toBeNull();
  });

  it("a wrong current password keeps the new password, so the user fixes one field", async () => {
    await stubApi({ "POST /api/profile/password": refusal(400, { error: "x", code: "PASSWORD_WRONG" }) }, [], english);
    show();
    fill("old-password-1", "new-password-12", "new-password-12");
    await screen.findByText("The current password is wrong.");
    await waitFor(() => expect(screen.getByLabelText(/^Current password/)).toHaveValue(""));
    // The error is at the field, and the field has focus.
    expect(screen.getByLabelText(/^Current password/)).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByLabelText(/^Current password/)).toHaveFocus();
    expect(screen.getByLabelText(/^New password again/)).toHaveValue("new-password-12");
    expect(mutationCacheText()).not.toMatch(/old-password-1|new-password-12/);
  });

  it("reads in Polish", async () => {
    await stubApi({ "POST /api/profile/password": refusal(400, { error: "x", code: "PASSWORD_WRONG" }) }, [], { ui_locale: "pl", locale: sessionLocale("pl") });
    renderInLocale("pl", "/profile", PAGE);
    fireEvent.change(screen.getByLabelText(/^Obecne hasło/), { target: { value: "x" } });
    fireEvent.change(screen.getByLabelText(/^Nowe hasło(?! jeszcze)/), { target: { value: "y" } });
    fireEvent.change(screen.getByLabelText(/^Nowe hasło jeszcze raz/), { target: { value: "y" } });
    fireEvent.click(screen.getByRole("button", { name: "Zmień hasło" }));
    expect(await screen.findByText("Obecne hasło jest nieprawidłowe.")).toBeInTheDocument();
  });
});

describe("the profile page: channel accounts", () => {
  it("lists the caller's mapped accounts, read only", async () => {
    await stubApi({ "/api/profile/identities": [{ id: 9, requester_key: "jira:acc-1", source: "jira" }] }, [], english);
    show();
    const card = await screen.findByRole("group", { name: "Channel accounts" });
    expect(within(card).getByText("jira:acc-1")).toBeInTheDocument();
    expect(within(card).queryByRole("button")).toBeNull();
  });

  it("shows no card when nothing is mapped", async () => {
    await stubApi({ "/api/profile/identities": [] }, [], english);
    show();
    await screen.findByRole("group", { name: "Password" });
    expect(screen.queryByRole("group", { name: "Channel accounts" })).toBeNull();
  });
});
