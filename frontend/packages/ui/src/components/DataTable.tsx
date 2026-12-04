// A server-paged table: it never pages on the client (the API bounds the page). It sorts the rows it
// has, or, given `onSortChange`, leaves the order to the server and only reports a header click.
// Rows take focus with the arrow keys; Enter calls `onRowActivate`.
import { useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Table, UnstyledButton } from "@mantine/core";
import {
  createColumnHelper, createSortedRowModel, rowSortingFeature, tableFeatures, useTable, type RowData,
} from "@tanstack/react-table";
import { EmptyState, ErrorState, LoadingState } from "./States";
import css from "./DataTable.module.css";
import { useT } from "../i18n";

export interface Column<T extends RowData> {
  id: string;
  header: string;
  cell: (row: T) => ReactNode;
  /** Present → the column sorts by this value. */
  sortValue?: (row: T) => string | number;
  /** Keep the cell on one line, whole: a badge, a time. Auto layout would cut a badge to "S…". */
  nowrap?: boolean;
  /** Long text that wraps: it keeps a readable width, and a narrow screen scrolls the table
   *  instead of squeezing it to one letter beside the `nowrap` columns. */
  prose?: boolean;
}

/** A value with no bound (a reference, a code, a name) on one line, cut with an ellipsis at the
 *  column's max width; the full value is the hover title. DataTable clips a text or number cell by
 *  itself; a cell that is an element (`<code>`, a link) wraps its text in this. */
export function Clip({ text, children }: { text: string; children?: ReactNode }) {
  return <div className={css.clip} title={text}>{children ?? text}</div>;
}

const features = tableFeatures({ rowSortingFeature, sortedRowModel: createSortedRowModel() });

export interface Sort { id: string; desc: boolean }

export function DataTable<T extends RowData>({ columns, rows, rowKey, loading, error, onRetry, emptyTitle,
  emptyText, emptyAction, caption, onRowActivate, sort, onSortChange }: {
  columns: Column<T>[]; rows: T[] | undefined; rowKey: (row: T) => string;
  loading?: boolean; error?: string | null; onRetry?: () => void;
  emptyTitle?: string; emptyText?: ReactNode; emptyAction?: ReactNode; caption: string; onRowActivate?: (row: T) => void;
  /** Server sort: the order the rows came in, and the header click that asks for another one.
   *  A header cycles through its first direction, the other one, and back to the page's default (`null`). */
  sort?: Sort; onSortChange?: (sort: Sort | null) => void;
}) {
  const t = useT("ui");
  const data = rows ?? (EMPTY as T[]);
  const [active, setActive] = useState(0);
  const body = useRef<HTMLTableSectionElement>(null);
  const helper = createColumnHelper<typeof features, T>();
  const defs = helper.columns(columns.map((c) => helper.accessor((r: T) => (c.sortValue ? c.sortValue(r) : ""), {
    id: c.id,
    header: c.header,
    enableSorting: Boolean(c.sortValue),
  })));
  // Called, not rendered through FlexRender: a cell function made here is a new component type on
  // every render, so React would remount every cell (an open select closes when a row takes focus).
  const cellOf = new Map(columns.map((c) => [c.id, c.cell]));
  const wrapOf = new Map(columns.map((c) => [c.id, c.nowrap ? css.nowrap : c.prose ? css.prose : undefined]));
  const sorting = sort ? [sort] : [];
  const serverSort = onSortChange
    ? {
      manualSorting: true, state: { sorting },
      onSortingChange: (next: Sort[] | ((old: Sort[]) => Sort[])) => {
        const [first] = typeof next === "function" ? next(sorting) : next;
        onSortChange(first ? { id: first.id, desc: first.desc } : null);
      },
    }
    : {};
  const table = useTable({ features, columns: defs, data, getRowId: (r: T) => rowKey(r), ...serverSort });

  if (loading) return <LoadingState />;
  if (error) return <ErrorState message={error} onRetry={onRetry} />;
  if (!data.length) return <EmptyState title={emptyTitle ?? t("table.empty")} action={emptyAction}>{emptyText}</EmptyState>;

  const tableRows = table.getRowModel().rows;
  const focusRow = (i: number) => {
    const next = Math.max(0, Math.min(tableRows.length - 1, i));
    setActive(next);
    (body.current?.rows[next] as HTMLElement | undefined)?.focus();
  };
  const onKey = (e: KeyboardEvent<HTMLTableRowElement>, i: number, row: T) => {
    if (e.target !== e.currentTarget) return; // a control in a cell (select, button) owns its keys
    if (e.key === "ArrowDown") { e.preventDefault(); focusRow(i + 1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); focusRow(i - 1); }
    else if (e.key === "Home") { e.preventDefault(); focusRow(0); }
    else if (e.key === "End") { e.preventDefault(); focusRow(tableRows.length - 1); }
    else if (e.key === "Enter" && onRowActivate) onRowActivate(row);
  };

  return (
    <Table.ScrollContainer minWidth={0} type="native">
      <Table>
        <caption className="ag-visually-hidden">{caption}</caption>
        <Table.Thead>
          {table.getHeaderGroups().map((g) => (
            <Table.Tr key={g.id}>
              {g.headers.map((h) => {
                const sorted = h.column.getIsSorted();
                return (
                  <Table.Th key={h.id} scope="col"
                    aria-sort={sorted === "asc" ? "ascending" : sorted === "desc" ? "descending" : undefined}>
                    {h.column.getCanSort()
                      ? <UnstyledButton fz="inherit" fw="inherit" onClick={h.column.getToggleSortingHandler()}><table.FlexRender header={h} /></UnstyledButton>
                      : <table.FlexRender header={h} />}
                  </Table.Th>
                );
              })}
            </Table.Tr>
          ))}
        </Table.Thead>
        <Table.Tbody ref={body}>
          {tableRows.map((r, i) => (
            <Table.Tr key={r.id} tabIndex={i === Math.min(active, tableRows.length - 1) ? 0 : -1}
              onKeyDown={(e) => onKey(e, i, r.original)} onFocus={() => setActive(i)}>
              {r.getAllCells().map((c) => {
                const content = cellOf.get(c.column.id)?.(r.original);
                const wrap = wrapOf.get(c.column.id);
                const plain = typeof content === "string" || typeof content === "number";
                return (
                  <Table.Td key={c.id}>
                    {wrap ? <div className={wrap}>{content}</div> : plain ? <Clip text={String(content)} /> : content}
                  </Table.Td>
                );
              })}
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}

const EMPTY: never[] = [];
