// The connectors API contract (mcp_gateway/src/routes.py). A header value never comes back: the API
// sends the NAMES of the secret headers only. A date is UTC (`Z`): show it with `Timestamp`.
import { apiFetch, useQuery } from "@agento/api";
import { useLookup } from "@agento/ui";

export interface Connector {
  id: number; identifier: string; name: string; url: string; host: string | null;
  auth_type: "none" | "bearer" | "headers"; status: string; last_error: string | null;
  last_connected_at: string | null; last_synced_at: string | null; synced: boolean;
  public_headers: Record<string, string>; secret_header_names: string[]; has_secret: boolean;
  tool_count: number; review_count: number; enabled: boolean;
}
export interface Impact { tool_count: number; agent_views: number }
export interface ActionResult { ok: boolean; code: string | null; [key: string]: unknown }

export const BASE = "/api/mcp_gateway/connectors";
/** The list is read again every minute: the hourly sync and other users change it (UI-8). */
export const CONNECTORS_REFETCH_MS = 60_000;
/** The hourly sync is late when the last good one is older than this. */
export const SYNC_MISSED_MS = 2 * 60 * 60 * 1000;

export const useConnectors = () => useQuery({
  queryKey: ["mcp_gateway", "list"], refetchInterval: CONNECTORS_REFETCH_MS,
  queryFn: ({ signal }) => apiFetch<{ connectors: Connector[] }>(BASE, { signal }),
});

export const useConnector = (id: number | null) => useQuery({
  queryKey: ["mcp_gateway", "one", id], enabled: id !== null, refetchInterval: CONNECTORS_REFETCH_MS,
  queryFn: ({ signal }) => apiFetch<Connector & { impact: Impact }>(`${BASE}/${id}`, { signal }),
});

/** The Tools screen filtered to one connector: the one place that builds this link. */
export const toolsPath = (c: Pick<Connector, "identifier">) => `/admin/tools?q=${encodeURIComponent(c.identifier)}`;

export const syncMissed = (c: Connector, now = Date.now()): boolean =>
  c.enabled && !!c.last_synced_at && now - Date.parse(c.last_synced_at) > SYNC_MISSED_MS;

/** A sync or refusal code as a sentence. A code with no text shows as it is. */
export function useExplain(): (code: string) => string {
  const lookup = useLookup();
  return (code) => lookup("mcp_gateway", `error.${code}`) ?? code;
}

export function useStatusText(): (status: string) => string {
  const lookup = useLookup();
  return (status) => lookup("mcp_gateway", `status.${status}`) ?? status;
}
