from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import pymysql

from .errors import CredentialLabelTakenError, CredentialLeasedError
from .models import CredentialRecord, encrypt_credentials

# Initial TTL of the lease taken when a refresh-imminent credential is claimed: by a job
# (``Consumer._refresh_claimed_credential``) or by ``credential:limits`` for an expired one.
# It covers only the out-of-band refresh that follows, which is not renewed, so waiters'
# ``pool_retry_at`` stays near. Timing contract (a guard test pins it): each adapter's
# refresh timeout (60 s) plus the runner client's 30 s slack < this < the consumer's
# _DEFAULT_LEASE_TTL_SECONDS (300 s, the renewed fallback lease for a harness that cannot
# refresh out of band).
CLAIM_LEASE_TTL_SECONDS = 120


@dataclass(frozen=True)
class RefreshLease:
    """Request to claim a credential exclusively for the duration of one job execution.

    ``owner`` identifies the execution (``lease_owner_for_job``). ``ttl_seconds`` is a
    LIVENESS deadline the owning consumer renews while it still has a worker for that
    job — not an estimate of the job's duration; a lease therefore expires only when
    nobody is renewing it. ``should_lease`` is the policy (supplied by
    ``CredentialResolver``) that decides whether this particular candidate needs
    exclusivity; it receives a fully decrypted ``CredentialRecord``.
    """

    owner: str
    ttl_seconds: int
    should_lease: Callable[[CredentialRecord], bool]


def lease_owner_for_job(job_id: int, attempt: int) -> str:
    """Lease owner for one job *execution*.

    The attempt is part of the identity so a late release belonging to attempt 1
    cannot free the lease attempt 2 legitimately holds (both share the job id).
    """
    return f"job-{int(job_id)}-attempt-{int(attempt)}"


PRIORITY_MIN = 0
PRIORITY_MAX = 1000
_DUPLICATE_KEY = 1062


def validate_priority(value: object) -> int:
    """Return ``value`` when it is an int (not a bool) from PRIORITY_MIN to PRIORITY_MAX."""
    if isinstance(value, bool) or not isinstance(value, int) or not PRIORITY_MIN <= value <= PRIORITY_MAX:
        raise ValueError(f"priority must be an integer from {PRIORITY_MIN} to {PRIORITY_MAX}")
    return value


def find_account_clash(conn: pymysql.Connection, scope: str, label: str, credentials: dict) -> CredentialRecord | None:
    """The enabled credential with the lowest id in ``scope`` that holds the same OAuth account
    as ``credentials`` under another label, or ``None``.

    Two rows on one account rotate the SAME single-use refresh token, so a concurrent pick
    races and can invalidate the chain (AG-45). The account comes from the authenticator, not
    the label. API-key credentials have no account, so they never clash. A read error is
    not hidden here; the caller decides (the CLI warns only).
    """
    from ..harness import account_label_for_scope

    incoming = account_label_for_scope(scope, credentials)
    if not incoming:
        return None
    clashes = [
        c for c in list_credentials(conn, scope=scope, enabled_only=True)
        if c.label != label and account_label_for_scope(c.scope, c.credentials) == incoming
    ]
    return min(clashes, key=lambda c: c.id, default=None)


def register_credential(
    conn: pymysql.Connection,
    scope: str,
    label: str,
    credentials: dict,
    token_limit: int = 0,
    type: str = "oauth",
    logger: logging.Logger | None = None,
    priority: int = 0,
    create_only: bool = False,
) -> CredentialRecord:
    """Register or refresh a token. type defaults to 'oauth' to keep existing
    OAuth-only callers (interactive auth, capture_refreshed_credentials)
    unchanged. Resets status='ok' and clears any prior error_msg; pulls
    ``expires_at`` out of the credentials payload when present.

    Note: ``priority`` is intentionally NOT in the ON DUPLICATE KEY UPDATE list —
    re-registering an existing label (e.g. credential:refresh) preserves any
    operator-set priority. ``priority`` only sets the value of a NEW row.

    ``create_only`` does a plain INSERT and raises ``CredentialLabelTakenError`` when the
    ``(scope, label)`` row exists, enabled or not. It does no locking read: ``SELECT ... FOR
    UPDATE`` on a missing key takes a gap lock, and two such transactions deadlock on their
    INSERTs (error 1213). A new row has no lease, so the lease check is not needed. A
    concurrent loser waits for the winner's insert lock and then gets 1062.
    """
    validate_priority(priority)
    encrypted = encrypt_credentials(credentials)
    expires_at = _coerce_expires_at(credentials.get("expires_at"))
    if create_only:
        return _insert_new_credential(conn, scope, label, encrypted, token_limit, type, expires_at, priority, logger)
    with conn.cursor() as cur:
        # Refuse to write through a live refresh lease (see CredentialLeasedError). The
        # expiry comparison is DB-side — a Python-side clock would reintroduce the
        # host skew that every other lease comparison avoids. Same transaction as the
        # write, so a lease taken concurrently either loses this row lock or is seen.
        # Keyed on (scope, label), like the unique key: the same label in another
        # scope is a different credential and its lease is none of our business.
        cur.execute(
            """
            SELECT lease_owner, leased_until,
                   (leased_until IS NOT NULL AND leased_until > UTC_TIMESTAMP()) AS lease_active
              FROM credential WHERE scope = %s AND label = %s FOR UPDATE
            """,
            (scope, label),
        )
        existing = cur.fetchone()
        if existing and existing["lease_active"]:
            raise CredentialLeasedError(label, existing["lease_owner"], existing["leased_until"])
        cur.execute(
            """
            INSERT INTO credential
                (scope, agent_type, type, label, credentials, token_limit,
                 status, error_msg, priority, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, 'ok', NULL, %s, %s)
            ON DUPLICATE KEY UPDATE
                type        = VALUES(type),
                credentials = VALUES(credentials),
                enabled     = TRUE,
                status      = 'ok',
                error_msg   = NULL,
                error_source = NULL,
                -- Only reachable when the guard above proved no lease is ACTIVE, so
                -- these clear an expired holder rather than freeing a live one (which
                -- would hand the row to a second worker mid-refresh). Clearing keeps
                -- `credential:list` from displaying a long-dead holder until the row's
                -- next selection.
                lease_owner  = NULL,
                leased_until = NULL,
                expires_at  = VALUES(expires_at),
                updated_at  = NOW()
            """,
            (scope, scope, type, label, encrypted, token_limit, priority, expires_at),
        )
        was_insert = bool(cur.lastrowid)
        if was_insert:
            credential_id = cur.lastrowid
        else:
            # Keyed on (scope, label): the label alone is not unique — the same label
            # in another scope is a DIFFERENT credential.
            cur.execute(
                "SELECT id FROM credential WHERE scope = %s AND label = %s",
                (scope, label),
            )
            credential_id = cur.fetchone()["id"]
        cur.execute("SELECT * FROM credential WHERE id = %s", (credential_id,))
        row = cur.fetchone()
    action = "Registered" if was_insert else "Updated"
    if logger:
        logger.info(f"{action} credential: id={credential_id} label={label} type={type}")
    return CredentialRecord.from_row(row)


def _insert_new_credential(conn, scope, label, encrypted, token_limit, type, expires_at, priority, logger):
    with conn.cursor() as cur:
        try:
            cur.execute(
                """
                INSERT INTO credential
                    (scope, agent_type, type, label, credentials, token_limit,
                     status, error_msg, priority, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'ok', NULL, %s, %s)
                """,
                (scope, scope, type, label, encrypted, token_limit, priority, expires_at),
            )
        except pymysql.err.IntegrityError as exc:
            if exc.args and exc.args[0] == _DUPLICATE_KEY:
                raise CredentialLabelTakenError(scope, label) from None
            raise
        credential_id = cur.lastrowid
        cur.execute("SELECT * FROM credential WHERE id = %s", (credential_id,))
        row = cur.fetchone()
    if logger:
        logger.info(f"Registered credential: id={credential_id} label={label} type={type}")
    return CredentialRecord.from_row(row)


def register_credential_and_dispatch(
    conn: pymysql.Connection,
    scope: str,
    label: str,
    credentials: dict,
    token_limit: int = 0,
    type: str = "oauth",
    logger: logging.Logger | None = None,
    priority: int = 0,
    create_only: bool = False,
) -> CredentialRecord:
    """``register_credential``, commit, then dispatch ``credential_register_after``.

    The one path for every caller that registers a credential (EVT-2): ``credential:register``
    and the panel re-login worker. A write the caller made on ``conn`` before this call
    commits with the credential. On ``CredentialLeasedError`` or ``CredentialLabelTakenError`` it
    rolls back (that write too) and raises.
    """
    from ..event_manager import get_event_manager
    from ..events import CredentialRegisteredEvent

    try:
        credential = register_credential(
            conn, scope=scope, label=label, credentials=credentials,
            token_limit=token_limit, type=type, logger=logger,
            priority=priority, create_only=create_only,
        )
    except (CredentialLeasedError, CredentialLabelTakenError):
        conn.rollback()
        raise
    conn.commit()
    get_event_manager().dispatch(
        "credential_register_after",
        CredentialRegisteredEvent(
            scope=scope,
            credential_id=credential.id,
            label=credential.label,
            credentials=credentials,
            type=credential.type,
        ),
    )
    return credential


def update_refreshed_credentials(
    conn: pymysql.Connection,
    credential_id: int,
    credentials: dict,
    logger: logging.Logger | None = None,
) -> None:
    """Persist CLI-rotated credentials for an existing credential *by id* WITHOUT
    resurrecting operator-controlled state. Unlike ``register_credential`` this does
    NOT set ``enabled=TRUE``, reset ``status``, or clear ``error_msg``/``priority``
    — an operator who disabled or quarantined the credential mid-run keeps that
    decision. ``expires_at`` is refreshed from the payload exactly as
    ``register_credential`` does. Used by the per-provider
    ``capture_refreshed_credentials`` writers. Caller owns the transaction
    (the consumer hook commits)."""
    encrypted = encrypt_credentials(credentials)
    expires_at = _coerce_expires_at(credentials.get("expires_at"))
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE credential
               SET credentials = %s,
                   expires_at  = %s,
                   updated_at  = NOW()
             WHERE id = %s
            """,
            (encrypted, expires_at, credential_id),
        )
    if logger:
        logger.info("Captured rotated credentials for credential id=%s", credential_id)


def _coerce_expires_at(value) -> datetime | None:
    """Convert credentials' ``expires_at`` (epoch seconds or ISO-8601) to a
    naive-UTC datetime; returns None on anything unparseable."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        if value.isdigit():
            try:
                return datetime.fromtimestamp(int(value), tz=UTC).replace(tzinfo=None)
            except (OverflowError, OSError, ValueError):
                return None
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            return None
    return None


def deregister_credential(
    conn: pymysql.Connection,
    credential_id: int,
    logger: logging.Logger | None = None,
) -> bool:
    """Soft-disable a credential (sets enabled=FALSE). Returns True if found."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET enabled = FALSE, updated_at = NOW() WHERE id = %s",
            (credential_id,),
        )
        found = cur.rowcount > 0
    if logger:
        logger.info(f"Deregistered credential: id={credential_id} found={found}")
    return found


def enable_credential(
    conn: pymysql.Connection,
    credential_id: int,
    logger: logging.Logger | None = None,
) -> bool:
    """Undo ``deregister_credential``. Health (``status``, cooldown, lease) stays as it was. Returns True if found."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET enabled = TRUE, updated_at = NOW() WHERE id = %s",
            (credential_id,),
        )
        found = cur.rowcount > 0
    if logger:
        logger.info(f"Enabled credential: id={credential_id} found={found}")
    return found


_NO_PAYLOAD_COLUMNS = (
    "id, agent_type, scope, type, label, token_limit, enabled, status, priority, error_msg, "
    "error_source, expires_at, throttled_until, lease_owner, leased_until, used_at, created_at, updated_at, "
    "limits, limits_at"
)


def list_credentials(
    conn: pymysql.Connection,
    scope: str | None = None,
    enabled_only: bool = True,
    *,
    include_credentials: bool = True,
) -> list[CredentialRecord]:
    """List credentials, optionally filtered by scope and enabled status.

    ``include_credentials=False`` never reads the encrypted payload, so nothing is
    decrypted and ``credentials`` is ``None``: the form for a reader that shows a row's
    status only (the admin screens: no secret goes to the browser, D-PANEL-ADMIN-1).
    """
    sql = f"SELECT {'*' if include_credentials else _NO_PAYLOAD_COLUMNS} FROM credential WHERE 1=1"
    params: list = []
    if scope is not None:
        sql += " AND scope = %s"
        params.append(scope)
    if enabled_only:
        sql += " AND enabled = TRUE"
    sql += " ORDER BY id"
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return [CredentialRecord.from_row(r) for r in rows]


def get_credential(
    conn: pymysql.Connection,
    credential_id: int,
) -> CredentialRecord | None:
    """Fetch a single credential by ID. Returns None if not found."""
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM credential WHERE id = %s", (credential_id,))
        row = cur.fetchone()
    return CredentialRecord.from_row(row) if row else None


def select_credential(
    conn: pymysql.Connection,
    scope: str,
    lease: RefreshLease | None = None,
    *,
    credential_id: int | None = None,
) -> CredentialRecord | None:
    """Claim the least-recently-used healthy credential for ``scope`` and stamp
    ``used_at=UTC_TIMESTAMP(6)`` atomically.

    ``credential_id`` pins the claim to that one row (a test run that must use a given
    credential); every health and lease filter still applies to it.

    Filters: ``enabled=TRUE``, ``status='ok'``, ``expires_at`` either NULL or in
    the future (credential still valid), and ``throttled_until`` either NULL or in
    the past (not currently rate/usage-limited). Ordering: ``used_at`` ascending,
    NULLs first (never-used credentials win).

    Concurrency: the row is claimed with a plain ``FOR UPDATE`` (NOT
    ``SKIP LOCKED``) so a concurrent claimant *blocks* on the held row lock
    rather than skipping past it. When the holder commits its ``used_at`` bump,
    the waiter's scan resumes with a fresh current-read and picks a *different*
    (now higher-``used_at``) row — serializing claims so two workers never
    receive the same credential. ``SKIP LOCKED`` cannot provide that guarantee here:
    the ``expires_at``/``throttled_until`` OR-predicates defeat the pool index,
    forcing a filesorted full scan over which ``SKIP LOCKED`` releases/skips
    locks and hands the same row to two concurrent claimants. Because the claim
    transaction commits immediately, the block is only microseconds long. Returns
    ``None`` when no healthy credential exists; the caller raises with a diagnostic
    message.

    Refresh lease: rows held by an *unexpired* lease are excluded unconditionally, for
    every caller. When ``lease`` is supplied and its ``should_lease`` policy accepts the
    claimed candidate, the lease is taken in the SAME statement that stamps ``used_at``
    — so the row materialized by the final ``SELECT *`` already carries
    ``lease_owner``/``leased_until`` and the returned ``CredentialRecord`` is truthful.
    Otherwise that statement CLEARS the lease columns: the candidate predicate admits a
    row whose lease has expired, and leaving an abandoned holder behind would make
    ``credential:list`` lie and corrupt the "rotated without holding a lease" detector.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT * FROM credential
             WHERE scope = %s
               AND enabled = TRUE
               AND status = 'ok'
               AND (expires_at IS NULL OR expires_at > UTC_TIMESTAMP())
               AND (throttled_until IS NULL OR throttled_until <= UTC_TIMESTAMP())
               AND (leased_until IS NULL OR leased_until <= UTC_TIMESTAMP())
               AND (%s IS NULL OR id = %s)
             ORDER BY priority ASC,
                      used_at IS NULL DESC, used_at ASC, id ASC
             LIMIT 1
             FOR UPDATE
            """,
            (scope, credential_id, credential_id),
        )
        row = cur.fetchone()
        if row is None:
            conn.commit()
            return None
        credential_id = row["id"]
        if lease is not None and lease.should_lease(CredentialRecord.from_row(row)):
            cur.execute(
                "UPDATE credential SET used_at = UTC_TIMESTAMP(6), lease_owner = %s, "
                "leased_until = UTC_TIMESTAMP() + INTERVAL %s SECOND WHERE id = %s",
                (lease.owner, int(lease.ttl_seconds), credential_id),
            )
        else:
            cur.execute(
                "UPDATE credential SET used_at = UTC_TIMESTAMP(6), lease_owner = NULL, "
                "leased_until = NULL WHERE id = %s",
                (credential_id,),
            )
        cur.execute("SELECT * FROM credential WHERE id = %s", (credential_id,))
        full_row = cur.fetchone()
    conn.commit()
    return CredentialRecord.from_row(full_row)


def mark_credential_error(
    conn: pymysql.Connection,
    credential_id: int,
    message: str,
    logger: logging.Logger | None = None,
    *,
    source: str = "operator",
) -> bool:
    """Flag a credential as unhealthy after an auth failure. Returns True if found.

    ``source`` records provenance in ``error_source``: ``'operator'`` (the default —
    an explicit human decision, never auto-cleared) or ``'auto'`` (the framework's own
    quarantine, which ``clear_auto_credential_error`` lifts on the next successful run).
    The default is fail-closed on purpose: a new caller that forgets to say
    ``source="auto"`` gets the *stickier* state, not the self-clearing one.
    """
    truncated = (message or "")[:1000]
    if source not in ("auto", "operator"):
        raise ValueError(f"invalid error_source: {source!r}")
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET status = 'error', error_msg = %s, error_source = %s, "
            "updated_at = NOW() WHERE id = %s",
            (truncated, source, credential_id),
        )
        found = cur.rowcount > 0
    if logger:
        # The message is derived from CLI output (the harness's error classifier reads
        # stderr), so it can carry prompt or customer content. It is stored in
        # `credential.error_msg` for operators; the log records only that it happened.
        logger.warning(
            f"Marked credential as error: id={credential_id} source={source} "
            f"msg_len={len(truncated or '')} found={found} "
            f"(reason in credential.error_msg)"
        )
    return found


def throttle_credential(
    conn: pymysql.Connection,
    credential_id: int,
    until: datetime,
    message: str,
    logger: logging.Logger | None = None,
) -> bool:
    """Temporarily remove a credential from selection until ``until`` (naive UTC) after a
    session/usage/rate-limit hit, WITHOUT poisoning it.

    Sets ``throttled_until`` only — ``status`` stays ``'ok'`` and ``expires_at``
    (credential expiry) is untouched. ``select_credential``/``count_credentials_for_scope``
    skip the token while ``throttled_until`` is in the future and auto-include it once
    it passes. ``message`` is logged, not stored (``error_msg`` pairs with
    ``status='error'``). Returns True if the row was found."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET throttled_until = %s, updated_at = NOW() WHERE id = %s",
            (until, credential_id),
        )
        found = cur.rowcount > 0
    if logger:
        logger.warning(
            f"Throttled credential: id={credential_id} until={until} "
            f"msg_len={len(message or '')} found={found}"
        )
    return found


def clear_credential_error(
    conn: pymysql.Connection,
    credential_id: int,
    logger: logging.Logger | None = None,
) -> bool:
    """Clear error status AND any usage-limit throttle on a token (operator recovery,
    e.g. ``credential:reset``). Returns True if found.

    Deliberately does NOT touch the refresh lease: freeing a live lease would hand the
    row to a second worker mid-refresh and reproduce the replay bug on demand."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET status = 'ok', error_msg = NULL, error_source = NULL, "
            "throttled_until = NULL, updated_at = NOW() WHERE id = %s",
            (credential_id,),
        )
        found = cur.rowcount > 0
    if logger:
        logger.info(f"Cleared token error: id={credential_id} found={found}")
    return found


def clear_auto_credential_error(
    conn: pymysql.Connection,
    credential_id: int,
    logger: logging.Logger | None = None,
) -> bool:
    """Lift the framework's OWN quarantine after a successful run. Returns True if lifted.

    ``AND error_source = 'auto'`` is what keeps this inside the rule that an operator's
    decision is never resurrected (DECISIONS.md, 2026-06-14): a row quarantined by a
    human — or before migration 034, when provenance was unknown (``error_source IS
    NULL``) — is untouched, so the migration resurrects nothing.
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET status = 'ok', error_msg = NULL, error_source = NULL, "
            "throttled_until = NULL, updated_at = NOW() "
            "WHERE id = %s AND error_source = 'auto'",
            (credential_id,),
        )
        cleared = cur.rowcount > 0
    if logger and cleared:
        logger.info(
            f"Cleared automatic credential quarantine after a successful run: "
            f"id={credential_id}"
        )
    return cleared


def release_credential_lease(
    conn: pymysql.Connection,
    credential_id: int,
    lease_owner: str,
    logger: logging.Logger | None = None,
) -> bool:
    """Free a refresh lease. Owner-checked: returns False when someone else holds it.

    The ``lease_owner = %s`` predicate is the ABA guard — a late cleanup belonging to
    attempt 1 must not free the lease attempt 2 legitimately holds.

    A real release also wakes the jobs deferred because the pool was busy
    (``CredentialsBusyError``), so they do not sit out ``leased_until`` plus jitter on a
    pool that is free now. Not filtered by scope (``job`` stores none): a woken job of a
    still-busy scope costs one more short bounce and is deferred again. Jobs deferred for
    any other reason (a usage limit) keep their time.
    """
    woken = 0
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET lease_owner = NULL, leased_until = NULL, updated_at = NOW() "
            "WHERE id = %s AND lease_owner = %s",
            (credential_id, lease_owner),
        )
        released = cur.rowcount > 0
        if released:
            cur.execute(
                "UPDATE job SET scheduled_after = NOW(), updated_at = NOW() "
                "WHERE status = 'TODO' AND error_class = 'CredentialsBusyError' "
                "AND scheduled_after > NOW()"
            )
            woken = cur.rowcount
    if logger:
        logger.debug(
            f"Release refresh lease: id={credential_id} owner={lease_owner!r} "
            f"released={released} woken_jobs={woken}"
        )
    return released


def claim_credential_lease(
    conn: pymysql.Connection,
    credential_id: int,
    lease_owner: str,
    ttl_seconds: int,
) -> bool:
    """Take the refresh lease on one credential by id, outside a job. Returns True when held.

    Refuses a row with an unexpired lease of any owner (a job may be refreshing it), and a
    disabled or ``error`` row. Unlike ``select_credential`` it does not stamp ``used_at``:
    this is not a run, so the pool's LRU order must not move. The caller commits, then
    releases with ``release_credential_lease`` under the same owner.
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET lease_owner = %s, "
            "leased_until = UTC_TIMESTAMP() + INTERVAL %s SECOND "
            "WHERE id = %s AND enabled = TRUE AND status = 'ok' "
            "AND (leased_until IS NULL OR leased_until <= UTC_TIMESTAMP())",
            (lease_owner, int(ttl_seconds), credential_id),
        )
        return cur.rowcount > 0


def renew_credential_leases(
    conn: pymysql.Connection,
    lease_owners: list[str],
    ttl_seconds: int,
    logger: logging.Logger | None = None,
) -> int:
    """Push the liveness deadline forward on exactly the leases named. Returns rows touched.

    Called from the consumer's own main-loop tick (and its shutdown drain) for the leases
    THIS process still has workers for, so a lease lives as long as its job and expires
    within one TTL if the consumer dies. Arithmetic is DB-side so consumers on skewed
    hosts agree with ``select_credential``'s comparison.
    """
    if not lease_owners:
        return 0  # `IN ()` is a syntax error
    placeholders = ", ".join(["%s"] * len(lease_owners))
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET leased_until = UTC_TIMESTAMP() + INTERVAL %s SECOND "
            f"WHERE lease_owner IN ({placeholders})",
            (int(ttl_seconds), *lease_owners),
        )
        touched = cur.rowcount
    if logger:
        logger.debug(f"Renewed {touched} refresh lease(s) for {len(lease_owners)} owner(s)")
    return touched


def set_credential_priority(
    conn: pymysql.Connection,
    credential_id: int,
    priority: int,
    logger: logging.Logger | None = None,
) -> bool:
    """Set the selection priority for a token. Lower wins (default 0)."""
    priority = validate_priority(priority)
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE credential SET priority = %s, updated_at = NOW() WHERE id = %s",
            (priority, int(credential_id)),
        )
        found = cur.rowcount > 0
    if logger:
        logger.info(f"Set token priority: id={credential_id} priority={priority} found={found}")
    return found


def count_credentials_for_scope(
    conn: pymysql.Connection,
    scope: str,
) -> tuple[int, int]:
    """Return (enabled_total, healthy) counts, where ``healthy`` mirrors
    ``select_credential``'s eligibility (status='ok', unexpired, and not currently
    throttled) — used for diagnostic messages when ``select_credential`` returns None and
    to decide usage-limit/auth failover (``retry_with_other_token``)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS c FROM credential WHERE scope = %s AND enabled = TRUE",
            (scope,),
        )
        total = cur.fetchone()["c"]
        cur.execute(
            """
            SELECT COUNT(*) AS c FROM credential
             WHERE scope = %s AND enabled = TRUE AND status = 'ok'
               AND (expires_at IS NULL OR expires_at > UTC_TIMESTAMP())
               AND (throttled_until IS NULL OR throttled_until <= UTC_TIMESTAMP())
            """,
            (scope,),
        )
        healthy = cur.fetchone()["c"]
    return int(total), int(healthy)


def earliest_throttle_reset_for_scope(
    conn: pymysql.Connection,
    scope: str,
) -> datetime | None:
    """Return the earliest future ``throttled_until`` for an otherwise-selectable token
    in ``scope`` — i.e. when the pool next recovers a usable credential purely by a
    throttle expiring — or ``None`` when nothing is throttled into the future.

    Mirrors ``select_credential``'s eligibility except for the throttle clause: the row
    must be enabled, ``status='ok'`` and unexpired, so a permanently errored or expired
    token is never mistaken for one that will heal on its own. Used by the consumer to
    reschedule (rather than dead-letter) a usage-limited job when the whole pool is
    currently throttled."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT MIN(throttled_until) AS reset FROM credential
             WHERE scope = %s AND enabled = TRUE AND status = 'ok'
               AND (expires_at IS NULL OR expires_at > UTC_TIMESTAMP())
               AND throttled_until IS NOT NULL AND throttled_until > UTC_TIMESTAMP()
            """,
            (scope,),
        )
        row = cur.fetchone()
    return row["reset"] if row else None


def earliest_lease_expiry_for_scope(
    conn: pymysql.Connection,
    scope: str,
) -> datetime | None:
    """Return the earliest future ``leased_until`` for an otherwise-selectable token in
    ``scope`` — i.e. when the pool next frees a usable credential purely by a refresh
    lease expiring — or ``None`` when no healthy token is currently leased into the
    future.

    Mirrors ``select_credential``'s eligibility except for the lease clause: the row must
    be enabled, ``status='ok'`` and unexpired. Used by the resolver to tell the consumer
    when to retry a job that found every healthy token held by a refresh lease, so it
    waits for the rotation to finish instead of dead-lettering. Returns ``None`` when the
    contention is pure row-lock (a concurrent worker's claim, which carries no
    ``leased_until``); the consumer then falls back to ordinary backoff."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT MIN(leased_until) AS reset FROM credential
             WHERE scope = %s AND enabled = TRUE AND status = 'ok'
               AND (expires_at IS NULL OR expires_at > UTC_TIMESTAMP())
               AND leased_until IS NOT NULL AND leased_until > UTC_TIMESTAMP()
            """,
            (scope,),
        )
        row = cur.fetchone()
    return row["reset"] if row else None
