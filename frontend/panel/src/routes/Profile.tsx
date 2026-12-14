// The profile page: the panel language and the password of the signed-in account. The language
// form is the one the profile dialog had; its save state lives in `catalogStore`, so it survives
// a visit to another screen.
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { Alert } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { apiFetch, errorCode, useErrorText, useMutation, useQuery, useSession, useSessionLocale } from "@agento/api";
import { Button, Card, FormSection, PageHeader, SelectField, TextField, translate, useLocale, useT } from "@agento/ui";
import { forgetFailedSwitch, getCatalog, getLanguageSwitch, subscribeCatalog, switchLanguage } from "../catalogStore";

const savedTextInNewLanguage = (language: string) =>
  translate(getCatalog(), "panel", "profile.language.saved", { language });

function LanguageCard() {
  const user = useSession();
  const locale = useSessionLocale();
  const t = useT("panel");
  const shown = useLocale();
  const errorText = useErrorText("panel");
  const [picked, setPicked] = useState<string | null>(null);
  const { pending, failed } = useSyncExternalStore(subscribeCatalog, getLanguageSwitch, getLanguageSwitch);
  // A failure is shown once: leaving the page forgets it, as closing the dialog did.
  useEffect(() => forgetFailedSwitch, []);
  if (!user || !locale) return null;

  const nameOf = (tag: string) => locale.available.find((l) => l.tag === tag)?.name ?? tag;
  const stored = user.ui_locale;
  const storedIsMissing = stored !== null && !locale.available.some((l) => l.tag === stored);
  const saving = pending !== null;
  const choice = pending ?? picked ?? failed?.tag ?? locale.effective;
  // No stored language: the language in use is the default, so a choice equal to it changes nothing.
  const nothingToSave = choice === shown && choice === (stored ?? locale.effective);

  const save = async () => {
    if (!await switchLanguage(choice)) return;
    setPicked(null);
    notifications.show({ message: savedTextInNewLanguage(nameOf(choice)) });
  };

  return (
    <Card>
      <div className="ag-stack">
        {storedIsMissing && (
          <Alert color="yellow" title={t("profile.language.unavailable_title")}>
            {t("profile.language.unavailable", { stored, active: nameOf(locale.effective) })}
          </Alert>
        )}
        <FormSection title={t("profile.language.section")} onSubmit={() => void save()}
          error={failed ? errorText(failed.error, "profile.language.save_failed") : null}>
          {/* The hidden label leaves no label line: the same space keeps the title-to-field gap of the password card. */}
          <div style={{ paddingTop: 7 }}>
            <SelectField label={t("profile.language.label")} hideLabel name="ui_locale" hint={t("profile.language.hint")}
              options={locale.available.map((l) => ({ value: l.tag, label: l.name }))} value={choice} onChange={setPicked}
              disabled={saving} />
          </div>
          {saving && <p className="ag-muted" role="status">{t("profile.language.saving", { language: nameOf(choice) })}</p>}
          <div className="ag-row">
            <Button type="submit" variant="primary" disabled={saving || nothingToSave}>{t("profile.language.save")}</Button>
          </div>
        </FormSection>
      </div>
    </Card>
  );
}

const CURRENT_ID = "profile-current-password";

function PasswordCard() {
  const t = useT("panel");
  const errorText = useErrorText();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [mismatch, setMismatch] = useState(false);
  const checked = useRef<{ current_password: string; new_password: string } | null>(null);
  // A change the user left before it was sent is dropped, not sent later.
  useEffect(() => () => { checked.current = null; }, []);
  const change = useMutation({
    // The body is the values checked at submit (a change paused offline never sends a later edit). It
    // goes in a ref, not in mutate(): the mutation cache keeps its variables, and they hold passwords.
    mutationFn: () => {
      const body = checked.current;
      checked.current = null;
      // Left the form before the request went out (paused offline): send nothing, ever.
      if (!body) throw new Error("not sent");
      return apiFetch("/api/profile/password", { method: "POST", json: body });
    },
    onSuccess: () => notifications.show({ message: t("profile.password.changed") }),
    // A password never stays in a field after a try; after a wrong current password the new ones
    // stay, so the user fixes one field.
    onSettled: (_data, error) => {
      setCurrent("");
      if (errorCode(error) !== "PASSWORD_WRONG") { setNext(""); setAgain(""); }
    },
  });

  const submit = () => {
    setMismatch(next !== again);
    if (next !== again) return;
    checked.current = { current_password: current, new_password: next };
    change.mutate();
  };
  // A wrong current password belongs to its field: the error sits there and the field has focus.
  const wrong = errorCode(change.error) === "PASSWORD_WRONG";
  useEffect(() => { if (wrong) document.getElementById(CURRENT_ID)?.focus(); }, [wrong, change.submittedAt]);
  const error = change.error && !wrong ? errorText(change.error, "profile.password.failed") : null;

  return (
    <Card>
      <FormSection title={t("profile.password.section")} onSubmit={submit} error={error}>
        <TextField label={t("profile.password.current")} id={CURRENT_ID} name="current-password" type="password" autoComplete="current-password"
          required error={wrong && change.error ? errorText(change.error, "profile.password.failed") : null} value={current} onChange={(e) => setCurrent(e.target.value)} />
        <TextField label={t("profile.password.new")} name="new-password" type="password" autoComplete="new-password"
          required hint={t("profile.password.hint")} value={next} onChange={(e) => setNext(e.target.value)} />
        <TextField label={t("profile.password.confirm")} name="new-password-again" type="password" autoComplete="new-password"
          required error={mismatch ? t("profile.password.mismatch") : null} value={again} onChange={(e) => setAgain(e.target.value)} />
        <div className="ag-row">
          <Button type="submit" variant="primary" disabled={change.isPending}>{t("profile.password.save")}</Button>
        </div>
      </FormSection>
    </Card>
  );
}

/** The caller's channel mappings, read only: an admin sets them on the Edit user page. Key and source
 * only; a label would come from a job the caller may not reach. */
function ChannelsCard() {
  const t = useT("panel");
  const list = useQuery({
    queryKey: ["profile", "identities"], refetchInterval: 60_000,
    queryFn: () => apiFetch<{ id: number; requester_key: string; source: string }[]>("/api/profile/identities"),
  });
  if (!list.data?.length) return null;
  return (
    <Card>
      {/* The same header as the form cards above, with no form: there is nothing to save here. */}
      <fieldset className="ag-stack">
        <legend className="ag-section-header">{t("profile.channels.section")}</legend>
        <p className="ag-muted" style={{ margin: 0 }}>{t("profile.channels.hint")}</p>
        <ul style={{ margin: 0, paddingLeft: "1.2em" }}>
          {list.data.map((i) => <li key={i.id}><code>{i.requester_key}</code> <span className="ag-muted">({i.source})</span></li>)}
        </ul>
      </fieldset>
    </Card>
  );
}

export function Profile() {
  const t = useT("panel");
  return (
    <div className="ag-stack" style={{ maxWidth: 560 }}>
      <PageHeader title={t("profile.title")} description={t("profile.description")} />
      <LanguageCard />
      <PasswordCard />
      <ChannelsCard />
    </div>
  );
}
