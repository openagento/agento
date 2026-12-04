// The Tools and Skills bodies: one checkbox tree per scope, edited as a draft and saved with one
// batch of `PUT /api/admin/config` (the Roles ACL pattern). Drafts are held PER SCOPE, because the
// scope lives in the URL and this component stays mounted across a change of it: an unbound draft
// would be written to whatever scope is on screen when Save is pressed (useConfigWrite resolves the
// scope at render). A draft is hidden while another scope is on screen and comes back when you
// return; it dies with the page, like any other unsaved form.
import { useCallback, useMemo, useRef, useState, type ReactNode } from "react";
import { Badge, Group, Tooltip } from "@mantine/core";
import { useSearchParams } from "react-router";
import { apiFetch, LIVE_REFETCH_MS, useErrorText, useMutation, useQuery, useQueryClient, useSession, useToolsetActions, type ToolsetActionTarget } from "@agento/api";
import { EmptyState, ErrorState, IconAction, LabelBadge, LoadingState, notify, useT, type Translate } from "@agento/ui";
import { Loader } from "@mantine/core";
import { RefreshCw } from "lucide-react";
import type { TreeNodeData } from "@mantine/core";
import { ResourceTree, UnsavedBar } from "../ResourceTree";
import { changeCount } from "../roleTree";
import { initialChecked, lockedLeaves, toTreeData, toWrites, type EnablementInfo, type Groups } from "../enablementTree";
import { trifecta } from "../trifecta";
import { useConfigWrite, useScope } from "./shared";
import { TIGHT } from "../layout";
import { useToolLabels } from "./ToolLabels";
import { TrifectaAlert } from "./TrifectaAlert";

/** The refresh icon of a group row (`PanelModule.toolsetAction`): one POST, then the list is read again. */
function RefreshToolset({ action, name, listKey }: { action: ToolsetActionTarget; name: string; listKey: string }) {
  const t = useT("panel");
  const qc = useQueryClient();
  const refresh = useMutation({
    mutationFn: () => apiFetch<{ result?: { ok?: unknown } | null }>(action.api.replace("{key}", name.slice(action.prefix.length)), { method: "POST" }),
    onSuccess: (answer) => {
      notify(answer.result?.ok === true ? t("enablement.refresh_done") : t("enablement.refresh_failed"), answer.result?.ok === true ? "info" : "error");
      void qc.invalidateQueries({ queryKey: [listKey] });
    },
    onError: () => notify(t("enablement.refresh_failed"), "error"),
  });
  return (
    <IconAction label={action.label} size="sm" disabled={refresh.isPending} aria-busy={refresh.isPending}
      icon={refresh.isPending ? <Loader size={14} /> : <RefreshCw size={14} />}
      onClick={(e) => { e.stopPropagation(); refresh.mutate(); }} />
  );
}

/** `names`: label key → name, for the admin role only; without it no label shows. */
function info(t: Translate, node: TreeNodeData, names: Map<string, string> | null, refresh: (group: string) => ReactNode): ReactNode {
  if (typeof node.value === "string" && node.value.startsWith("grp:")) return refresh(node.value.slice(4));
  const { blockedBy, review, inherited, labels } = (node.nodeProps ?? {}) as EnablementInfo;
  // A tool that blocks itself waits for review: its contract changed since an admin last approved it.
  const state = review
    ? <Tooltip label={t("enablement.review_hint")} withArrow><Badge variant="light" color="yellow" size="sm" tt="none">{t("enablement.review")}</Badge></Tooltip>
    : blockedBy
    ? <Tooltip label={t("enablement.blocked_by", { name: blockedBy })} withArrow><Badge variant="light" color="gray" size="sm" tt="none">{t("enablement.blocked")}</Badge></Tooltip>
    : inherited ? <Badge variant="light" color="gray" size="sm" tt="none">{t("enablement.inherited")}</Badge> : null;
  if (!names || !labels?.length) return state;
  // One wrapping group: when it does not fit beside the name, the tree row puts it on its own line.
  return (
    <Group gap={TIGHT} style={{ rowGap: "var(--mantine-spacing-xs)" }} wrap="wrap" flex="1 1 auto">
      {state}
      {labels.map((k) => <LabelBadge key={k} labelKey={k} name={names.get(k) ?? k} />)}
    </Group>
  );
}

/** The longest search the URL carries: a longer `?q=` is cut, as in the grids. */
const MAX_SEARCH = 100;

/** `listKey` is this screen's own query key: Tools and Skills invalidate different lists.
 *  `toolRisk`: the items are tools, so an admin sees their labels and the lethal-trifecta warning. */
export function EnablementTree<T>({ listKey, url, groupsOf, emptyTitle, emptyText, toolRisk = false, poll = false }: {
  listKey: string; url: string; groupsOf: (data: T) => Groups; emptyTitle: string; emptyText: ReactNode; toolRisk?: boolean;
  /** Read the list again every `LIVE_REFETCH_MS` (Tools: a sync or another admin changes the states). */
  poll?: boolean;
}) {
  const admin = useSession()?.role === "admin";
  const risk = toolRisk && admin;
  const labels = useToolLabels({ enabled: risk });
  const names = useMemo(() => (risk ? new Map((labels.data ?? []).map((l) => [l.key, l.name])) : null), [risk, labels.data]);
  const { ready, query } = useScope();
  // The search is `?q=`, so a link (a connector's View tools) opens the tree already filtered, and a refresh keeps it.
  const [params, setParams] = useSearchParams();
  const search = (params.get("q") ?? "").slice(0, MAX_SEARCH);
  const onSearch = (value: string) => setParams((p) => {
    const next = new URLSearchParams(p);
    if (value) next.set("q", value); else next.delete("q");
    return next;
  }, { replace: true }); // replace: a keystroke is not a history entry
  const qc = useQueryClient();
  const t = useT("panel");
  const errorText = useErrorText("panel");
  const actions = useToolsetActions();
  const refresh = useCallback((group: string) => {
    const action = actions.find((a) => group.startsWith(a.prefix));
    return action ? <RefreshToolset action={action} name={group} listKey={listKey} /> : null;
  }, [actions, listKey]);
  const renderInfo = useCallback((node: TreeNodeData) => info(t, node, names, refresh), [t, names, refresh]);
  const list = useQuery({
    queryKey: [listKey, query], enabled: ready, refetchInterval: poll ? LIVE_REFETCH_MS : false,
    queryFn: ({ signal }) => apiFetch<T>(`${url}?${query}`, { signal }),
  });
  const write = useConfigWrite(listKey);
  const [edits, setEdits] = useState<Record<string, Draft>>({});  // per scope: path -> the user's own value and its revision
  const revision = useRef(0);  // counts the user's edits, and survives a prune: a save clears only what it sent and nothing newer

  const groups = useMemo(() => (list.data ? groupsOf(list.data) : []), [list.data, groupsOf]);
  const toData = useCallback((search: string) => toTreeData(groups, search), [groups]);
  const server = useMemo(() => initialChecked(groups), [groups]);
  const locked = useMemo(() => lockedLeaves(groups), [groups]);
  // Only paths that are still on screen and editable count: a poll can remove a tool or block it.
  const editable = useMemo(() => new Set(groups.flatMap((g) => g.items.map((i) => i.path)).filter((p) => !locked.has(p))), [groups, locked]);
  // The stored draft drops such a path at once, so a later poll that brings the path back cannot revive the old edit.
  const [seen, setSeen] = useState(editable);
  if (seen !== editable) {  // adjusted while rendering, the React way to derive state from a changed value
    setSeen(editable);
    const draft = edits[query];
    if (list.data && draft && !Object.keys(draft).every((p) => editable.has(p))) {
      setEdits({ ...edits, [query]: Object.fromEntries(Object.entries(draft).filter(([p]) => editable.has(p))) });  // revisions stay
    }
  }
  // The draft is a DELTA over the latest server state: a poll moves every untouched tool and never makes one a change.
  const checked = useMemo(() => {
    const next = new Set(server);
    for (const [path, on] of Object.entries(edits[query] ?? {})) {
      if (!editable.has(path)) continue;
      if (on.on) next.add(path); else next.delete(path);
    }
    return next;
  }, [server, edits, query, editable]);
  const changes = changeCount(checked, server);
  const items = useMemo(() => groups.flatMap((g) => g.items), [groups]);
  const warning = useMemo(() => (risk ? trifecta(items, checked) : null), [risk, items, checked]);

  const save = () => {
    const at = query;
    const sent = edits[at];
    if (!sent) return;
    const batch = toWrites(checked, server);
    const revs = new Map(Object.entries(sent).map(([p, v]) => [p, v.rev]));  // the whole draft at Save: sent, or already equal to the server
    write.mutate(batch, {
      // onSuccess, never onSettled: a failed batch rejects, and the draft is the only retry path.
      // refetchType "all": the saved scope may no longer be on screen, and the default ("active")
      // would resolve without fetching it, so the draft would clear over a stale cache entry.
      // throwOnError: invalidateQueries swallows a failed refetch, which would clear the draft over
      // the same stale entry — the draft is what the user still has, so it outlives any doubt.
      onSuccess: async () => {
        try {
          await qc.invalidateQueries({ queryKey: [listKey, at], refetchType: "all" }, { throwOnError: true });
        } catch {
          return;
        }
        // Clear by revision: every entry untouched since Save (sent, or already matching the server) goes; a newer edit stays.
        setEdits((e) => {
          const rest = Object.fromEntries(Object.entries(e[at] ?? {}).filter(([p, v]) => revs.get(p) !== v.rev));
          return Object.keys(rest).length ? { ...e, [at]: rest } : omit(e, at);
        });
      },
    });
  };

  if (!ready) return <EmptyState title={t("enablement.choose_scope")} />;
  if (list.isPending) return <LoadingState />;
  if (list.error) return <ErrorState message={errorText(list.error, "enablement.load_failed")} onRetry={() => void list.refetch()} />;
  if (!groups.length) return <EmptyState title={emptyTitle}>{emptyText}</EmptyState>;
  return (
    <>
      {warning?.complete && <TrifectaAlert categories={warning.categories} />}
      <ResourceTree key={query} search={search} onSearch={onSearch} toData={toData} checked={checked} locked={locked} busy={write.isPending}
        onChange={(set) => {
          const stamp = ++revision.current;
          setEdits((e) => ({ ...e, [query]: Object.fromEntries(toWrites(set, server).map((w) => {
            const on = w.value === "1";
            const old = e[query]?.[w.path];
            return [w.path, old?.on === on ? old : { on, rev: stamp }];
          })) }));
        }} renderInfo={renderInfo}
        emptyTitle={emptyTitle} emptyText={emptyText} />
      {changes > 0 && (
        <UnsavedBar changes={changes} busy={write.isPending} onSave={save}
          onReset={() => setEdits((e) => omit(e, query))} />
      )}
    </>
  );
}

type Draft = Record<string, { on: boolean; rev: number }>;

const omit = <V,>(map: Record<string, V>, key: string) => {
  const next = { ...map };
  delete next[key];
  return next;
};
