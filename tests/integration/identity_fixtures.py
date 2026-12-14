"""Shared helpers for the requester -> user link tests (framework/access/identity.py)."""
from __future__ import annotations

import itertools

from agento.framework.access.accounts import create_user
from agento.framework.job_models import AgentType, JobRequester, RequesterTrust
from agento.framework.publisher import insert_job
from agento.framework.scoped_config import Scope, scoped_config_set

from .conftest import _test_connection

FLAG = "agent_view/identity/link_requesters"
_refs = itertools.count(1)


def set_flag(conn, on: bool, *, scope: str = Scope.DEFAULT, scope_id: int = 0) -> None:
    scoped_config_set(conn, FLAG, "1" if on else "0", scope=scope, scope_id=scope_id)
    conn.commit()


def user(conn, name: str, role: str = "user") -> int:
    return create_user(conn, name, role, "correct horse battery").id


def requester(key: str, email: str | None = None, trust: RequesterTrust = RequesterTrust.ACCOUNT,
              **meta) -> JobRequester:
    return JobRequester(key=key, email=email, trust=trust, meta=meta or None)


def insert(conn, req: JobRequester | None, view: int | None, *, ref: str | None = None,
           source: str = "jira", thread: str | None = None) -> int:
    """One job through the real Python INSERT, committed."""
    ref = ref or f"REF-{next(_refs)}"
    conn.begin()
    with conn.cursor() as cur:
        job_id = insert_job(cur, agent_type=AgentType.TODO, source=source, agent_view_id=view, priority=50,
                            reference_id=ref, idempotency_key=f"idem-{ref}-{next(_refs)}", max_attempts=3,
                            requester=req, thread=thread)
    conn.commit()
    return job_id


def link_of(job_id: int) -> int | None:
    c = _test_connection(autocommit=True)
    try:
        with c.cursor() as cur:
            cur.execute("SELECT requester_user_id FROM job WHERE id = %s", (job_id,))
            return cur.fetchone()["requester_user_id"]
    finally:
        c.close()


def queued() -> list[dict]:
    c = _test_connection(autocommit=True)
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM identity_relink ORDER BY id")
            return list(cur.fetchall())
    finally:
        c.close()


def bulk_jobs(conn, n: int, *, key: str | None, email: str | None = None, trust: str = "account",
              view: int | None = None, link: int | None = None, tag: str = "b") -> None:
    """``n`` job rows in one statement, the way history looks (no insert-time resolve)."""
    with conn.cursor() as cur:
        cur.execute("SET SESSION cte_max_recursion_depth = 100000")
        cur.execute(
            "INSERT INTO job (type, source, agent_view_id, priority, reference_id, idempotency_key, status, attempt,"
            " max_attempts, requester_key, requester_email, requester_trust, requester_user_id)"
            " WITH RECURSIVE seq (i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM seq WHERE i < %s)"
            " SELECT 'todo', 'jira', %s, 50, CONCAT(%s, i), CONCAT('bulk-', %s, '-', i), 'SUCCESS', 1, 3, %s, %s, %s, %s"
            " FROM seq", (n, view, tag, tag, key, email, trust, link))


def links(where: str = "1", params: tuple = ()) -> list:
    c = _test_connection(autocommit=True)
    try:
        with c.cursor() as cur:
            cur.execute(f"SELECT requester_user_id FROM job WHERE {where} ORDER BY id", params)
            return [r["requester_user_id"] for r in cur.fetchall()]
    finally:
        c.close()
