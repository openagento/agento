// The refresh icon on a Tools group row (`PanelModule.toolsetAction`). A module gives the meaning; the Tools
// screen only knows a prefix and a path. The probe is the one the menu uses (same query key), so no extra request.
import { useContext } from "react";
import { useQueries } from "@tanstack/react-query";
import { useLookup } from "@agento/ui";
import { apiFetch } from "./apiFetch";
import { Modules } from "./jobLinks";

export interface ToolsetActionTarget { label: string; prefix: string; api: string }

export function useToolsetActions(): ToolsetActionTarget[] {
  const lookup = useLookup();
  const modules = useContext(Modules).filter((m) => m.toolsetAction);
  const probes = useQueries({
    queries: modules.map((m) => ({
      queryKey: ["availability", m.id], retry: false, staleTime: 60_000,
      queryFn: ({ signal }: { signal: AbortSignal }) => apiFetch(m.availability.probe, { signal }),
    })),
  });
  return modules.flatMap((m, i) => (probes[i]?.isSuccess
    ? [{ ...m.toolsetAction!, label: lookup(m.id, "toolsetaction") ?? m.toolsetAction!.label }] : []));
}
