// Add or change a connector (AG-10). A secret is write-only: the token and the secret header values
// are never read back; the form shows the NAMES that are set. New credentials replace every old one.
// The page has the shape of the schedule form: a reading column, sections that open, one compact button.
import { useEffect, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router";
import { apiFetch, errorCode, useErrorText, useMutation, useQueryClient } from "@agento/api";
import {
  Button, FieldRow, LoadingState, notify, PageColumn, PageHeader, Section, Sections, SelectField, SwitchField, TextField, useDocumentTitle, useT,
} from "@agento/ui";
import { BASE, useConnector, syncMissed, toolsPath, useExplain, useStatusText, type ActionResult, type Connector } from "./api";
import { ConnectDialog, type Outcome } from "./ConnectDialog";

interface Row { name: string; value: string; secret: boolean }
/** A request this long opens the connect dialog; a quicker one is a refusal that shows at its field. */
const SLOW_MS = 300;
const blank = (secret = false): Row => ({ name: "", value: "", secret });

type Field = "identifier" | "name" | "url" | "auth" | "token" | "headers";
/** The field a refusal code is about, and the section that holds each field. */
const FIELD_OF: Record<string, Field> = {
  CONNECTOR_BAD_IDENTIFIER: "identifier", CONNECTOR_EXISTS: "identifier", CONNECTOR_NAME_CONFLICT: "identifier",
  CONNECTOR_BAD_NAME: "name", CONNECTOR_BAD_URL: "url", CONNECTOR_URL_CREDENTIALS: "url",
  CONNECTOR_BAD_AUTH: "auth", CONNECTOR_BAD_TOKEN: "token",
  CONNECTOR_BAD_HEADER: "headers", CONNECTOR_DUPLICATE_HEADER: "headers", CONNECTOR_RESERVED_HEADER: "headers",
};
const SECTION_OF: Record<Field, string> = {
  name: "server", url: "server", auth: "access", token: "access", headers: "headers", identifier: "advanced",
};

/** The identifier a name suggests: 2 to 16 lowercase letters, digits or _, starting with a letter. */
const slug = (name: string) => name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^[^a-z]+/, "").slice(0, 16).replace(/_+$/, "");
const hostOf = (url: string) => { try { return new URL(url).host; } catch { return ""; } };

export default function ConnectorForm() {
  const { id } = useParams();
  const connectorId = id === "new" ? null : Number(id);
  const t = useT("mcp_gateway");
  useDocumentTitle(t("list.title"));
  const loaded = useConnector(connectorId);
  if (connectorId !== null && !loaded.data) return <LoadingState />;
  return <Form existing={loaded.data ?? null} />;
}

function Form({ existing }: { existing: Connector | null }) {
  const t = useT("mcp_gateway");
  const errorText = useErrorText("mcp_gateway");
  const explain = useExplain();
  const statusText = useStatusText();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [typedIdentifier, setTypedIdentifier] = useState<string | null>(null);
  const [name, setName] = useState(existing?.name ?? "");
  // The identifier follows the name until the user types one: nobody should invent a code first.
  const identifier = typedIdentifier ?? slug(name);
  const [url, setUrl] = useState(existing?.url ?? "");
  const [auth, setAuth] = useState<Connector["auth_type"]>(existing?.auth_type ?? "none");
  const [token, setToken] = useState("");
  const [rows, setRows] = useState<Row[]>(Object.entries(existing?.public_headers ?? {}).map(([n, v]) => ({ name: n, value: v, secret: false })));
  const [replace, setReplace] = useState(existing === null);
  const [failure, setFailure] = useState<{ field: Field | null; error: unknown } | null>(null);
  const [open, setOpen] = useState(["server", "access", ...(rows.length > 0 ? ["headers"] : [])]);
  // The code of a failed sync. A create whose first sync failed opens the SAVED record with this code in the
  // route state, so a second save is an update and never a second create.
  const [note, setNote] = useState<string | null>((useLocation().state as { note?: string } | null)?.note ?? null);
  // How the last connect ended, shown in the dialog. A request that takes long opens the dialog; a refusal
  // that is quick goes to its field and never flashes one (UI-11).
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const [slowFor, setSlowFor] = useState<number | null>(null);

  const fail = (error: unknown) => {
    const field = FIELD_OF[errorCode(error) ?? ""] ?? null;
    setFailure({ field, error });
    // A refusal names a field: open its section, or the error would hide in a closed one.
    if (field && !open.includes(SECTION_OF[field])) setOpen([...open, SECTION_OF[field]]);
  };
  const errorOf = (field: Field) => (failure?.field === field ? errorText(failure.error, "error.generic") : null);

  const set = (i: number, change: Partial<Row>) => setRows(rows.map((r, j) => (j === i ? { ...r, ...change } : r)));
  const wire = (r: Row) => ({ name: r.name, value: r.value, ...(r.secret ? { secret: true } : {}) });
  const publicRows = rows.filter((r) => !r.secret && r.name !== "");
  const secretRows = rows.filter((r) => r.secret && r.name !== "");
  // A secret flag exists for "Secret headers" only: the server refuses one under any other type.
  const pickAuth = (v: Connector["auth_type"]) => {
    setAuth(v);
    setRows(v === "headers" ? (rows.length > 0 ? rows : [blank(true)]) : rows.map((r) => ({ ...r, secret: false })));
    if (v === "headers" && !open.includes("headers")) setOpen([...open, "headers"]);
  };

  const save = useMutation({
    mutationFn: async () => {
      const secrets = { ...(auth === "bearer" ? { bearer_token: token } : {}), headers: secretRows.map(wire) };
      if (existing === null) {
        return apiFetch<{ connector: Connector; result: ActionResult | null }>(BASE, { method: "POST", json: {
          identifier, name, url, auth_type: auth, headers: [...publicRows, ...secretRows].map(wire),
          ...(auth === "bearer" ? { bearer_token: token } : {}),
        } });
      }
      let out = await apiFetch<{ connector: Connector; result: ActionResult | null }>(`${BASE}/${existing.id}`, {
        method: "PATCH", json: { name, url, auth_type: auth, headers: publicRows.map(wire) } });
      if (replace) out = await apiFetch(`${BASE}/${existing.id}/secrets`, { method: "PUT", json: secrets });
      return out;
    },
    onSuccess: (out) => {
      setFailure(null);
      if (out.result === null) { notify(t("form.saved")); void navigate("/connectors"); } // nothing to connect again
      else setOutcome(outcomeOf(out));
    },
    onError: fail,
    onSettled: () => qc.invalidateQueries({ queryKey: ["mcp_gateway"] }),
  });

  const retry = useMutation({
    mutationFn: () => apiFetch<{ connector: Connector; result: ActionResult | null }>(`${BASE}/${existing?.id}/sync`, { method: "POST", json: {} }),
    onSuccess: (out) => { setFailure(null); setOutcome(outcomeOf(out)); },
    onError: fail,
    onSettled: () => qc.invalidateQueries({ queryKey: ["mcp_gateway"] }),
  });

  const outcomeOf = (out: { connector: Connector; result: ActionResult | null }): Outcome =>
    out.result && !out.result.ok ? { kind: "failed", connector: out.connector, code: out.result.code ?? "connector_unavailable" }
      : { kind: "done", connector: out.connector };
  const running = save.isPending || retry.isPending;
  // The run that took longer than SLOW_MS: `submittedAt` tells one run from the next.
  const run = Math.max(save.submittedAt, retry.submittedAt);
  useEffect(() => {
    if (!running) return;
    const timer = setTimeout(() => setSlowFor(run), SLOW_MS);
    return () => clearTimeout(timer);
  }, [running, run]);
  // Closing a finished dialog: a connected one goes back to the list; a failed one leaves the saved record
  // open, so a second save is an update and never a second create.
  const leave = () => {
    const done = outcome;
    setOutcome(null);
    if (done?.kind === "done") void navigate("/connectors");
    else if (done && existing === null) void navigate(`/connectors/${done.connector.id}`, { state: { note: done.code } });
    else if (done) setNote(done.code);
  };

  const authOptions = [{ value: "none", label: t("form.auth.none") }, { value: "bearer", label: t("form.auth.bearer") }, { value: "headers", label: t("form.auth.headers") }];
  const authLabel = authOptions.find((o) => o.value === auth)?.label;
  const message = failure && !failure.field ? errorText(failure.error, "error.generic") : note && t("note.failed", { name, code: explain(note) });

  return (
    <PageColumn>
      <PageHeader title={existing ? t("form.edit", { name: existing.name }) : t("form.new")}
        description={existing ? t("form.description_edit") : t("form.description")} />
      {existing !== null && (
        <p className="ag-muted">{t("form.state", { status: statusText(existing.status), tools: existing.tool_count, review: existing.review_count,
          enabled: existing.enabled ? t("form.state.on") : t("form.state.off") })}
          {syncMissed(existing) && <span className="ag-field__error"> {t("list.sync_missed")}</span>}</p>
      )}
      <form className="ag-stack" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <Sections value={open} onChange={setOpen}>
          <Section value="server" title={t("form.server.title")} description={t("form.server.description")} summary={hostOf(url) || name || undefined}>
            <TextField label={t("form.name.label")} maxLength={100} value={name} error={errorOf("name")} onChange={(e) => setName(e.target.value)} />
            <TextField label={t("form.url.label")} placeholder={t("form.url.placeholder")} value={url} error={errorOf("url")}
              hint={existing ? t("form.url.hint_edit") : t("form.url.hint")} onChange={(e) => setUrl(e.target.value)} />
          </Section>
          <Section value="access" title={t("form.access.title")} description={t("form.access.description")} summary={authLabel}>
            <SelectField label={t("form.auth.label")} value={auth} error={errorOf("auth")} onChange={(v) => pickAuth(v as Connector["auth_type"])}
              options={authOptions} />
            {existing !== null && existing.secret_header_names.length > 0 && (
              <p className="ag-muted">{t("form.secret_set", { names: existing.secret_header_names.join(", ") })}</p>
            )}
            {existing !== null && auth !== "none" && (
              <SwitchField label={t("form.replace_secrets")} checked={replace} onChange={() => setReplace(!replace)} />
            )}
            {auth === "bearer" && replace && (
              <TextField type="password" autoComplete="off" label={t("form.token.label")} hint={t("form.token.hint")} value={token}
                error={errorOf("token")} onChange={(e) => setToken(e.target.value)} />
            )}
          </Section>
          <Section value="headers" title={t("form.headers.title")} description={t("form.headers.description")}
            summary={rows.length > 0 ? t("form.headers.count", { count: rows.length }) : t("form.headers.none")}>
            {rows.map((r, i) => (
              <FieldRow key={i} align="end">
                <TextField label={t("form.headers.name")} value={r.name} onChange={(e) => set(i, { name: e.target.value })} />
                <TextField label={t("form.headers.value")} type={r.secret ? "password" : "text"} autoComplete="off" value={r.value}
                  onChange={(e) => set(i, { value: e.target.value })} />
                {auth === "headers" && <SwitchField label={t("form.headers.secret")} checked={r.secret} onChange={() => set(i, { secret: !r.secret })} />}
                <Button variant="subtle" onClick={() => setRows(rows.filter((_, j) => j !== i))}>{t("form.headers.remove")}</Button>
              </FieldRow>
            ))}
            {errorOf("headers") && <p className="ag-field__error" role="alert">{errorOf("headers")}</p>}
            <div><Button variant="default" onClick={() => setRows([...rows, blank(auth === "headers")])}>{t("form.headers.add")}</Button></div>
          </Section>
          {existing === null && (
            <Section value="advanced" title={t("form.advanced.title")} description={t("form.advanced.description")} summary={identifier || undefined}>
              <TextField label={t("form.identifier.label")} hint={t("form.identifier.hint")} maxLength={16} value={identifier}
                error={errorOf("identifier")} onChange={(e) => setTypedIdentifier(e.target.value)} />
            </Section>
          )}
        </Sections>
        {message && <p className="ag-field__error" role="alert">{message}</p>}
        <div className="ag-row">
          <Button variant="primary" type="submit" disabled={running}>{existing ? t("form.save") : t("form.create")}</Button>
          {existing !== null && (note !== null || existing.status === "error") && (
            <Button variant="default" disabled={running} onClick={() => retry.mutate()}>{t("form.retry_sync")}</Button>
          )}
        </div>
      </form>
      <ConnectDialog opened={outcome !== null || (running && slowFor === run)} host={hostOf(url)} name={name} outcome={outcome}
        onClose={leave} onChoose={() => void navigate(toolsPath(outcome?.connector ?? { identifier }))} />
    </PageColumn>
  );
}
