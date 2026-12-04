// The three parts of a dialog that does one job and tells how it ended: a Modal that cannot be left
// while the job runs, a busy line, and the success mark. Credentials (login) and Connectors use them,
// so both look and behave the same (RULES.md UI-9, UI-10). Mantine's Modal gives the focus trap and Esc.
import { Group, Loader, Modal, Text } from "@mantine/core";
import type { ReactNode } from "react";
import css from "./Outcome.module.css";
import { useT } from "../i18n";

/** `locked`: the job runs, so no close button, Esc or click outside ends the dialog. */
export function TaskDialog({ opened, title, onClose, locked = false, children }: {
  opened: boolean; title: string; onClose: () => void; locked?: boolean; children: ReactNode;
}) {
  const t = useT("ui");
  return (
    <Modal opened={opened} onClose={onClose} title={title} centered closeOnClickOutside={!locked} closeOnEscape={!locked}
      withCloseButton={!locked} closeButtonProps={{ "aria-label": t("action.close") }}>
      <div className="ag-stack">{children}</div>
    </Modal>
  );
}

/** A job that runs: a spinner and what it does. `more` is a second line (a slow job says it is slow). */
export function BusyLine({ text, more }: { text: string; more?: ReactNode }) {
  return (
    <div className="ag-stack" role="status">
      <Group gap="xs"><Loader size="xs" /><Text>{text}</Text></Group>
      {more}
    </div>
  );
}

/** A job that ended well: the drawn tick, and `children` under it. */
export function SuccessMark({ children }: { children: ReactNode }) {
  return (
    <div className={css.done} role="status">
      <svg className={css.mark} viewBox="0 0 52 52" aria-hidden="true">
        <circle cx="26" cy="26" r="23" pathLength={1} />
        <path d="M15 27l7 7 15-15" pathLength={1} />
      </svg>
      <div className="ag-stack">{children}</div>
    </div>
  );
}
