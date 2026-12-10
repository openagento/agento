// Edit user (DECISIONS.md D-ACCOUNT-6): an admin changes another user's login name, role and password,
// and types their own password to save, as in Magento. The row comes from the Users list query; the
// server decides what is valid and checks the admin's password under the row lock.
import { useEffect, useRef, useState } from "react";
import { Navigate, useNavigate, useParams } from "react-router";
import { Breadcrumbs, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { apiFetch, errorCode, useCan, useErrorText, useMutation, useQueryClient, useSession } from "@agento/api";
import {
  AppLink, Button, EmptyState, ErrorState, LoadingState, PageColumn, PageHeader, Section, Sections, SelectField, TextField, useDocumentTitle, useT,
} from "@agento/ui";
import { useRoles } from "./Roles";
import { MAILBOX, useUsers, type UserRow } from "./Users";

type Field = "username" | "role" | "password" | "current";
/** The field and section a refusal belongs to (UI-11); any other code is a form-level message. */
const FIELD_OF: Record<string, Field> = {
  PASSWORD_WRONG: "current", AUTH_THROTTLED: "current", USERNAME_INVALID: "username", USERNAME_TAKEN: "username",
  PASSWORD_INVALID: "password", ROLE_UNKNOWN: "role", LAST_ADMIN: "role",
};
const SECTION_OF: Record<Field, string> = { username: "account", role: "account", password: "password", current: "confirm" };
const ID_OF: Record<Field, string> = {
  username: "user-edit-username", role: "user-edit-role", password: "user-edit-password", current: "user-edit-current",
};
const SECTIONS = ["account", "password", "confirm"];

function EditForm({ row }: { row: UserRow }) {
  const t = useT("panel");
  const errorText = useErrorText();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const roles = (useRoles().data ?? []).map((r) => ({ value: r.code, label: r.label }));
  // A field the admin has not touched shows the latest row, so a refresh never sends a stale value back.
  const [draft, setDraft] = useState<{ username?: string; role?: string }>({});
  const [password, setPassword] = useState("");
  const [again, setAgain] = useState("");
  const [current, setCurrent] = useState("");
  const [mismatch, setMismatch] = useState(false);
  const [open, setOpen] = useState(SECTIONS);
  const invited = (row.invite_status ?? "none") !== "none";

  const username = draft.username ?? row.username;
  const role = draft.role ?? row.role;
  const newName = username.trim().toLowerCase();
  const patch = {
    ...(newName !== row.username ? { username: newName } : {}),
    ...(!invited && role !== row.role ? { role } : {}),
    ...(password ? { password } : {}),
  };
  const changed = Object.keys(patch).length > 0;

  // Open the section that holds the field, then focus it once it shows (UI-11). The role select is
  // a combobox inside a wrapper: focus its input.
  const reveal = (f: Field) => {
    setOpen((o) => (o.includes(SECTION_OF[f]) ? o : [...o, SECTION_OF[f]]));
    // The section opens over a few frames and a hidden field takes no focus: try each frame until it does.
    let frames = 60;
    const tryFocus = () => {
      const box = document.getElementById(ID_OF[f]);
      const input = box?.matches("input") ? box : box?.querySelector("input");
      input?.focus();
      if (input && document.activeElement !== input && --frames > 0) requestAnimationFrame(tryFocus);
    };
    requestAnimationFrame(tryFocus);
  };

  const checked = useRef<Record<string, unknown> | null>(null);
  // A change the admin left (Cancel, another page) before it was sent is dropped, not sent later.
  useEffect(() => () => { checked.current = null; }, []);
  const save = useMutation({
    // The body is the values checked at submit (a save paused offline never sends a later edit). It
    // goes in a ref, not in mutate(): the mutation cache keeps its variables, and they hold passwords.
    mutationFn: () => {
      const body = checked.current;
      checked.current = null;
      // Left the form before the request went out (paused offline): send nothing, ever.
      if (!body) throw new Error("not sent");
      return apiFetch<UserRow & { signed_out: boolean }>(`/api/admin/users/${row.id}`, { method: "PATCH", json: body });
    },
    // Always, also after the admin left the page: the toast and the fresh lists.
    onSuccess: (saved) => {
      notifications.show({ message: saved.signed_out ? t("users.edit.saved", { username: saved.username }) : t("users.edit.saved_only") });
      void qc.invalidateQueries({ queryKey: ["users"] });
    },
    onError: (error) => {
      if (errorCode(error) === "ROLE_UNKNOWN") void qc.invalidateQueries({ queryKey: ["roles"] });
    },
    // The admin's password never stays in a field after a try. The other fields stay, so the admin
    // fixes only the one that was refused.
    onSettled: () => setCurrent(""),
  });
  const field = FIELD_OF[errorCode(save.error) ?? ""] as Field | undefined;
  const errorAt = (f: Field) => (field === f && save.error ? errorText(save.error, "users.update_failed") : null);

  const submit = () => {
    setMismatch(password !== again);
    if (password !== again) return reveal("password");
    // Only while this form is mounted (TanStack calls these per-call callbacks then only): a slow save
    // must not take the admin away from the page they went to meanwhile.
    checked.current = { ...patch, current_password: current };
    save.mutate(undefined, {
      onSuccess: () => void navigate("/users"),
      onError: (error) => { const f = FIELD_OF[errorCode(error) ?? ""]; if (f) reveal(f); },
    });
  };

  return (
    <form className="ag-stack" onSubmit={(e) => { e.preventDefault(); submit(); }}>
      <Sections value={open} onChange={setOpen}>
        <Section value="account" title={t("users.edit.account.title")} description={t("users.edit.account.description")}
          summary={username}>
          <TextField label={t("users.edit.username")} id={ID_OF.username} name="username" autoComplete="off" inputMode="email"
            hint={MAILBOX.test(row.username) ? t("users.edit.username_hint") : t("users.edit.username_legacy")}
            error={errorAt("username")} value={username}
            onChange={(e) => setDraft((d) => ({ ...d, username: e.target.value }))} />
          {!invited && (
            <div id={ID_OF.role}>
              <SelectField label={t("users.column.role")} name="role" options={roles} value={role} error={errorAt("role")}
                onChange={(v) => setDraft((d) => ({ ...d, role: v }))} />
            </div>
          )}
        </Section>
        <Section value="password" title={t("users.edit.password.title")} description={t("users.edit.password.description")}>
          <TextField label={t("users.edit.password.new")} id={ID_OF.password} name="new-password" type="password" autoComplete="new-password"
            error={mismatch ? t("profile.password.mismatch") : errorAt("password")} value={password} onChange={(e) => setPassword(e.target.value)} />
          <TextField label={t("users.edit.password.again")} name="new-password-again" type="password" autoComplete="new-password"
            value={again} onChange={(e) => setAgain(e.target.value)} />
        </Section>
        <Section value="confirm" title={t("users.edit.confirm.title")} description={t("users.edit.confirm.description")}>
          <TextField label={t("users.edit.confirm.label")} id={ID_OF.current} name="current-password" type="password"
            autoComplete="current-password" error={errorAt("current")} value={current} onChange={(e) => setCurrent(e.target.value)} />
        </Section>
      </Sections>
      {save.error && !field && <p className="ag-field__error" role="alert">{errorText(save.error, "users.update_failed")}</p>}
      <div className="ag-row">
        <Button type="submit" variant="primary" disabled={!changed || save.isPending}>{t("action.save")}</Button>
        <Button variant="subtle" onClick={() => void navigate("/users")}>{t("action.cancel")}</Button>
      </div>
    </form>
  );
}

export function UserEdit() {
  const id = Number(useParams().id);
  const me = useSession();
  const t = useT("panel");
  const ui = useT("ui");
  const errorText = useErrorText();
  // Display only: the server refuses a rename or a password from anyone but an admin.
  const canList = useCan("admin.users"), canEdit = useCan("admin.users.edit");
  const allowed = canList && canEdit && me?.role === "admin";
  const users = useUsers(allowed);
  const row = users.data?.find((u) => u.id === id);
  useDocumentTitle(row?.username ?? t("users.edit.title"));
  if (me && id === me.id) return <Navigate to="/profile" replace />;
  const back = <AppLink to="/users">{t("users.edit.back")}</AppLink>;

  return (
    <PageColumn>
      <Breadcrumbs>
        <AppLink to="/users" fz="sm">{t("users.title")}</AppLink>
        <Text fz="sm" c="dimmed">{row?.username ?? t("users.edit.title")}</Text>
      </Breadcrumbs>
      {!allowed ? <EmptyState title={t("error.FORBIDDEN")} action={back} />
        : users.isPending ? <LoadingState />
          : !users.data ? <ErrorState message={errorText(users.error, "users.load_failed")} onRetry={() => void users.refetch()} />
            : !row ? <EmptyState title={t("users.edit.not_found")} action={back} />
              : (
                <>
                  <PageHeader title={row.username} description={t("users.edit.description")} />
                  {/* A failed refresh keeps the last row and the form, so no typed change is lost (UI-8). */}
                  {users.error && (
                    <p className="ag-row ag-muted" role="status">{t("users.edit.refresh_failed")}
                      <Button variant="subtle" onClick={() => void users.refetch()}>{ui("state.retry")}</Button></p>
                  )}
                  <EditForm key={row.id} row={row} />
                </>
              )}
    </PageColumn>
  );
}
