// Users and roles (PRD E2 §5). The API checks the leaves; this screen only renders what the
// routes answer. A user is invited by e-mail; an admin never sees a password. An admin edits a
// user's login name and password on the Edit user page (UserEdit.tsx), confirmed with their own.
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Navigate, useLocation, useNavigate } from "react-router";
import { MailX, Pencil, Send, UserCheck, UserX, X, KeyRound } from "lucide-react";
import { ActionIcon, Avatar, Checkbox, Group, Select, Tabs, Text, Tooltip, VisuallyHidden } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import {
  apiFetch, errorCode, useCan, useErrorText, useMutation, useQuery, useQueryClient, useSession, useSessionLocale, type User,
} from "@agento/api";
import {
  AppLink, Button, Card, ConfirmDialog, EmptyState, ErrorState, IconAction, DataTable, FormSection, LoadingState, PageHeader, SelectField, StatusBadge, TextField,
  useLookup, useT, type Column,
} from "@agento/ui";
import { Roles, useRoles } from "./Roles";

type InviteStatus = "none" | "open" | "expired";
/** A row of `GET /api/admin/users`. `invite_status` is separate from `is_active`. */
/** `can_reset`: the server would accept a reset link for this account (list only). */
export type UserRow = User & { invite_status?: InviteStatus; can_reset?: boolean };
interface BulkResult { id: number; status: "changed" | "skipped"; code?: string }

/** An invited person can open the link for a few days; an invite the admin did not accept or
 *  revoke can end outside this page, so the list reads again (RULES.md UI-8). */
const USERS_REFETCH_MS = 30_000;
/** The most ids one set-role request may hold. */
const BULK_MAX = 200;
/** A reset link needs a mailbox: the same shape the server checks before it sends. */
export const MAILBOX = /^[^@\s,]+@[^@\s,]+\.[^@\s,]+$/;

/** The users list: this screen and the Edit user page read the same query, so both refresh. */
export const useUsers = (enabled = true) => useQuery({
  queryKey: ["users"], refetchInterval: USERS_REFETCH_MS, enabled,
  queryFn: ({ signal }) => apiFetch<UserRow[]>("/api/admin/users", { signal }),
});

/** A colour that reads in both themes (the panel sets `color-scheme`), for what the shared badge
 *  and icon button cannot do in the dark theme: a gray badge is near black there, a red subtle icon is dim. */
const ink = (light: string, dark: string) => `light-dark(${light}, ${dark})`;
const DANGER = ink("var(--mantine-color-red-8)", "var(--mantine-color-red-4)");
/** Every row has the same three action slots, so an icon never moves when a row has fewer actions. */
const SLOT = { display: "inline-flex", alignItems: "center", justifyContent: "center" } as const;
const Slot = ({ children, size = 28 }: { children?: ReactNode; size?: number }) => <span data-slot style={{ ...SLOT, width: size, height: size }}>{children}</span>;


/** An icon button for a row. A disabled one with a `reason` still explains itself: the tooltip sits
 *  on a wrapper (a disabled button gets no pointer events) and the reason is its description. */
function RowAction({ label, icon, danger = false, disabled = false, reason, size, onClick }: {
  label: string; icon: ReactNode; danger?: boolean; disabled?: boolean; reason?: string; size?: number; onClick?: () => void;
}) {
  const id = useId();
  const why = disabled ? reason : undefined;
  return (
    <Tooltip label={why ? `${label}. ${why}` : label} position="top" withArrow multiline maw={260}>
      <span style={{ display: "inline-flex" }}>
        <ActionIcon variant="subtle" color="gray" aria-label={label} disabled={disabled} onClick={onClick} size={size}
          aria-describedby={why ? id : undefined} style={danger && !disabled ? { color: DANGER } : undefined}>{icon}</ActionIcon>
        {why && <VisuallyHidden id={id}>{why}</VisuallyHidden>}
      </span>
    </Tooltip>
  );
}

const useRoleOptions = () => (useRoles().data ?? []).map((r) => ({ value: r.code, label: r.label }));

function InviteUser() {
  const qc = useQueryClient();
  const [username, setUsername] = useState("");
  const [role, setRole] = useState("user");
  const session = useSessionLocale();
  const [picked, setPicked] = useState<string | null>(null);
  const roles = useRoleOptions();
  const t = useT("panel");
  const errorText = useErrorText();
  const language = picked ?? session?.instance;
  const invite = useMutation({
    mutationFn: () => apiFetch<UserRow>("/api/admin/users:invite", {
      method: "POST", json: { username: username.trim().toLowerCase(), role, ...(language ? { locale: language } : {}) },
    }),
    onSuccess: (u) => {
      // The mail is sent in the background; a failure shows in the log only, so the text says what to do.
      notifications.show({ message: t("users.invited", { username: u.username }) });
      setUsername("");
      void qc.invalidateQueries({ queryKey: ["users"] });
    },
  });
  return (
    <div style={{ maxWidth: 480 }}>
    <Card>
      {/* The old success toast must not stay beside a new error. The text of a taken name says
          "e-mail address" here: the code text elsewhere speaks of a login name. */}
      <FormSection title={t("users.invite.title")} onSubmit={() => { notifications.clean(); invite.mutate(); }}
        error={invite.error ? (errorCode(invite.error) === "USERNAME_TAKEN" ? t("users.invite.taken") : errorText(invite.error, "users.invite_failed")) : null}>
        <TextField label={t("users.invite.username")} name="new-username" autoComplete="off" inputMode="email" required
          hint={t("users.invite.hint")} value={username} onChange={(e) => setUsername(e.target.value)} />
        <SelectField label={t("users.invite.role")} name="new-role" options={roles} value={role} onChange={setRole} />
        {session && session.available.length > 1 && (
          <SelectField label={t("users.invite.locale")} name="new-locale" value={language}
            options={session.available.map((l) => ({ value: l.tag, label: l.name }))} onChange={setPicked} />
        )}
        <div className="ag-row"><Button type="submit" variant="primary" disabled={invite.isPending}>{t("users.invite.submit")}</Button></div>
      </FormSection>
    </Card>
    </div>
  );
}

/** Two separate states: an inactive account and an invitation that is open or ended. A
 *  deactivated pending invitation shows both. */
function UserStatus({ user }: { user: UserRow }) {
  const t = useT("panel");
  const invite = user.invite_status ?? "none";
  if (user.is_active && invite === "none") return <StatusBadge tone="succeeded">{t("users.status.active")}</StatusBadge>;
  return (
    <Group gap={4} wrap="nowrap">
      {!user.is_active && <StatusBadge tone="neutral">{t("users.status.inactive")}</StatusBadge>}
      {invite === "open" && <StatusBadge tone="info">{t("users.status.invited")}</StatusBadge>}
      {invite === "expired" && <StatusBadge tone="blocked">{t("users.status.invite_expired")}</StatusBadge>}
    </Group>
  );
}

/** The result of one set-role request: one line for each id, in the order the server answered. */
function BulkOutcome({ results, names, onClose }: { results: BulkResult[]; names: Map<number, string>; onClose: () => void }) {
  const t = useT("panel");
  const lookup = useLookup();
  const line = (r: BulkResult) => {
    const username = names.get(r.id) ?? String(r.id);
    if (r.status === "changed") return t("users.bulk.changed", { username });
    const reason = (r.code && lookup("panel", `error.${r.code}`)) || t("users.action_failed");
    return t("users.bulk.skipped", { username, reason });
  };
  // A new result comes into view and takes the focus: the user may have scrolled down the list.
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    box.current?.focus({ preventScroll: true });
    box.current?.scrollIntoView({ block: "nearest" });
  }, [results]);
  return (
    <div ref={box} tabIndex={-1} style={{ maxWidth: 560, outline: "none" }}>
      <Card title={t("users.bulk.result")} actions={<IconAction label={t("action.close")} icon={<X size={16} />} onClick={onClose} />}>
        <ul role="status" style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 4 }}>
          {results.map((r) => <li key={r.id} style={{ overflowWrap: "anywhere" }}>{line(r)}</li>)}
        </ul>
      </Card>
    </div>
  );
}

function UserTable() {
  const me = useSession();
  // Display only (the API checks too): resend and revoke follow the invite leaf; reset, set-role,
  // role change and (de)activate follow the edit leaf.
  const canInvite = useCan("admin.users.invite"), canEdit = useCan("admin.users.edit");
  const qc = useQueryClient();
  const users = useUsers();
  const navigate = useNavigate();
  // The Edit user page: only an admin may rename or set a password (the server checks it too).
  const editable = (u: UserRow) => canEdit && me?.role === "admin" && u.id !== me.id;
  const roles = useRoleOptions();
  const [deactivate, setDeactivate] = useState<UserRow | null>(null);
  const [revoke, setRevoke] = useState<UserRow | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<number>>(new Set());
  const [bulkRole, setBulkRole] = useState<string | null>(null);
  const [outcome, setOutcome] = useState<BulkResult[] | null>(null);
  const t = useT("panel");
  const errorText = useErrorText();
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ["users"] });
    void qc.invalidateQueries({ queryKey: ["roles"] });
  };
  const update = useMutation({
    mutationFn: ({ id, patch }: { id: number; patch: Partial<Pick<User, "role" | "is_active">> }) =>
      apiFetch<UserRow>(`/api/admin/users/${id}`, { method: "PATCH", json: patch }),
    onSuccess: (u) => {
      notifications.show({ message: t("users.updated", { username: u.username }) });
      setDeactivate(null);
      refresh();
    },
    onError: (e) => notifications.show({ color: "red", message: errorText(e, "users.update_failed") }),
  });
  const act = useMutation({
    mutationFn: ({ user, action }: { user: UserRow; action: "resend" | "reset" | "revoke" }) => (action === "revoke"
      ? apiFetch(`/api/admin/users/${user.id}`, { method: "DELETE" })
      : apiFetch(`/api/admin/users/${user.id}/${action === "resend" ? "invite" : "reset"}`, { method: "POST" })),
    onSuccess: (_answer, { user, action }) => {
      const { username } = user;
      notifications.show({ message: { resend: t("users.resent", { username }), reset: t("users.reset_sent", { username }), revoke: t("users.revoked", { username }) }[action] });
      setRevoke(null);
      refresh();
    },
    onError: (e) => {
      setRevoke(null);
      notifications.show({ color: "red", message: errorText(e, "users.action_failed") });
      refresh();
    },
  });
  // Only rows still in the list count: a user who was revoked or removed leaves the selection.
  const rows = users.data ?? [];
  const chosen = rows.filter((u) => selected.has(u.id));
  const bulk = useMutation({
    mutationFn: (role: string) => apiFetch<{ results: BulkResult[] }>("/api/admin/users:set-role", {
      method: "POST", json: { ids: chosen.map((u) => u.id), role },
    }),
    onSuccess: ({ results }) => {
      setOutcome(results);
      setSelected(new Set());
      refresh();
    },
    onError: (e) => notifications.show({ color: "red", message: errorText(e, "users.bulk.failed") }),
  });
  const toggle = (id: number, on: boolean) => setSelected((old) => {
    const next = new Set(old);
    if (on) next.add(id); else next.delete(id);
    return next;
  });
  const selectable = rows.filter((u) => u.id !== me?.id).slice(0, BULK_MAX);
  const full = chosen.length >= BULK_MAX;
  const busy = update.isPending || act.isPending;

  // One set of cells for both layouts: a table, and under 640px a card for each user.
  const narrow = useMediaQuery("(max-width: 640px)") ?? false;
  const roleWidth = `calc(${Math.max(8, ...roles.map((r) => r.label.length))}ch + 36px)`;
  const cells = {
    // On a phone the whole 44px square is the hit area: the label around the box takes the tap.
    select: (u: UserRow) => (
      <label htmlFor={`select-user-${u.id}`} style={narrow ? { display: "inline-flex", alignItems: "center", justifyContent: "center", minWidth: 44, minHeight: 44 } : undefined}>
        <Checkbox id={`select-user-${u.id}`} aria-label={t("users.select", { username: u.username })} checked={selected.has(u.id)}
          disabled={u.id === me?.id || (!selected.has(u.id) && full)} onChange={(e) => toggle(u.id, e.currentTarget.checked)} />
      </label>
    ),
    user: (u: UserRow) => (
      <Group gap="sm" wrap="nowrap">
        <Avatar name={u.username} radius="xl" aria-hidden
          style={{ background: ink("var(--mantine-color-gray-2)", "var(--mantine-color-dark-4)"), color: ink("var(--mantine-color-gray-8)", "var(--mantine-color-dark-0)") }} />
        <div style={{ minWidth: 0 }}>
          {editable(u)
            ? <AppLink to={`/users/${u.id}`} fz="sm" fw={500} c="inherit" style={{ overflowWrap: "anywhere" }}>{u.username}</AppLink>
            : <Text fz="sm" fw={500} style={{ overflowWrap: "anywhere" }}>{u.username}</Text>}
          {u.id === me?.id && <Text fz="xs" c="dimmed">{t("users.you")}</Text>}
          {!MAILBOX.test(u.username) && <Text fz="xs" c="dimmed">{t("users.not_email")}</Text>}
        </div>
      </Group>
    ),
    // An invitation that is not accepted has a role that the invite set: it shows as text, and does not change here.
    role: (u: UserRow) => (u.invite_status ?? "none") !== "none"
      ? <Text fz="sm" w={roleWidth}>{roles.find((r) => r.value === u.role)?.label ?? u.role}</Text>
      : (
        <Select data={roles} value={u.role} variant="unstyled" allowDeselect={false} aria-label={t("users.role_of", { username: u.username })}
          disabled={!canEdit || update.isPending} w={roleWidth}
          onChange={(role) => role && role !== u.role && update.mutate({ id: u.id, patch: { role } })} />
      ),
    status: (u: UserRow) => <UserStatus user={u} />,
    actions: (u: UserRow) => {
      const touch = narrow ? 44 : undefined;
      const invited = (u.invite_status ?? "none") !== "none";
      const mailbox = MAILBOX.test(u.username);
      const resetReason = !mailbox ? (editable(u) ? t("users.reset_no_mailbox") : t("users.reset_no_mailbox_cli")) : u.can_reset !== true ? t("users.reset_unavailable") : undefined;
      return (
        <Group gap={narrow ? "xs" : 4} wrap="nowrap">
          <Slot size={touch}>
            {editable(u) && <IconAction label={t("users.edit.action", { username: u.username })} icon={<Pencil size={16} />}
              size={touch} onClick={() => void navigate(`/users/${u.id}`)} />}
          </Slot>
          <Slot size={touch}>
            {canInvite && invited && <RowAction label={t("users.resend")} icon={<Send size={16} />} size={touch} disabled={!u.is_active || busy}
              onClick={() => act.mutate({ user: u, action: "resend" })} />}
            {canEdit && !invited && <RowAction label={t("users.send_reset")} icon={<KeyRound size={16} />} size={touch}
              disabled={!u.is_active || !mailbox || u.can_reset !== true || busy} reason={u.is_active ? resetReason : undefined}
              onClick={() => act.mutate({ user: u, action: "reset" })} />}
          </Slot>
          <Slot size={touch}>
            {canInvite && invited && <RowAction danger label={t("users.revoke")} icon={<MailX size={16} />} size={touch} disabled={busy} onClick={() => setRevoke(u)} />}
          </Slot>
          <Slot size={touch}>
            {canEdit && (u.is_active
              ? <RowAction danger label={t("users.deactivate")} icon={<UserX size={16} />} size={touch}
                disabled={u.id === me?.id} reason={t("users.deactivate_self")} onClick={() => setDeactivate(u)} />
              : <RowAction label={t("users.activate")} icon={<UserCheck size={16} />} size={touch} disabled={busy} onClick={() => update.mutate({ id: u.id, patch: { is_active: true } })} />)}
          </Slot>
        </Group>
      );
    },
  };
  // The select column has no visible header: each checkbox names its user.
  const columns: Column<UserRow>[] = [
    ...(canEdit ? [{ id: "select", header: "", cell: cells.select } satisfies Column<UserRow>] : []),
    { id: "username", header: t("users.column.user"), sortValue: (u) => u.username, cell: cells.user },
    { id: "role", header: t("users.column.role"), sortValue: (u) => u.role, cell: cells.role },
    { id: "active", header: t("users.column.status"), nowrap: true,
      sortValue: (u) => (!u.is_active ? 3 : u.invite_status === "open" ? 1 : u.invite_status === "expired" ? 2 : 0),
      cell: cells.status },
    { id: "actions", header: t("users.column.actions"), cell: cells.actions },
  ];
  const loadError = users.error ? errorText(users.error, "users.load_failed") : null;

  return (
    <>
      {canEdit && rows.length > 0 && (
        <div className="ag-row" style={{
          position: "sticky", top: "calc(var(--app-shell-header-offset, 0px) + 8px)", zIndex: 10, padding: "8px 12px", borderRadius: "var(--mantine-radius-md)",
          background: ink("var(--mantine-color-white)", "var(--mantine-color-dark-6)"), border: `1px solid ${ink("var(--mantine-color-gray-3)", "var(--mantine-color-dark-4)")}`,
        }}>
          {chosen.length === 0
            ? <Button variant="subtle" onClick={() => setSelected(new Set(selectable.map((u) => u.id)))}>{t("users.bulk.select_all", { count: selectable.length })}</Button>
            : (
              <>
                <Text fz="sm" fw={500} role="status">{t("users.bulk.selected", { count: chosen.length })}</Text>
                {full && <Text fz="sm" c="dimmed">{t("users.bulk.limit", { max: BULK_MAX })}</Text>}
                {/* On a phone the role list takes the whole row, and both buttons share the next one. */}
                <div style={narrow ? { flex: "1 1 100%" } : undefined}>
                  <SelectField hideLabel label={t("users.bulk.role")} placeholder={t("users.bulk.role")} options={roles}
                    value={bulkRole ?? undefined} onChange={setBulkRole} />
                </div>
                <Button variant="primary" disabled={bulkRole === null || bulk.isPending} onClick={() => bulkRole && bulk.mutate(bulkRole)}
                  // The shared disabled colour is near the dark page colour: keep a readable one in both themes.
                  style={bulkRole === null || bulk.isPending ? { background: ink("var(--mantine-color-gray-2)", "var(--mantine-color-dark-4)"), color: ink("var(--mantine-color-gray-7)", "var(--mantine-color-gray-5)") } : undefined}>
                  {t("users.bulk.apply")}
                </Button>
                <Button variant="subtle" onClick={() => setSelected(new Set())}>{t("users.bulk.clear")}</Button>
              </>
            )}
        </div>
      )}
      {outcome && <BulkOutcome results={outcome} names={new Map(rows.map((u) => [u.id, u.username]))} onClose={() => setOutcome(null)} />}
      {narrow ? (
        users.isPending ? <LoadingState />
          : loadError ? <ErrorState message={loadError} onRetry={() => void users.refetch()} />
            : rows.length === 0 ? <EmptyState title={t("users.empty")} />
              : (
                <ul className="ag-stack" aria-label={t("users.title")} style={{ listStyle: "none", margin: 0, padding: 0 }}>
                  {rows.map((u) => (
                    <li key={u.id}>
                      <Card>
                        <div className="ag-stack">
                          <Group justify="space-between" wrap="nowrap" align="flex-start">
                            {cells.user(u)}
                            {canEdit && cells.select(u)}
                          </Group>
                          <Group justify="space-between" wrap="wrap" gap="xs">{cells.role(u)}{cells.status(u)}</Group>
                          {cells.actions(u)}
                        </div>
                      </Card>
                    </li>
                  ))}
                </ul>
              )
      ) : (
        <DataTable caption={t("users.title")} columns={columns} rows={users.data} rowKey={(u) => String(u.id)}
          loading={users.isPending} error={loadError} onRetry={() => void users.refetch()} emptyTitle={t("users.empty")} />
      )}
      <ConfirmDialog opened={deactivate !== null} title={t("users.deactivate_confirm.title")} danger confirmLabel={t("users.deactivate")}
        busy={update.isPending} onCancel={() => setDeactivate(null)}
        onConfirm={() => deactivate && update.mutate({ id: deactivate.id, patch: { is_active: false } })}>
        <p>{t("users.deactivate_confirm.text", { username: deactivate?.username ?? "" })}</p>
      </ConfirmDialog>
      <ConfirmDialog opened={revoke !== null} title={t("users.revoke_confirm.title")} danger confirmLabel={t("users.revoke")}
        busy={act.isPending} onCancel={() => setRevoke(null)}
        onConfirm={() => revoke && act.mutate({ user: revoke, action: "revoke" })}>
        <p>{t("users.revoke_confirm.text", { username: revoke?.username ?? "" })}</p>
      </ConfirmDialog>
    </>
  );
}

export function Users() {
  const navigate = useNavigate();
  const tab = useLocation().pathname.startsWith("/users/roles") ? "roles" : "users";
  const users = useCan("admin.users"), roles = useCan("admin.roles"), invite = useCan("admin.users.invite");
  const t = useT("panel");
  // The list needs admin.users. The invite leaf alone shows the Invite form without the list.
  const usersTab = users || invite;
  if (tab === "users" && !usersTab && roles) return <Navigate to="/users/roles" replace />;
  if (tab === "users" ? !usersTab : !roles) {
    return (
      <div className="ag-stack">
        <PageHeader title={t("users.title")} description={t("users.description")} />
        <EmptyState title={t("error.FORBIDDEN")} />
      </div>
    );
  }
  return (
    <div className="ag-stack">
      <PageHeader title={t("users.title")} description={t("users.description")} />
      <Tabs value={tab} onChange={(next) => void navigate(next === "roles" ? "/users/roles" : "/users")}>
        <Tabs.List>
          {usersTab && <Tabs.Tab value="users">{t("users.tab.users")}</Tabs.Tab>}
          {roles && <Tabs.Tab value="roles">{t("users.tab.roles")}</Tabs.Tab>}
        </Tabs.List>
        <Tabs.Panel value="users" pt="md"><div className="ag-stack">{invite && <InviteUser />}{users && <UserTable />}</div></Tabs.Panel>
        <Tabs.Panel value="roles" pt="md"><Roles /></Tabs.Panel>
      </Tabs>
    </div>
  );
}
