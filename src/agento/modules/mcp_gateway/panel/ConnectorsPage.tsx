// The connectors list (AG-10). The API scopes what a user may do; the actions run in the toolbox and
// the page asks the list again after each one. The delete dialog shows what a delete removes.
import { useState } from "react";
import { useNavigate } from "react-router";
import { apiFetch, useErrorText, useMutation, useQueryClient } from "@agento/api";
import {
  AppLink, Button, ConfirmDialog, DataTable, EmptyState, notify, PageHeader, RowMenu, StatusBadge, SwitchField, Timestamp, useT,
  type BadgeTone, type Column,
} from "@agento/ui";
import { BASE, syncMissed, toolsPath, useConnectors, useExplain, useStatusText, type ActionResult, type Connector, type Impact } from "./api";

const TONE: Record<string, BadgeTone> = { connected: "succeeded", degraded: "blocked", error: "failed", connecting: "running" };
const tone = (status: string): BadgeTone => TONE[status] ?? "pending";

export default function ConnectorsPage() {
  const list = useConnectors();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const t = useT("mcp_gateway");
  const errorText = useErrorText("mcp_gateway");
  const explain = useExplain();
  const statusText = useStatusText();
  const [failure, setFailure] = useState<unknown>(null);
  const [doomed, setDoomed] = useState<{ connector: Connector; impact: Impact } | null>(null);
  const refresh = () => qc.invalidateQueries({ queryKey: ["mcp_gateway"] });
  // Only the row of the running action shows it: a switch of another row stays as it is.
  const doing = (c: Connector) => (act.isPending && act.variables?.c.id === c.id ? act.variables.action : null);

  const act = useMutation({
    mutationFn: async ({ c, action }: { c: Connector; action: "test" | "sync" | "enable" | "disable" }) => {
      const out = await apiFetch<{ result: ActionResult | null }>(`${BASE}/${c.id}/${action}`, { method: "POST", json: {} });
      return { c, action, result: out.result };
    },
    onSuccess: ({ c, action, result }) => {
      setFailure(null);
      if (result && !result.ok) notify(t("note.failed", { name: c.name, code: explain(result.code ?? "connector_unavailable") }), "error");
      else if (action === "test") notify(t("note.test_ok", { name: c.name }));
    },
    onError: setFailure,
    onSettled: refresh,
  });
  const remove = useMutation({
    mutationFn: (c: Connector) => apiFetch(`${BASE}/${c.id}`, { method: "DELETE" }),
    onSuccess: () => { setFailure(null); setDoomed(null); },
    onError: (e) => { setFailure(e); setDoomed(null); },
    onSettled: refresh,
  });
  const askDelete = async (connector: Connector) => {
    try {
      setDoomed({ connector, impact: (await apiFetch<{ impact: Impact }>(`${BASE}/${connector.id}`)).impact });
    } catch (e) { setFailure(e); }
  };

  const columns: Column<Connector>[] = [
    // Name, identifier, host and the last error share one cell, so Enabled and Actions stay on screen at 1100px.
    { id: "name", header: t("list.column.name"), sortValue: (c) => c.name, prose: true, cell: (c) => (
      <><AppLink to={`/connectors/${c.id}`}>{c.name}</AppLink>
        <div className="ag-muted"><code>{c.identifier}</code>{c.host ? ` · ${c.host}` : ""}</div>
        {c.last_error && (c.status === "error"
          ? <div className="ag-field__error">{explain(c.last_error)}</div>
          // A connected row's `last_error` is the sync's note on tools it skipped: not a failure, so not red.
          : <div className="ag-muted" title={c.last_error}>{t("list.skipped")}</div>)}</>
    ) },
    { id: "status", header: t("list.column.status"), nowrap: true, cell: (c) => {
      const job = doing(c);
      return job === "test" || job === "sync"
        ? <StatusBadge tone="running">{job === "test" ? t("list.busy.test") : t("list.busy.sync")}</StatusBadge>
        : <StatusBadge tone={tone(c.status)}>{statusText(c.status)}</StatusBadge>;
    } },
    { id: "tools", header: t("list.column.tools"), cell: (c) => c.tool_count },
    { id: "synced", header: t("list.column.synced"), cell: (c) => (c.last_synced_at ? <>
      <Timestamp value={c.last_synced_at} />{syncMissed(c) && <span className="ag-field__error"> {t("list.sync_missed")}</span>}</>
      : <span className="ag-muted">{t("list.never")}</span>) },
    { id: "enabled", header: t("list.column.enabled"), cell: (c) => (
      <SwitchField hideLabel label={t("list.enabled_of", { name: c.name })}
        checked={doing(c) === "enable" ? true : doing(c) === "disable" ? false : c.enabled} disabled={doing(c) !== null}
        onChange={() => act.mutate({ c, action: c.enabled ? "disable" : "enable" })} />
    ) },
    { id: "actions", header: t("list.column.actions"), cell: (c) => <RowMenu actions={[
      { id: "edit", label: t("list.action.edit"), icon: "rename", onClick: () => navigate(`/connectors/${c.id}`) },
      { id: "test", label: t("list.action.test"), onClick: () => act.mutate({ c, action: "test" }) },
      { id: "sync", label: t("list.action.sync"), icon: "reconnect", onClick: () => act.mutate({ c, action: "sync" }) },
      { id: "tools", label: t("list.action.tools"), onClick: () => navigate(toolsPath(c)) },
      { id: "delete", label: t("list.action.delete"), danger: true, icon: "archive", onClick: () => void askDelete(c) },
    ]} /> },
  ];

  const rows = list.data?.connectors;
  return (
    <div className="ag-stack">
      <PageHeader title={t("list.title")} description={t("list.description")}
        actions={<Button variant="primary" onClick={() => navigate("/connectors/new")}>{t("list.new")}</Button>} />
      {failure !== null && <p className="ag-field__error" role="alert">{errorText(failure, "error.generic")}</p>}
      {rows && rows.length === 0 ? <EmptyState title={t("list.empty.title")}>{t("list.empty.text")}</EmptyState> : (
        <DataTable caption={t("list.title")} columns={columns} rows={rows} rowKey={(c) => String(c.id)}
          loading={list.isPending} error={list.error ? errorText(list.error, "error.generic") : null} onRetry={() => void list.refetch()} />
      )}
      <ConfirmDialog opened={doomed !== null} danger busy={remove.isPending} title={t("delete.title", { name: doomed?.connector.name ?? "" })}
        confirmLabel={t("delete.confirm")} onCancel={() => setDoomed(null)} onConfirm={() => doomed && remove.mutate(doomed.connector)}>
        {doomed && t("delete.body", { tools: doomed.impact.tool_count, views: doomed.impact.agent_views })}
      </ConfirmDialog>
    </div>
  );
}
