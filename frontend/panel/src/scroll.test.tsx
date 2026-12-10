import { act, render, screen } from "@testing-library/react";
import { createMemoryRouter, RouterProvider, type RouteObject } from "react-router";
import { afterAll, afterEach, describe, expect, it, vi } from "vitest";
import { PanelModulesProvider, QueryClientProvider, queryClient } from "@agento/api";
import { AgentoUiProvider } from "@agento/ui";
import { MODULES } from "./generated/registry";
import { ALL_LEAVES, sessionBody, sessionLocale, stubRoutes, teardown } from "./routes/admin/testing";

const probes = Object.fromEntries(MODULES.map((m) => [`GET ${m.availability.probe}`, () => []]));

async function panelAt(path: string) {
  stubRoutes({ "GET /api/session": () => sessionBody({ ui_locale: "en", locale: sessionLocale("en") }, ALL_LEAVES, "admin"),
    "GET /api/admin/users": () => [], "GET /api/admin/roles": () => [], ...probes });
  const routes: RouteObject[] = (await import("./router")).routes;
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  render(
    <AgentoUiProvider env="test">
      <QueryClientProvider client={queryClient}>
        <PanelModulesProvider modules={MODULES}><RouterProvider router={router} /></PanelModulesProvider>
      </QueryClientProvider>
    </AgentoUiProvider>,
  );
  await screen.findByRole("navigation", {}, { timeout: 5000 }).catch(() => undefined);
  return router;
}

afterEach(() => vi.restoreAllMocks());
afterAll(teardown);

describe("the window scroll on a page change", () => {
  it("a new page starts at the top, a change of the query keeps the place", async () => {
    const router = await panelAt("/users/7");
    const scrollTo = vi.spyOn(window, "scrollTo").mockImplementation(() => undefined);
    Object.defineProperty(window, "scrollY", { configurable: true, value: 71 });

    await act(() => router.navigate("/users"));
    expect(scrollTo).toHaveBeenLastCalledWith(0, 0);

    scrollTo.mockClear();
    await act(() => router.navigate("/users?page=2"));
    expect(scrollTo).not.toHaveBeenCalledWith(0, 0);
  });
});
