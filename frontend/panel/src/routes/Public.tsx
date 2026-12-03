// Pages that need no session: sign-in, password reset and invitation. They share the texts that
// `GET /api/panel/bootstrap` serves (the `login.*` keys) and read nothing from the session.
import { useEffect, useRef, useState, type ReactNode } from "react";
import { errorCode, errorParams, fetchBootstrap } from "@agento/api";
import { Paper, Text } from "@mantine/core";
import { AppLink, Button, EmptyState, FormSection, I18nProvider, TextField, useLookup, useT, type Catalog } from "@agento/ui";
import { BUNDLED_ENGLISH, withDeadline } from "../catalogStore";
import { useScreenLanguage } from "../I18n";
import css from "./Public.module.css";

interface Bootstrap { catalog: Catalog; canReset: boolean }

/** The public texts, once they are settled: the instance language, or the bundled English when
 *  the read fails or takes too long. They belong to these screens only: the store of the
 *  session's catalog never gets them, so a signed-in user who opens one and goes back finds the
 *  account's language as it was. A failed read means `canReset` false (fail closed). */
function useBootstrap(): Bootstrap | null {
  const [boot, setBoot] = useState<Bootstrap | null>(null);
  useEffect(() => {
    let current = true;
    withDeadline(fetchBootstrap)
      .then((served): Bootstrap => ({
        catalog: { locale: served.locale, messages: served.messages, fallback: served.fallback ?? {} },
        canReset: served.can_reset === true,
      }))
      .catch((): Bootstrap => ({ catalog: BUNDLED_ENGLISH, canReset: false }))
      .then((texts) => { if (current) setBoot(texts); });
    return () => { current = false; };
  }, []);
  useScreenLanguage(boot?.catalog.locale ?? null);
  return boot;
}

/** The screen waits for its texts, so it never shows two languages. */
export function PublicScreen({ children }: { children: (canReset: boolean) => ReactNode }) {
  const boot = useBootstrap();
  if (!boot) return <main className="ag-page" aria-busy />;
  const { catalog, canReset } = boot;
  return <I18nProvider locale={catalog.locale} messages={catalog.messages} fallback={catalog.fallback}>{children(canReset)}</I18nProvider>;
}

/** The product name is a name, not a text to translate. */
const PRODUCT = "Agento";

export function PublicPage({ children }: { children: ReactNode }) {
  // A card in the middle, with the product name above it. Login, reset and invitation look alike.
  return (
    <main style={{ minHeight: "100dvh", display: "grid", placeItems: "start center", alignContent: "start", padding: "max(16px, 12vh) 16px 16px" }}>
      <div style={{ width: "100%", maxWidth: 400 }}>
        <Text ta="center" fw={700} fz={24} mb="md">{PRODUCT}</Text>
        <Paper withBorder shadow="sm" p="xl" radius="lg" className={css.card}>{children}</Paper>
      </div>
    </main>
  );
}

export function BackToSignIn() {
  const t = useT("panel");
  return <AppLink to="/login" fz="sm">{t("login.back")}</AppLink>;
}

/** A finished or refused state with no form: a neutral confirmation, or a link that is not valid. */
export function Notice({ title, text, action, alert = false }: { title: string; text: string; action?: ReactNode; alert?: boolean }) {
  return (
    <PublicPage>
      <div role={alert ? "alert" : "status"}>
        <EmptyState title={title} action={action && <div style={{ marginTop: 16 }}>{action}</div>}><span style={{ fontSize: "var(--mantine-font-size-sm)" }}>{text}</span></EmptyState>
      </div>
    </PublicPage>
  );
}

/** The text of a refusal before any session exists: `login.error.<CODE>`, else the generic one. */
export function useRefusalText(): (e: unknown) => string {
  const lookup = useLookup();
  const t = useT("panel");
  return (e) => {
    const code = errorCode(e);
    return (code && lookup("panel", `login.error.${code}`, errorParams(e))) || t("login.request_failed");
  };
}

/** Two password fields and one submit. `send` gets the password; a refusal with the code
 *  `TOKEN_INVALID` calls `onInvalid` (the link is dead, so the form has no use), any other one
 *  shows its text. The fields are cleared after every try. */
/** The parent gives the form `key={token}`: a new link makes a new form (empty fields). The signal of
 *  a submit is aborted when the form goes away, so a late answer for an old link does nothing. */
export function SetPasswordForm({ title, intro, submitLabel, send, onDone, onInvalid }: {
  title: string; intro?: string; submitLabel: string; send: (password: string, signal: AbortSignal) => Promise<void>;
  onDone?: () => void; onInvalid: () => void;
}) {
  const t = useT("panel");
  const refusal = useRefusalText();
  const [password, setPassword] = useState("");
  const [again, setAgain] = useState("");
  // The failure, not its text: the text is made at render, in the language shown now.
  const [failure, setFailure] = useState<{ error?: unknown } | null>(null);
  const [busy, setBusy] = useState(false);

  const attempt = useRef<AbortController | null>(null);
  useEffect(() => () => attempt.current?.abort(), []);

  const submit = async () => {
    if (password !== again) { setFailure({}); return; }
    setBusy(true);
    setFailure(null);
    attempt.current?.abort();
    const mine = (attempt.current = new AbortController());
    try {
      await send(password, mine.signal);
      if (!mine.signal.aborted) onDone?.();
    } catch (e) {
      if (mine.signal.aborted) return;
      if (errorCode(e) === "TOKEN_INVALID") onInvalid();
      else { setFailure({ error: e }); setPassword(""); setAgain(""); }
    } finally {
      setBusy(false);
    }
  };

  return (
    <PublicPage>
      <FormSection title={title} onSubmit={() => void submit()}
        error={failure && "error" in failure ? refusal(failure.error) : null}>
        {intro && <p className="ag-muted">{intro}</p>}
        <TextField label={t("login.password_new")} name="new-password" type="password" autoComplete="new-password" required
          value={password} onChange={(e) => setPassword(e.target.value)} />
        <TextField label={t("login.password_again")} name="new-password-again" type="password" autoComplete="new-password" required
          value={again} onChange={(e) => setAgain(e.target.value)}
          error={failure && !("error" in failure) ? t("login.password_mismatch") : undefined} />
        <div className="ag-row">
          <Button type="submit" variant="primary" disabled={busy}>{submitLabel}</Button>
        </div>
      </FormSection>
    </PublicPage>
  );
}
