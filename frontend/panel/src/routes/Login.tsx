import { useState } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { errorCode, getLocale, login } from "@agento/api";
import { AppLink, Button, FormSection, TextField, useDocumentTitle, useLookup, useT } from "@agento/ui";
import { ensureCatalog } from "../catalogStore";
import { safeNext } from "../safeNext";
import { PublicPage, PublicScreen } from "./Public";

export function Login() {
  return <PublicScreen>{(canReset) => <LoginForm canReset={canReset} />}</PublicScreen>;
}

/** `canReset`: this install can mail a reset link, so the page offers it. */
function LoginForm({ canReset }: { canReset: boolean }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [failure, setFailure] = useState<{ code: string | undefined } | null>(null);
  const [busy, setBusy] = useState(false);
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const t = useT("panel");
  const lookup = useLookup();
  useDocumentTitle(t("login.document_title"));

  const submit = async () => {
    setBusy(true);
    setFailure(null);
    try {
      await login(username, password);
      await ensureCatalog(getLocale());
      navigate(safeNext(params.get("next")), { replace: true });
    } catch (e) {
      setFailure({ code: errorCode(e) });
    } finally {
      setBusy(false);
      setPassword("");
    }
  };

  const error = failure && ((failure.code && lookup("panel", `login.error.${failure.code}`)) || t("login.error.generic"));
  return (
    <PublicPage>
      <FormSection title={t("login.title")} onSubmit={submit} error={error}>
        <TextField label={t("login.username")} name="username" autoComplete="username" required value={username}
          onChange={(e) => setUsername(e.target.value)} />
        <TextField label={t("login.password")} name="password" type="password" autoComplete="current-password" required
          value={password} onChange={(e) => setPassword(e.target.value)} />
        <div className="ag-row">
          <Button type="submit" variant="primary" disabled={busy}>{t("login.submit")}</Button>
          {canReset && <AppLink to="/reset" fz="sm">{t("login.forgot")}</AppLink>}
        </div>
      </FormSection>
    </PublicPage>
  );
}
