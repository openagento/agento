// What the user sees while a connector connects, and how it ends. It has the shape of the credential
// login dialog: a busy line, then the drawn tick or the reason (RULES.md UI-9, UI-10). The cause is kept
// as a code; the text is made at render, in the language shown now.
import { BusyLine, Button, SuccessMark, TaskDialog, useT } from "@agento/ui";
import { useExplain, type Connector } from "./api";

export type Outcome = { kind: "done"; connector: Connector } | { kind: "failed"; connector: Connector; code: string };

/** `outcome` null: the job runs. Closing a finished dialog is the user's choice; a running one cannot be closed. */
export function ConnectDialog({ opened, host, name, outcome, onClose, onChoose }: {
  opened: boolean; host: string; name: string; outcome: Outcome | null; onClose: () => void; onChoose: () => void;
}) {
  const t = useT("mcp_gateway");
  const explain = useExplain();
  let body;
  if (outcome === null) body = <BusyLine text={t("connect.busy", { host })} />;
  else if (outcome.kind === "failed") {
    body = (
      <>
        <p>{t("connect.failed")}</p>
        <p className="ag-field__error" role="alert">{explain(outcome.code)}</p>
        <p className="ag-muted">{t("connect.failed.hint")}</p>
        <div className="ag-row"><Button variant="primary" onClick={onClose}>{t("connect.edit")}</Button></div>
      </>
    );
  } else {
    const { connector } = outcome;
    body = (
      <>
        <SuccessMark>
          <p>{t("connect.done", { count: connector.tool_count })}</p>
          {connector.enabled && <p className="ag-muted">{t("connect.done.on")}</p>}
          {connector.last_error && <p className="ag-muted">{t("list.skipped")}</p>}
        </SuccessMark>
        <div className="ag-row">
          <Button onClick={onClose}>{t("connect.close")}</Button>
          {connector.tool_count > 0 && <Button variant="primary" onClick={onChoose}>{t("connect.choose")}</Button>}
        </div>
      </>
    );
  }
  return <TaskDialog opened={opened} title={outcome?.connector.name ?? name} onClose={onClose} locked={outcome === null}>{body}</TaskDialog>;
}
