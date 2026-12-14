import { Box, Group, Select, Textarea, TextInput } from "@mantine/core";
import type { InputHTMLAttributes, ReactNode, TextareaHTMLAttributes } from "react";
import contained from "./Contained.module.css";
import { useT } from "../i18n";

export function FormSection({ title, children, onSubmit, error }: {
  title: string; children: ReactNode; onSubmit: () => void; error?: string | null;
}) {
  return (
    <form className="ag-stack" onSubmit={(e) => { e.preventDefault(); onSubmit(); }}>
      <fieldset className="ag-stack">
        <legend className="ag-section-header">{title}</legend>
        {children}
      </fieldset>
      {error && <p className="ag-field__error" role="alert">{error}</p>}
    </form>
  );
}

/** `contained` puts the label inside the box (`.ag-field--contained` in a miniapp). */
/** `hideLabel` keeps the label as the accessible name only — for a field whose place says what
 *  it is (the rail's search box and scope picker), where a visible label would be noise. */
type FieldProps = { label: string; hint?: string; error?: string | null; contained?: boolean; hideLabel?: boolean };

// The hint goes under the input, as `.ag-field__hint` does in a miniapp.
const ORDER = ["label", "input", "description", "error"] as ("label" | "input" | "description" | "error")[];

// `required` marks the field but never sets the native attribute: the server decides, and the browser must not block the submit (UI-11).
export function TextField({ label, hint, error, contained: inside, hideLabel, required, ...input }: FieldProps & Omit<InputHTMLAttributes<HTMLInputElement>, "size">) {
  return <TextInput label={hideLabel ? undefined : label} aria-label={hideLabel ? label : undefined} description={hint} error={error}
    inputWrapperOrder={ORDER} classNames={inside ? contained : undefined} withAsterisk={required} aria-required={required} {...input} />;
}

/** A text area that grows with its text, from `minRows` up to `maxRows`. Panel-only: a miniapp
 *  writes a plain `<textarea class="ag-field__input">`. */
export function TextAreaField({ label, hint, error, minRows = 4, maxRows = 16, ...input }: FieldProps
  & Omit<TextareaHTMLAttributes<HTMLTextAreaElement>, "size"> & { minRows?: number; maxRows?: number }) {
  return <Textarea label={label} description={hint} error={error} inputWrapperOrder={ORDER} autosize minRows={minRows}
    maxRows={maxRows} {...input} />;
}

// A Mantine combobox, so the open list has the theme's look (a native list is drawn by the OS).
// `searchable` filters the list as the user types; `options` may be grouped.
type Option = { value: string; label: string };
export function SelectField({ label, hint, error, contained: inside, hideLabel, options, value, onChange, name, disabled, searchable, placeholder,
  onSearchChange, onDropdownOpen, onDropdownClose, remote, action }: FieldProps & {
  options: (Option | { group: string; items: Option[] })[]; value?: string; onChange?: (value: string) => void;
  name?: string; disabled?: boolean; searchable?: boolean; placeholder?: string;
  /** Server-side options: the typed search, and when the list opens and closes. */
  onSearchChange?: (search: string) => void; onDropdownOpen?: () => void; onDropdownClose?: () => void;
  /** The server already searched: show every option it sent, with no second filter on the label. */
  remote?: boolean;
  /** A button beside the input, level with it; the label stays above and the hint and error below. */
  action?: ReactNode;
}) {
  const t = useT("ui");
  return (
    <Select label={hideLabel ? undefined : label} aria-label={hideLabel ? label : undefined} description={hint} error={error} data={options} inputWrapperOrder={ORDER} name={name} classNames={inside ? contained : undefined}
      disabled={disabled} value={value || null} onChange={(v) => v !== null && onChange?.(v)} allowDeselect={false}
      searchable={searchable} placeholder={placeholder} nothingFoundMessage={searchable ? t("select.nothing_found") : undefined}
      onSearchChange={onSearchChange} onDropdownOpen={onDropdownOpen} onDropdownClose={onDropdownClose}
      filter={remote ? ({ options }) => options : undefined}
      inputContainer={action ? (input) => <Group gap="sm" wrap="nowrap" align="flex-start"><Box flex={1} miw={0}>{input}</Box>{action}</Group> : undefined} />
  );
}
