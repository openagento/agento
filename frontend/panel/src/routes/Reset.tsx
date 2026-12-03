// `/reset`: ask for a reset link, or, with the token of the mailed link in the fragment, choose a
// new password. The router loader (`takeFragmentToken`) already moved the token out of the address.
import { useEffect, useRef, useState } from "react";
import { useLoaderData } from "react-router";
import { confirmPasswordReset, requestPasswordReset } from "@agento/api";
import { useNewFragmentToken } from "../fragmentToken";
import { Button, FormSection, TextField, useDocumentTitle, useT } from "@agento/ui";
import { BackToSignIn, Notice, PublicPage, PublicScreen, SetPasswordForm, useRefusalText } from "./Public";

type Step = "request" | "sent" | "form" | "done" | "invalid";

function RequestForm({ onSent }: { onSent: () => void }) {
  const t = useT("panel");
  const refusal = useRefusalText();
  const [username, setUsername] = useState("");
  const [failure, setFailure] = useState<{ error: unknown } | null>(null);
  const [busy, setBusy] = useState(false);
  // A new link replaces this form; a late answer of this request must not replace the new form.
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const submit = async () => {
    setBusy(true);
    setFailure(null);
    try {
      await requestPasswordReset(username.trim().toLowerCase());
      if (alive.current) onSent();
    } catch (e) {
      if (alive.current) setFailure({ error: e });
    } finally {
      setBusy(false);
    }
  };
  return (
    <PublicPage>
      <FormSection title={t("login.reset.title")} onSubmit={() => void submit()} error={failure && refusal(failure.error)}>
        <p className="ag-muted">{t("login.reset.intro")}</p>
        <TextField label={t("login.email")} name="username" autoComplete="username" inputMode="email" required value={username}
          onChange={(e) => setUsername(e.target.value)} />
        <div className="ag-row">
          <Button type="submit" variant="primary" disabled={busy}>{t("login.reset.submit")}</Button>
          <BackToSignIn />
        </div>
      </FormSection>
    </PublicPage>
  );
}

function ResetScreen({ canReset, first }: { canReset: boolean; first: string }) {
  const t = useT("panel");
  const [token, setToken] = useState(first);
  const [step, setStep] = useState<Step>(first ? "form" : "request");
  useDocumentTitle(t("login.reset.document_title"));

  if (step === "done") {
    return <Notice title={t("login.reset.done_title")} text={t("login.reset.done")} action={<BackToSignIn />} />;
  }
  if (step === "sent") return <Notice title={t("login.reset.sent_title")} text={t("login.reset.sent")} action={<BackToSignIn />} />;
  if (step === "invalid") {
    return <Notice alert title={t("login.link_invalid.title")} text={t("login.reset.link_invalid")} action={
      <span className="ag-row" style={{ justifyContent: "center" }}>
        {canReset && <Button variant="primary" onClick={() => { setToken(""); setStep("request"); }}>{t("login.reset.new_link")}</Button>}
        <BackToSignIn />
      </span>} />;
  }
  if (step === "form") {
    return <SetPasswordForm key={token} title={t("login.reset.new_title")} submitLabel={t("login.reset.save")}
      send={(password, signal) => confirmPasswordReset(token, password, signal)}
      onDone={() => { setToken(""); setStep("done"); }}
      onInvalid={() => { setToken(""); setStep("invalid"); }} />;
  }
  if (!canReset) return <Notice title={t("login.reset.title")} text={t("login.reset.unavailable")} action={<BackToSignIn />} />;
  return <RequestForm onSent={() => setStep("sent")} />;
}

/** The link state lives here, above the screen that waits for its texts: a replacement link that
 *  comes while they load is taken at once (the address is cleared) and starts a new screen. */
export function Reset() {
  const [link, setLink] = useState({ token: (useLoaderData() as { token: string }).token, id: 0 });
  useNewFragmentToken((token) => setLink((l) => ({ token, id: l.id + 1 })));
  return <PublicScreen>{(canReset) => <ResetScreen key={link.id} canReset={canReset} first={link.token} />}</PublicScreen>;
}
