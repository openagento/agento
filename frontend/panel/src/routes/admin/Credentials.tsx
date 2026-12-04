import { useRef, useState, type ReactNode } from "react";
import { Ban, ChartColumn, Eraser, LogIn, Power } from "lucide-react";
import { Drawer, Group, Modal, Progress, Stack, Table, Text, Tooltip } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { apiFetch, useCan, useErrorText, useMutation, useQuery, useQueryClient } from "@agento/api";
import {
  Clip, Button, ConfirmDialog, DataTable, IconAction, numberFormat, PageHeader, StatusBadge, Timestamp, useFormat, useLocale, useLookup, useT, withElements,
  type Column, type Translate,
} from "@agento/ui";
import { AddCredentialModal, LoginSteps, PriorityCell, useLeaveLogin } from "./CredentialAdd";
import { whole } from "./shared";

interface LimitWindow { label: string; used_pct: number; resets_at: string | null }
interface Limits { windows: LimitWindow[]; balance_usd: number | null }

// An allow-list on the server: no token and no error_msg ever arrives here (SEC-6).
export interface Credential {
  id: number; scope: string; label: string; status: string; enabled: boolean; type: string;
  error_source: "auto" | "operator" | null; used_at: string | null; expires_at: string | null;
  token_limit: number; tokens_used: number; call_count: number; pct_free: number;
  limits: Limits | null; limits_at: string | null; priority: number;
}

/** The error state is `status`, as in the TUI; a stale message on an ok credential is not an error. */
export const inError = (c: Pick<Credential, "status">) => c.status === "error";
export const credentialBadge = (t: Translate, c: Pick<Credential, "status" | "enabled">) => !c.enabled
  ? <StatusBadge tone="neutral">{t("credentials.status.disabled")}</StatusBadge>
  : <StatusBadge tone={inError(c) ? "failed" : "succeeded"}>{inError(c) ? t("credentials.status.error") : t("credentials.status.ok")}</StatusBadge>;
export const freeColor = (pct: number) => (pct >= 50 ? "green" : pct >= 20 ? "yellow" : "red");
const when = (v: string | null) => (v ? <Timestamp value={v} /> : "—");
const withTime = (sentence: string, value: string) => withElements(sentence, { time: <Timestamp value={value} /> });
const usd = (locale: string, amount: number) => numberFormat(locale, { style: "currency", currency: "USD" }).format(amount);
const freeOf = (w: LimitWindow) => Math.round(100 - w.used_pct);
/** The smallest free share of the vendor windows; a credential with none sorts first. */
const minFree = (c: Credential) => {
  const w = c.limits?.windows ?? [];
  return w.length ? Math.min(...w.map(freeOf)) : -1;
};

const LIMITS_TICK_MS = 60_000;
/** Limits not read for 5 cron ticks: the cron could not renew or read this credential. */
export const isStale = (limitsAt: string | null, now = Date.now()) =>
  limitsAt !== null && now - Date.parse(limitsAt) > 5 * LIMITS_TICK_MS;

function FreeCell({ c }: { c: Credential }) {
  const t = useT("panel");
  const locale = useLocale();
  const { percent } = useFormat();
  const lookup = useLookup();
  const windows = (c.limits?.windows ?? []).map((w) => ({ ...w, id: w.label, name: lookup(c.scope, `limit.${w.label}`) ?? w.label }));
  const stale = c.limits != null && c.limits_at !== null && isStale(c.limits_at) && (
    <Tooltip label={withTime(t("credentials.stale_hint"), c.limits_at)}>
      <Text size="xs" c="dimmed">{t("credentials.stale")}</Text>
    </Tooltip>
  );
  if (windows.length) return (
    <Stack gap={2}>
      {stale}
      {windows.map((w) => (
        <Tooltip key={w.id} label={w.resets_at ? withTime(t("credentials.resets"), w.resets_at) : t("credentials.reset_unknown")}>
          <Group gap="xs" wrap="nowrap">
            <Text size="xs" w={40}>{w.name}</Text>
            <Progress value={freeOf(w)} color={freeColor(freeOf(w))} size="sm" w={80} aria-label={t("credentials.free_label", { credential: c.label, window: w.name })} />
            <Text size="xs">{percent(freeOf(w))}</Text>
          </Group>
        </Tooltip>
      ))}
    </Stack>
  );
  if (c.limits?.balance_usd != null) return (
    <Group gap="xs" wrap="nowrap"><Text size="sm">{usd(locale, c.limits.balance_usd)}</Text>{stale}</Group>
  );
  // `limits_at` with no limits: the check ran and failed (the cron log names the HTTP status).
  if (c.limits == null && c.limits_at) return (
    <Tooltip label={withTime(t("credentials.check_failed_hint"), c.limits_at)}>
      <Text size="xs" c="dimmed">{t("credentials.check_failed")}</Text>
    </Tooltip>
  );
  return "—";
}

function LoginModal({ c, loginId, startError, onRetry, onClose }: {
  c: Credential | null; loginId: number | null; startError: string | null; onRetry: () => void; onClose: () => void;
}) {
  const t = useT("panel");
  const leave = useLeaveLogin();
  const close = () => { leave(loginId); onClose(); };
  return (
    <Modal opened={c !== null} onClose={close} title={c ? t("credentials.login.title", { label: c.label }) : ""} centered
      closeButtonProps={{ "aria-label": t("action.close") }}>
      <LoginSteps loginId={loginId} startError={startError} onRetry={onRetry} />
    </Modal>
  );
}

type Action = { kind: "clear-error" | "disable" | "enable"; credential: Credential };

function UsageDrawer({ c, onClose }: { c: Credential | null; onClose: () => void }) {
  const t = useT("panel");
  const locale = useLocale();
  const { number, percent } = useFormat();
  const lookup = useLookup();
  const facts: { id: string; label: string; value: ReactNode }[] = c ? [
    { id: "scope", label: t("credentials.column.scope"), value: c.scope },
    { id: "label", label: t("credentials.column.label"), value: c.label },
    { id: "status", label: t("credentials.column.status"), value: credentialBadge(t, c) },
    { id: "priority", label: t("credentials.column.priority"), value: number(c.priority) },
    { id: "used", label: t("credentials.column.used"), value: when(c.used_at) },
    { id: "expires", label: t("credentials.column.expires"), value: when(c.expires_at) },
    { id: "token_limit", label: t("credentials.fact.token_limit"), value: c.token_limit ? number(c.token_limit) : t("credentials.fact.token_limit_none") },
    { id: "tokens_used", label: t("credentials.fact.tokens_used"), value: number(c.tokens_used) },
    { id: "calls", label: t("credentials.fact.calls"), value: number(c.call_count) },
    { id: "local_limit", label: t("credentials.fact.local_limit"), value: percent(c.pct_free) },
    ...(c.limits?.windows ?? []).map((w) => ({ id: `window:${w.label}`, label: lookup(c.scope, `limit.${w.label}`) ?? w.label, value: w.resets_at
      ? withTime(t("credentials.window_free", { pct: percent(freeOf(w)) }), w.resets_at)
      : t("credentials.window_free_unknown", { pct: percent(freeOf(w)) }) })),
    ...(c.limits?.balance_usd != null ? [{ id: "balance", label: t("credentials.fact.balance"), value: usd(locale, c.limits.balance_usd) }] : []),
    { id: "checked", label: t("credentials.fact.checked"), value: when(c.limits_at) },
  ] : [];
  return (
    <Drawer opened={c !== null} onClose={onClose} position="right" title={c ? t("credentials.drawer_title", { label: c.label }) : ""}
      closeButtonProps={{ "aria-label": t("action.close") }}>
      {c && (
        <>
          <Table>
            <Table.Tbody>
              {facts.map((f) => <Table.Tr key={f.id}><Table.Th scope="row">{f.label}</Table.Th><Table.Td>{f.value}</Table.Td></Table.Tr>)}
            </Table.Tbody>
          </Table>
          {inError(c) && (
            <Text size="sm" c="dimmed" mt="md">
              {c.error_source === "operator" ? t("credentials.error_source.operator") : t("credentials.error_source.auto")} {t("credentials.error_hint")}
            </Text>
          )}
        </>
      )}
    </Drawer>
  );
}

export function Credentials() {
  const qc = useQueryClient();
  const t = useT("panel");
  const errorText = useErrorText("panel");
  const { number } = useFormat();
  const creds = useQuery({
    queryKey: ["admin-credentials"],
    queryFn: ({ signal }) => apiFetch<Credential[]>("/api/admin/credentials", { signal }),
    refetchInterval: LIMITS_TICK_MS, // credential:limits stores new limits every minute
  });
  const [action, setAction] = useState<Action | null>(null);
  const [detail, setDetail] = useState<Credential | null>(null);
  const [relogin, setRelogin] = useState<Credential | null>(null);
  const canCreate = useCan("admin.credentials.create");
  // A new modal per opening: each one starts with an empty form.
  const [adding, setAdding] = useState({ opened: false, key: 0 });
  // Each opening of the login modal is one attempt; a credential id alone does not tell a closed
  // attempt from a reopened one.
  const attempts = useRef(0);
  const open = useRef<number | null>(null); // the attempt whose login modal is open
  const start = useMutation({
    mutationFn: ({ c }: { c: Credential; attempt: number }) =>
      apiFetch<{ id: number }>(`/api/admin/credentials/${c.id}/login`, { method: "POST" }),
    // Closed before the start answered: the login would hold the CLI until it expires.
    onSuccess: (r, v) => {
      if (open.current !== v.attempt) void apiFetch(`/api/admin/credential-logins/${r.id}/cancel`, { method: "POST" }).catch(() => undefined);
    },
  });
  const beginLogin = (c: Credential) => {
    open.current = ++attempts.current;
    setRelogin(c);
    start.mutate({ c, attempt: open.current });
  };
  const run = useMutation({
    mutationFn: (a: Action) => apiFetch(`/api/admin/credentials/${a.credential.id}/${a.kind}`, { method: "POST" }),
    onSuccess: (_r, a) => {
      notifications.show({ message: a.kind === "disable" ? t("credentials.disabled", { label: a.credential.label })
        : a.kind === "enable" ? t("credentials.enabled", { label: a.credential.label })
          : t("credentials.error_cleared", { label: a.credential.label }) });
      setAction(null);
      void qc.invalidateQueries({ queryKey: ["admin-credentials"] });
    },
    onError: (e) => notifications.show({ color: "red", message: errorText(e, "credentials.action_failed") }),
  });

  const columns: Column<Credential>[] = [
    { id: "scope", header: t("credentials.column.scope"), cell: (c) => <Clip text={c.scope}><code>{c.scope}</code></Clip>, sortValue: (c) => c.scope },
    { id: "label", header: t("credentials.column.label"), cell: (c) => c.label, sortValue: (c) => c.label },
    { id: "status", header: t("credentials.column.status"), cell: (c) => whole(credentialBadge(t, c)), sortValue: (c) => c.status },
    { id: "priority", header: t("credentials.column.priority"), cell: (c) => <PriorityCell c={c} />, sortValue: (c) => c.priority },
    { id: "used", header: t("credentials.column.used"), cell: (c) => when(c.used_at), sortValue: (c) => c.used_at ?? "" },
    { id: "expires", header: t("credentials.column.expires"), cell: (c) => when(c.expires_at), sortValue: (c) => c.expires_at ?? "" },
    { id: "used24", header: t("credentials.column.used24"), cell: (c) => number(c.tokens_used), sortValue: (c) => c.tokens_used },
    { id: "free", header: t("credentials.column.free"), sortValue: minFree, cell: (c) => <FreeCell c={c} /> },
    { id: "actions", header: t("credentials.column.actions"), cell: (c) => (
      <Group gap="xs" wrap="nowrap">
        <IconAction label={t("credentials.usage")} icon={<ChartColumn size={16} />} onClick={() => setDetail(c)} />
        {c.enabled && c.type === "oauth" && <IconAction label={t("credentials.relogin")} icon={<LogIn size={16} />} onClick={() => beginLogin(c)} />}
        {inError(c) && <IconAction label={t("credentials.clear_error")} icon={<Eraser size={16} />} onClick={() => setAction({ kind: "clear-error", credential: c })} />}
        {!c.enabled && <IconAction label={t("credentials.enable")} icon={<Power size={16} />} onClick={() => run.mutate({ kind: "enable", credential: c })} />}
        {c.enabled && <IconAction danger label={t("credentials.disable")} icon={<Ban size={16} />} onClick={() => setAction({ kind: "disable", credential: c })} />}
      </Group>
    ) },
  ];

  return (
    <div className="ag-stack">
      <PageHeader title={t("credentials.title")} description={t("credentials.description")} actions={canCreate && (
        <Button variant="primary" onClick={() => setAdding((a) => ({ opened: true, key: a.key + 1 }))}>{t("credentials.add.title")}</Button>
      )} />
      <DataTable caption={t("credentials.title")} columns={columns} rows={creds.data} rowKey={(c) => String(c.id)}
        onRowActivate={setDetail} loading={creds.isPending} error={creds.error ? errorText(creds.error, "credentials.load_failed") : null}
        onRetry={() => void creds.refetch()} emptyTitle={t("credentials.empty")} />
      {creds.data?.some(inError) && <Text size="sm" c="dimmed">{t("credentials.error_hint")}</Text>}
      <ConfirmDialog opened={action !== null} danger={action?.kind === "disable"} busy={run.isPending}
        title={action?.kind === "disable" ? t("credentials.disable_confirm.title") : t("credentials.clear_confirm.title")}
        confirmLabel={action?.kind === "disable" ? t("credentials.disable") : t("credentials.clear_error")}
        onCancel={() => setAction(null)} onConfirm={() => action && run.mutate(action)}>
        <p>{action?.kind === "disable"
          ? t("credentials.disable_confirm.text", { label: action.credential.label })
          : t("credentials.clear_confirm.text", { label: action?.credential.label ?? "" })}</p>
      </ConfirmDialog>
      <UsageDrawer c={detail} onClose={() => setDetail(null)} />
      <LoginModal c={relogin} loginId={start.data?.id ?? null} startError={start.error ? errorText(start.error, "credentials.login.start_failed") : null}
        onRetry={() => relogin && beginLogin(relogin)}
        onClose={() => { open.current = null; setRelogin(null); start.reset(); }} />
      {canCreate && <AddCredentialModal key={adding.key} opened={adding.opened} onClose={() => setAdding((a) => ({ ...a, opened: false }))} />}
    </div>
  );
}
