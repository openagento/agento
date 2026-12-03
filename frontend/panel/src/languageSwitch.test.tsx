import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { hub } from "@agento/api";
import { servedCatalog, sessionBody, sessionLocale, stubRoutes, teardown } from "./routes/admin/testing";

afterEach(() => { teardown(); vi.restoreAllMocks(); window.history.pushState({}, "", "/"); });

const THREAD = {
  id: 5, agent_view_id: 1, title: null, status: "active", created_at: null, updated_at: null, channel: "panel",
  external_ref: null, last_activity_at: null, live: false, runs: [], jobs: [],
};

describe("a language change on the profile page, from a conversation", () => {
  it("shows the page in the new language at once, saves once, and the conversation is in that language when the user goes back", async () => {
    const api = stubRoutes({
      "GET /api/session": () => sessionBody({ ui_locale: null, locale: sessionLocale("en") }),
      "GET /api/conversation/threads": () => [{ ...THREAD, id: 6, title: "Yesterday's notes", last_activity_at: new Date().toISOString() }],
      "GET /api/agent-views": () => [],
      "GET /api/conversation/threads/5": () => THREAD,
      "GET /api/conversation/threads/5/timeline": () => ({ events: [], has_older: false, newest_id: null }),
      "GET /api/conversation/threads/5/messages": () => [],
      "GET /api/panel/i18n/pl": () => servedCatalog("pl"),
      "PATCH /api/profile/locale": () => ({ ui_locale: "pl", locale: sessionLocale("pl") }),
    });
    vi.spyOn(hub, "open").mockImplementation(() => undefined);
    window.history.pushState({}, "", "/conversations/5");
    const { App } = await import("./App");
    render(<App />);

    expect(await screen.findByPlaceholderText("Ask the agent…")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "ann: your profile" }));
    expect(await screen.findByRole("heading", { name: "Profile" })).toBeInTheDocument();
    expect(window.location.pathname).toBe("/profile");
    const card = screen.getByRole("group", { name: "Panel language" });
    fireEvent.click(within(card).getByRole("combobox", { name: "Language" }));
    fireEvent.click(await screen.findByRole("option", { name: "Polski", hidden: true }));
    fireEvent.click(within(card).getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("heading", { name: "Profil" })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Język" })).toHaveValue("Polski");
    expect(document.documentElement.lang).toBe("pl");
    expect(document.title).toBe("Profil · Agento");
    expect(await screen.findByText("Język panelu to teraz Polski.")).toBeInTheDocument();
    expect(api.paths().filter((p) => p === "PATCH /api/profile/locale")).toHaveLength(1);

    window.history.back();
    expect(await screen.findByPlaceholderText("Zapytaj agenta…")).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Rozmowa 5", hidden: true })).toBeInTheDocument();
    expect(screen.getByText("Dzisiaj")).toBeInTheDocument();
  });
});
