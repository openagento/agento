import { lazy } from "react";
import { createBrowserRouter, redirect, ScrollRestoration, type Location, type RouteObject } from "react-router";
import { boot, getLocale, getUser, onExpired, type PanelModule } from "@agento/api";
import { ensureCatalog } from "./catalogStore";
import { MODULES } from "./generated/registry";
import { Shell } from "./Shell";
import { ModuleRoute } from "./ModuleRoute";
import { takeFragmentToken } from "./fragmentToken";
import { safeNext } from "./safeNext";

let booted: Promise<unknown> | null = null;

/** Every page but /login, /reset and /invite needs a session; the first visit asks `GET /api/session`, then loads the
 *  catalog of the session's language, so the first screen is not shown in English first. */
async function requireSession({ request }: { request: Request }) {
  booted ??= boot().then(() => ensureCatalog(getLocale())).catch(() => null);
  await booted;
  if (getUser()) return null;
  const url = new URL(request.url);
  throw redirect(`/login?next=${encodeURIComponent(url.pathname + url.search)}`);
}

export function moduleRoutes(modules: PanelModule[]): RouteObject[] {
  return modules.flatMap((m) => m.routes.map((r) => ({
    path: r.path.replace(/^\//, ""),
    element: <ModuleRoute module={m} Screen={lazy(r.load)} />,
  })));
}

const byPath = (location: Location) => location.pathname;

export const routes: RouteObject[] = [
  { path: "/login", lazy: async () => ({ Component: (await import("./routes/Login")).Login }) },
  // Public, outside `requireSession`: the mailed links. The loader moves the token out of the address.
  { path: "/reset", loader: takeFragmentToken, lazy: async () => ({ Component: (await import("./routes/Reset")).Reset }) },
  { path: "/invite", loader: takeFragmentToken, lazy: async () => ({ Component: (await import("./routes/Invite")).Invite }) },
  {
    path: "/",
    loader: requireSession,
    // A new page starts at the top; a query change (grid filters, pages) keeps its place.
    element: <><ScrollRestoration getKey={byPath} /><Shell modules={MODULES} /></>,
    children: [
      { index: true, lazy: async () => ({ Component: (await import("./routes/Home")).Home }) },
      { path: "profile", lazy: async () => ({ Component: (await import("./routes/Profile")).Profile }) },
      { path: "users", lazy: async () => ({ Component: (await import("./routes/Users")).Users }) },
      { path: "users/roles", lazy: async () => ({ Component: (await import("./routes/Users")).Users }) },
      { path: "users/roles/:code", lazy: async () => ({ Component: (await import("./routes/RoleEdit")).RoleEdit }) },
      { path: "users/:id", lazy: async () => ({ Component: (await import("./routes/UserEdit")).UserEdit }) },
      { path: "admin/jobs", lazy: async () => ({ Component: (await import("./routes/admin/Jobs")).Jobs }) },
      { path: "admin/agents", lazy: async () => ({ Component: (await import("./routes/admin/Agents")).Agents }) },
      { path: "admin/credentials", lazy: async () => ({ Component: (await import("./routes/admin/Credentials")).Credentials }) },
      { path: "admin/tools", lazy: async () => ({ Component: (await import("./routes/admin/Tools")).Tools }) },
      { path: "admin/skills", lazy: async () => ({ Component: (await import("./routes/admin/Skills")).Skills }) },
      { path: "admin/config", lazy: async () => ({ Component: (await import("./routes/admin/Config")).Config }) },
      ...moduleRoutes(MODULES),
      { path: "*", lazy: async () => ({ Component: (await import("./routes/NotFound")).NotFound }) },
    ],
  },
];

export const router = createBrowserRouter(routes);

// The first 401 ends the session (endSession) and lands here; `next` is a path only.
onExpired(() => {
  booted = Promise.resolve();
  const here = window.location.pathname + window.location.search;
  void router.navigate(`/login?next=${encodeURIComponent(safeNext(here))}`);
});
