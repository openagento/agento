"""Shorten the generated title of existing Outlook conversations to `outlook <slug>`.

The rule is the title's form alone (owner, 2026-12-10): jobs are pruned by retention, the
form is not. `job.reference_id` is never changed.
"""
from __future__ import annotations

import pymysql

from agento.modules.outlook.src.channel import conversation_title, is_generated_title

_BATCH = 500


def _col(row, key: str, index: int):
    return row[key] if isinstance(row, dict) else row[index]


class ShortConversationTitles:
    def require(self) -> list[str]:
        return []

    def apply(self, conn: pymysql.Connection) -> int:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = 'conversation'"
            )
            if cur.fetchone() is None:
                return 0
        changed, last_id = 0, 0
        while True:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, title FROM conversation WHERE channel = 'outlook' "
                    "AND title LIKE 'outlook %%' AND id > %s ORDER BY id LIMIT %s",
                    (last_id, _BATCH),
                )
                rows = [(_col(r, "id", 0), _col(r, "title", 1)) for r in cur.fetchall()]
                if not rows:
                    return changed
                last_id = rows[-1][0]
                updates = [
                    (conversation_title(title[len("outlook "):]), row_id, title)
                    for row_id, title in rows if is_generated_title(title)
                ]
                if updates:
                    # One statement per batch (PyMySQL's executemany sends one UPDATE per
                    # row). The observed title, byte-exact, keeps a rename made meanwhile.
                    rows_sql = " UNION ALL ".join(["SELECT %s AS new, %s AS id, %s AS old"] * len(updates))
                    cur.execute(
                        f"UPDATE conversation c JOIN ({rows_sql}) v ON c.id = v.id "
                        "AND BINARY c.title = BINARY v.old SET c.title = v.new",
                        [value for row in updates for value in row],
                    )
                    changed += cur.rowcount
            conn.commit()
