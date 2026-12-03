import { useEffect } from "react";

/** Router loader of the mailed-link pages (`/reset#<token>`, `/invite#<token>`). It runs once,
 *  before the page shows: it reads the token into memory and clears the fragment from the address
 *  (SEC-10 exception, DECISIONS.md), so the token is not in the bar, the history entry or a
 *  bookmark. The token then goes only in a POST body. An empty token means "no token". */
export function takeFragmentToken(): { token: string } {
  const token = window.location.hash.slice(1);
  if (token) window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
  return { token };
}

/** A mailed link opened in a tab that is already on the page changes only the fragment. The
 *  browser fires `hashchange` and the router runs no loader, so this hook takes the new token the
 *  same way (and clears the address). `onToken` gets a non-empty token only. */
export function useNewFragmentToken(onToken: (token: string) => void): void {
  useEffect(() => {
    const onChange = () => {
      const { token } = takeFragmentToken();
      if (token) onToken(token);
    };
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, [onToken]);
}
