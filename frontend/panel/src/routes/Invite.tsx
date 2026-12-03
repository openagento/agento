// `/invite`: the mailed link carries the token in the fragment. The user chooses a password and
// is signed in. A link with no token, or a token the server refuses, shows "not valid".
import { useState } from "react";
import { useLoaderData, useNavigate } from "react-router";
import { acceptInvitation, getLocale } from "@agento/api";
import { useDocumentTitle, useT } from "@agento/ui";
import { useNewFragmentToken } from "../fragmentToken";
import { ensureCatalog } from "../catalogStore";
import { BackToSignIn, Notice, PublicScreen, SetPasswordForm } from "./Public";

function InviteScreen({ first }: { first: string }) {
  const t = useT("panel");
  const navigate = useNavigate();
  const [token, setToken] = useState(first);
  useDocumentTitle(t("login.invite.document_title"));

  if (!token) {
    return <Notice alert title={t("login.link_invalid.title")} text={t("login.invite.link_invalid")} action={<BackToSignIn />} />;
  }
  return (
    <SetPasswordForm key={token} title={t("login.invite.title")} intro={t("login.invite.intro")} submitLabel={t("login.invite.submit")}
      send={async (password, signal) => {
        await acceptInvitation(token, password, signal);
        await ensureCatalog(getLocale());
        if (!signal.aborted) navigate("/", { replace: true });
      }}
      onInvalid={() => setToken("")} />
  );
}

/** The link state lives here, above the screen that waits for its texts (see `Reset`). */
export function Invite() {
  const [link, setLink] = useState({ token: (useLoaderData() as { token: string }).token, id: 0 });
  useNewFragmentToken((token) => setLink((l) => ({ token, id: l.id + 1 })));
  return <PublicScreen>{() => <InviteScreen key={link.id} first={link.token} />}</PublicScreen>;
}
