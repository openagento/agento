// The sign-in steps that a re-login and a new credential share, the Add credential modal, and the
// priority cell. Credentials.tsx imports from here, never the other way round.
import { useEffect, useEffectEvent, useId, useRef, useState, type ComponentPropsWithRef, type ReactNode, type SyntheticEvent } from "react";
import { TriangleAlert } from "lucide-react";
import {
  ActionIcon, Alert, Anchor, Group, Input, Loader, Modal, NumberInput, PasswordInput, Popover, SegmentedControl, Select, Stack, Text, Tooltip,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { apiFetch, errorCode, useCan, useErrorText, useMutation, useQuery, useQueryClient } from "@agento/api";
import { Button, CopyButton, EmptyState, ErrorState, LoadingState, TextField, useFormat, useT, type Translate } from "@agento/ui";
import type { Credential } from "./Credentials";
import css from "./Credentials.module.css";

export interface Login {
  status: "pending" | "starting" | "waiting" | "verifying" | "done" | "failed" | "cancelled";
  verify_url: string | null; user_code: string | null; needs_code: boolean; error_code: string | null; expires_at: string;
  credential_id: number | null; conflict_label: string | null; is_new: boolean;
}
const ACTIVE = new Set<Login["status"]>(["pending", "starting", "waiting", "verifying"]);
const loginKey = (id: number | null) => ["credential-login", id];
/** An idle worker claims a key in 2–5 s; a busy one leaves it to the next minute's worker. */
const SLOW_MS = 10_000;

/** `error_code` is a fixed word from the worker; CLI output never reaches the panel (SEC-6). */
const loginErrors = (t: Translate): Record<string, string> => ({
  expired: t("credentials.login.error.expired"),
  cli_failed: t("credentials.login.error.cli_failed"),
  bad_url: t("credentials.login.error.bad_url"),
  disabled: t("credentials.login.error.disabled"),
  busy: t("credentials.login.error.busy"),
  unsupported: t("credentials.login.error.unsupported"),
  abandoned: t("credentials.login.error.abandoned"),
  invalid_secret: t("credentials.login.error.invalid_secret"),
});
const labelTaken = (t: Translate, id: number | null) => t("credentials.login.error.label_taken", { id: id ?? "" });
const loginFailure = (t: Translate, l: Login) => l.status === "cancelled" ? t("credentials.login.cancelled")
  : l.error_code === "label_taken" ? labelTaken(t, l.credential_id)
    : loginErrors(t)[l.error_code ?? ""] ?? t("credentials.login.failed");
// The server takes 1–300 printable ASCII characters with no space (RSA-OAEP seals at most 318 bytes).
const CODE = /^[\x21-\x7e]{1,300}$/;
// The server's `_LABEL_TEXT`: 1 to 100 characters, no C0 or C1 control character.
const isLabel = (label: string) => {
  const chars = [...label];
  return chars.length >= 1 && chars.length <= 100 && chars.every((ch) => {
    const code = ch.codePointAt(0) ?? 0;
    return code > 0x1f && (code < 0x7f || code > 0x9f);
  });
};
// The server's `validate_priority`: a whole number from 0 to 1000.
const isPriority = (v: number | string): v is number => typeof v === "number" && Number.isInteger(v) && v >= 0 && v <= 1000;
// The hint goes under the input, as in `TextField`.
const ORDER = ["label", "input", "description", "error"] as ("label" | "input" | "description" | "error")[];

/** A login the user leaves while it runs still holds the CLI (or the new name) until it expires:
 *  leaving cancels it. No answer yet = running. */
export function useLeaveLogin() {
  const qc = useQueryClient();
  const errorText = useErrorText("panel");
  return (loginId: number | null) => {
    if (loginId === null) return;
    const l = qc.getQueryData<Login>(loginKey(loginId));
    if (!l || ACTIVE.has(l.status)) {
      apiFetch(`/api/admin/credential-logins/${loginId}/cancel`, { method: "POST" })
        .catch((e) => notifications.show({ color: "red", message: errorText(e, "credentials.login.cancel_failed") }));
    }
    // The limits are read just after the login commits (core observer), so read the list again.
    if (l?.status === "done") void qc.invalidateQueries({ queryKey: ["admin-credentials"] });
  };
}

function CodeForm({ loginId }: { loginId: number }) {
  const t = useT("panel");
  const errorText = useErrorText("panel");
  const [code, setCode] = useState("");
  const [invalid, setInvalid] = useState(false);
  const send = useMutation({
    mutationFn: (value: string) => apiFetch(`/api/admin/credential-logins/${loginId}/code`, { method: "POST", json: { code: value } }),
  });
  if (send.isSuccess) return <Text>{t("credentials.login.checking")}</Text>;
  const save = () => {
    const value = code.trim();
    setInvalid(!CODE.test(value));
    if (CODE.test(value)) send.mutate(value);
    else send.reset();
  };
  const error = invalid ? t("credentials.login.code_invalid")
    : send.error ? errorText(send.error, "credentials.login.code_failed") : null;
  return (
    <form className="ag-stack" onSubmit={(e) => { e.preventDefault(); save(); }}>
      <TextField label={t("credentials.login.code_label")} value={code} error={error} autoComplete="off"
        onChange={(e) => setCode(e.currentTarget.value)} />
      <Group><Button type="submit" variant="primary" disabled={send.isPending}>{t("action.save")}</Button></Group>
    </form>
  );
}

const busy = (text: string, more?: ReactNode) => (
  <Stack gap="xs" role="status">
    <Group gap="xs"><Loader size="xs" /><Text>{text}</Text></Group>
    {more}
  </Stack>
);

/** One login, from its start to its end. `saving`: an API key, which has no page to open.
 *  `onDone` gets the login once, when it ends (done, failed or cancelled). */
export function LoginSteps({ loginId, startError, onRetry, onDone, saving = false }: {
  loginId: number | null; startError: string | null; onRetry: () => void; onDone?: (login: Login) => void; saving?: boolean;
}) {
  const qc = useQueryClient();
  const t = useT("panel");
  const errorText = useErrorText("panel");
  const poll = useQuery({
    queryKey: loginKey(loginId),
    queryFn: ({ signal }) => apiFetch<Login>(`/api/admin/credential-logins/${loginId}`, { signal }),
    enabled: loginId !== null,
    refetchInterval: (q) => (q.state.data && !ACTIVE.has(q.state.data.status) ? false : 2000),
  });
  const l = loginId === null ? undefined : poll.data;
  const ended = useEffectEvent((login: Login) => onDone?.(login));
  const reported = useRef<number | null>(null);
  useEffect(() => {
    if (!l || ACTIVE.has(l.status) || reported.current === loginId) return;
    reported.current = loginId;
    if (l.status === "done") void qc.invalidateQueries({ queryKey: ["admin-credentials"] });
    ended(l);
  }, [l, loginId, qc]);
  const [slowFor, setSlowFor] = useState<number | null>(null);
  useEffect(() => {
    if (!saving || loginId === null) return;
    const timer = setTimeout(() => setSlowFor(loginId), SLOW_MS);
    return () => clearTimeout(timer);
  }, [saving, loginId]);
  const retry = (label: string) => <Group><Button variant="primary" onClick={onRetry}>{label}</Button></Group>;
  let body: ReactNode;
  if (startError) body = <><Text>{startError}</Text>{retry(t("credentials.login.retry"))}</>;
  else if (saving && (!l || ACTIVE.has(l.status))) {
    body = busy(t("credentials.add.saving"), slowFor === loginId && <Text size="sm" c="dimmed">{t("credentials.add.slow")}</Text>);
  } else if (!l || l.status === "pending" || l.status === "starting") body = busy(t("credentials.login.starting"));
  else if (l.status === "waiting") body = (
    <>
      {l.verify_url && (
        <Anchor href={l.verify_url} target="_blank" rel="noopener noreferrer">{t("credentials.login.open_page")}</Anchor>
      )}
      {l.user_code && (
        <Group gap="xs"><Text>{t("credentials.login.enter_code")}</Text><code>{l.user_code}</code><CopyButton value={l.user_code} /></Group>
      )}
      {l.needs_code && loginId !== null && <CodeForm key={loginId} loginId={loginId} />}
    </>
  );
  else if (l.status === "verifying") body = busy(t("credentials.login.checking"));
  else if (l.status === "done") body = (
    <div className={css.done} role="status">
      <svg className={css.mark} viewBox="0 0 52 52" aria-hidden="true">
        <circle cx="26" cy="26" r="23" pathLength={1} />
        <path d="M15 27l7 7 15-15" pathLength={1} />
      </svg>
      <Text>{t("credentials.login.done")}</Text>
    </div>
  );
  else body = <><Text>{loginFailure(t, l)}</Text>{retry(l.error_code === "label_taken" ? t("credentials.add.change_name") : t("credentials.login.retry"))}</>;
  return (
    <div className="ag-stack">
      {poll.error && <Text c="red">{errorText(poll.error, "credentials.login.status_failed")}</Text>}
      {body}
    </div>
  );
}

type Mode = "interactive_oauth" | "api_key";
interface RegistrationScope { scope: string; modes: Mode[] }
interface Draft { scope: string; mode: Mode | null; label: string; priority: number | string; secret: string }
type Field = "label" | "priority" | "secret" | "form";
/** Why the form is shown again: a refusal of the request, or how the worker ended (`takenBy`: the
 *  name's holder; under `secret`: the vendor refused the key). */
type Problem = { field: Field; refusal?: unknown; takenBy?: number | null };
/** The field a refusal belongs under; any other refusal shows under the form. */
const FIELD_OF: Record<string, Field> = { CREDENTIAL_LABEL_TAKEN: "label", CREDENTIAL_PRIORITY_INVALID: "priority" };

/** Step 1 is the form; step 2 the sign-in (or the save of the key) in the same modal; a new
 *  credential on an account that another one already holds ends on a warning. The parent mounts
 *  a new instance per opening, so each opening starts empty. */
export function AddCredentialModal({ opened, onClose }: { opened: boolean; onClose: () => void }) {
  const t = useT("panel");
  const errorText = useErrorText("panel");
  const qc = useQueryClient();
  const leave = useLeaveLogin();
  const canEdit = useCan("admin.credentials.edit");
  const typeId = useId();
  // A refused field takes the focus, so its error is read with it (the submit was disabled meanwhile).
  const ids: Record<Field, string> = { label: useId(), priority: useId(), secret: useId(), form: useId() };
  const scopes = useQuery({
    queryKey: ["credential-scopes"],
    queryFn: ({ signal }) => apiFetch<RegistrationScope[]>("/api/admin/credential-scopes", { signal }),
    enabled: opened,
  });
  const [draft, setDraft] = useState<Draft>({ scope: "", mode: null, label: "", priority: 0, secret: "" });
  // The cause, not its text: the text is made at render, in the language shown now.
  const [error, setError] = useState<Problem | null>(null);
  const [loginId, setLoginId] = useState<number | null>(null);
  const [conflict, setConflict] = useState<Login | null>(null);
  const [focus, setFocus] = useState<"label" | "secret" | null>(null);
  const live = useRef(true); // false once the user left this opening
  const refusedField = error?.refusal !== undefined ? ids[error.field] : null;
  useEffect(() => { if (refusedField) document.getElementById(refusedField)?.focus(); }, [error, refusedField]);

  const list = scopes.data ?? [];
  const scope = draft.scope || (list.length === 1 ? list[0].scope : "");
  // The default sign-in first, whatever the server's order.
  const modes = [...list.find((s) => s.scope === scope)?.modes ?? []].sort((a, b) => +(b === "interactive_oauth") - +(a === "interactive_oauth"));
  const mode: Mode | null = draft.mode && modes.includes(draft.mode) ? draft.mode
    : modes.includes("interactive_oauth") ? "interactive_oauth" : modes[0] ?? null;
  const label = draft.label.trim();
  const secret = draft.secret.trim();
  const modeText: Record<Mode, string> = { interactive_oauth: t("credentials.add.mode.interactive_oauth"), api_key: t("credentials.add.mode.api_key") };
  const problemText = (p: Problem) => p.refusal !== undefined ? errorText(p.refusal, "credentials.add.failed")
    : p.field === "label" ? labelTaken(t, p.takenBy ?? null) : t("credentials.login.error.invalid_secret");
  const errorOf = (field: Field) => (error?.field === field ? problemText(error) : null);
  const labelError = errorOf("label") ?? (draft.label && !label ? null : label && !isLabel(label) ? t("credentials.add.label_invalid") : null);
  const priorityError = errorOf("priority") ?? (!isPriority(draft.priority) ? t("error.CREDENTIAL_PRIORITY_INVALID") : null);
  const secretError = errorOf("secret") ?? (secret && !CODE.test(secret) ? t("credentials.add.secret_invalid") : null);
  const valid = !!scope && mode !== null && isLabel(label) && isPriority(draft.priority) && (mode !== "api_key" || CODE.test(secret));
  const first = focus ?? (list.length > 1 ? "scope" : "label");

  const edit = (patch: Partial<Draft>, field: Field) => {
    setDraft((d) => ({ ...d, ...patch }));
    if (error && (error.field === field || error.field === "form")) setError(null);
  };
  const added = () => notifications.show({ message: t("credentials.add.added", { label }) });
  const end = () => { live.current = false; onClose(); };
  const close = () => {
    if (conflict) added(); // closing the warning keeps both
    leave(loginId);
    end();
  };

  const register = useMutation({
    mutationFn: (body: object) => apiFetch<{ login_id: number }>("/api/admin/credentials", { method: "POST", json: body }),
    // Closed before the answer came: the login would hold the name until it expires.
    onSuccess: (r) => {
      if (live.current) {
        setLoginId(r.login_id);
        setDraft((d) => ({ ...d, secret: "" })); // the key left with the request; a refusal keeps it to send again
      }
      else void apiFetch(`/api/admin/credential-logins/${r.login_id}/cancel`, { method: "POST" }).catch(() => undefined);
    },
    onError: (e) => setError({ field: FIELD_OF[errorCode(e) ?? ""] ?? "form", refusal: e }),
    gcTime: 0, // the request body holds the API key: reset below drops it from the cache at once
    onSettled: () => queueMicrotask(() => register.reset()),
  });
  const submit = () => {
    if (!valid || register.isPending) return;
    setError(null);
    setFocus(null);
    register.mutate({ scope, label, mode, priority: draft.priority, ...(mode === "api_key" ? { secret } : {}) });
  };
  const back = () => {
    const l = loginId === null ? undefined : qc.getQueryData<Login>(loginKey(loginId));
    if (l?.error_code === "label_taken") {
      setError({ field: "label", takenBy: l.credential_id });
      setFocus("label");
    } else setFocus(mode === "api_key" ? "secret" : null);
    setLoginId(null);
  };
  const ended = (l: Login) => {
    if (l.status === "done" && l.conflict_label) setConflict(l);
    else if (l.status === "done") { added(); end(); } else if (l.error_code === "invalid_secret") {
      setError({ field: "secret" });
      setFocus("secret");
      setLoginId(null);
    }
  };
  const disable = useMutation({
    mutationFn: (id: number) => apiFetch(`/api/admin/credentials/${id}/disable`, { method: "POST" }),
    onSuccess: () => {
      notifications.show({ message: t("credentials.disabled", { label }) });
      void qc.invalidateQueries({ queryKey: ["admin-credentials"] });
      end();
    },
  });

  let body: ReactNode;
  if (conflict) body = (
    <>
      <Alert color="yellow" icon={<TriangleAlert size={16} />}>{t("credentials.add.conflict", { conflict_label: conflict.conflict_label ?? "" })}</Alert>
      {disable.error && <Text c="red" role="alert">{errorText(disable.error, "credentials.action_failed")}</Text>}
      <Group justify="flex-end">
        {canEdit && conflict.credential_id !== null && (
          <Button variant="danger" disabled={disable.isPending} onClick={() => conflict.credential_id !== null && disable.mutate(conflict.credential_id)}>
            {t("credentials.add.disable_new")}
          </Button>
        )}
        {/* eslint-disable-next-line jsx-a11y/no-autofocus -- the step changed under the user's focus; the safe choice takes it */}
        <Button variant="primary" autoFocus onClick={() => { added(); end(); }}>{t("credentials.add.keep_both")}</Button>
      </Group>
    </>
  );
  else if (loginId !== null) body = <LoginSteps loginId={loginId} startError={null} onRetry={back} onDone={ended} saving={mode === "api_key"} />;
  else if (scopes.isPending) body = <LoadingState />;
  else if (scopes.error) body = <ErrorState message={errorText(scopes.error, "credentials.add.scopes_failed")} onRetry={() => void scopes.refetch()} />;
  else if (!list.length) body = <EmptyState title={t("credentials.add.no_scopes")} />;
  else body = (
    <form className="ag-stack" noValidate onSubmit={(e) => { e.preventDefault(); submit(); }}>
      {/* eslint-disable-next-line jsx-a11y/no-autofocus -- the first field of a dialog the user just opened */}
      <Select autoFocus={first === "scope"} data-autofocus={first === "scope" || undefined} label={t("credentials.column.scope")}
        placeholder={t("credentials.add.scope_placeholder")} data={list.map((s) => ({ value: s.scope, label: s.scope }))} value={scope || null}
        onChange={(v) => v !== null && edit({ scope: v }, "form")} allowDeselect={false} aria-required />
      {mode !== null && (modes.length > 1 ? (
        <Input.Wrapper label={t("credentials.add.type")} labelElement="div" labelProps={{ id: typeId }}>
          <SegmentedControl aria-labelledby={typeId} fullWidth data={modes.map((m) => ({ value: m, label: modeText[m] }))} value={mode}
            onChange={(v) => edit({ mode: v as Mode }, "form")} />
        </Input.Wrapper>
      ) : (
        <Input.Wrapper label={t("credentials.add.type")} labelElement="div"><Text size="sm">{modeText[mode]}</Text></Input.Wrapper>
      ))}
      {/* eslint-disable-next-line jsx-a11y/no-autofocus -- the field the user is sent back to fix, or the first one to fill */}
      <TextField id={ids.label} autoFocus={first === "label"} data-autofocus={first === "label" || undefined} label={t("credentials.column.label")}
        value={draft.label} maxLength={100} autoComplete="off" aria-required error={labelError}
        onChange={(e) => edit({ label: e.currentTarget.value }, "label")} />
      <NumberInput id={ids.priority} label={t("credentials.column.priority")} description={t("credentials.add.priority_hint")} inputWrapperOrder={ORDER}
        value={draft.priority} min={0} max={1000} allowNegative={false} allowDecimal={false} clampBehavior="none" error={priorityError}
        onChange={(v) => edit({ priority: v }, "priority")} />
      {mode === "api_key" && (
        // eslint-disable-next-line jsx-a11y/no-autofocus -- the key the vendor refused, emptied for a new paste
        <PasswordInput id={ids.secret} autoFocus={first === "secret"} label={t("credentials.add.secret")} value={draft.secret} autoComplete="off" spellCheck={false}
          aria-required error={secretError} onChange={(e) => edit({ secret: e.currentTarget.value }, "secret")} />
      )}
      {errorOf("form") && <Text id={ids.form} tabIndex={-1} c="red" size="sm" role="alert">{errorOf("form")}</Text>}
      <Group justify="flex-end">
        <Button onClick={close}>{t("action.cancel")}</Button>
        <Button type="submit" variant="primary" disabled={!valid || register.isPending}>
          {mode === "api_key" ? t("action.save") : t("credentials.add.continue")}
        </Button>
      </Group>
    </form>
  );
  const signingIn = loginId !== null && !conflict && mode === "interactive_oauth";
  return (
    <Modal opened={opened} onClose={close} centered closeButtonProps={{ "aria-label": t("action.close") }}
      title={signingIn ? t("credentials.add.sign_in_title", { label }) : t("credentials.add.title")}>
      <div className="ag-stack">{body}</div>
    </Modal>
  );
}

/** A number-only action button: the look of `IconAction`, wide enough for "1000", its number flush
 *  with the column header (the padding hangs to the left). The rest props
 *  reach the button, so a Popover.Target can wrap it. `tipOff` hides the tip while the popover is open. */
function NumberAction({ tip, tipOff, ...rest }: Omit<ComponentPropsWithRef<"button">, "color"> & { tip: string; tipOff?: boolean }) {
  return (
    <Tooltip label={tip} withArrow disabled={tipOff}>
      <ActionIcon variant="subtle" color="gray" w="auto" miw={28} px="xs" ml="-xs" fz="sm" {...rest} />
    </Tooltip>
  );
}

/** The priority, changed in place. The row's own keys and clicks never see this cell's (UI-6). */
export function PriorityCell({ c }: { c: Credential }) {
  const t = useT("panel");
  const errorText = useErrorText("panel");
  const qc = useQueryClient();
  const { number } = useFormat();
  const canEdit = useCan("admin.credentials.edit");
  const [opened, setOpened] = useState(false);
  const [value, setValue] = useState<number | string>(c.priority);
  const [invalid, setInvalid] = useState(false);
  const save = useMutation({
    mutationFn: (priority: number) => apiFetch(`/api/admin/credentials/${c.id}/priority`, { method: "POST", json: { priority } }),
    onSuccess: () => {
      setOpened(false);
      void qc.invalidateQueries({ queryKey: ["admin-credentials"] });
    },
  });
  if (!canEdit) return number(c.priority);
  const toggle = (open: boolean) => {
    if (open) { setValue(c.priority); setInvalid(false); save.reset(); }
    setOpened(open);
  };
  const submit = () => {
    if (save.isPending) return; // a second Enter sends no second request
    if (!isPriority(value)) setInvalid(true);
    else if (value === c.priority) setOpened(false);
    else save.mutate(value);
  };
  const stop = (e: SyntheticEvent) => e.stopPropagation();
  const error = invalid ? t("error.CREDENTIAL_PRIORITY_INVALID") : save.error ? errorText(save.error, "credentials.priority.failed") : null;
  return (
    <Popover opened={opened} onChange={toggle} position="bottom-start" withArrow shadow="md" trapFocus returnFocus width={240}>
      <Popover.Target>
        <NumberAction tip={t("credentials.priority.edit")} tipOff={opened} aria-label={t("credentials.priority.change", { label: c.label, priority: number(c.priority) })}
          onClick={(e) => { stop(e); toggle(!opened); }} onKeyDown={stop}>
          {number(c.priority)}
        </NumberAction>
      </Popover.Target>
      <Popover.Dropdown onClick={stop} onKeyDown={stop}>
        <form className="ag-stack" noValidate onSubmit={(e) => { e.preventDefault(); submit(); }}>
          <NumberInput data-autofocus label={t("credentials.column.priority")} description={t("credentials.add.priority_hint")} inputWrapperOrder={ORDER}
            value={value} min={0} max={1000} allowNegative={false} allowDecimal={false} clampBehavior="none" error={error}
            onFocus={(e) => e.currentTarget.select()}
            onChange={(v) => { setValue(v); setInvalid(false); }}
            onKeyDown={(e) => {
              if (e.key === "Enter") { e.preventDefault(); submit(); }
              if (e.key === "Escape") setOpened(false);
            }} />
          <Group justify="flex-end" gap="xs">
            <Button onClick={() => setOpened(false)}>{t("action.cancel")}</Button>
            <Button type="submit" variant="primary" disabled={save.isPending}>{t("action.save")}</Button>
          </Group>
        </form>
      </Popover.Dropdown>
    </Popover>
  );
}
