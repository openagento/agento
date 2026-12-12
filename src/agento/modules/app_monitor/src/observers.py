"""Event observers for app_monitor.

- ``McpHealthTelemetryObserver`` (``job_finalize_before``) — pure telemetry.
  Records two independent, nullable per-attempt signals on the ``job`` row and
  (optionally) emails ops when something looks off. It does NOT set a verdict
  and never disrupts job flow: an rc=0 job stays a SUCCESS. The two signals:
    * ``toolbox_mcp_calls``  — the calls the toolbox dispatcher audited
      (``tool_invocation``) on this attempt's MCP capability. ``0`` = none.
      ``NULL`` = unknown (no agent_view, no capability, or a DB error).
    * ``toolbox_mcp_connected`` — what the CLI self-reported for ``toolbox`` in
      its session-init line, mapped tri-state: ``TRUE`` only for
      ``connected``; ``FALSE`` for a status the CLI treats as terminal
      (``failed``/``needs-auth``/…) or when ``toolbox`` is missing from the
      report; ``NULL`` ("we don't know") when there is no init report at all
      **or** the status is merely indeterminate — notably ``pending``, which
      only means the handshake had not finished when init was printed.
- ``AlertEmailObserver`` (``job_dead_after``) — send a plain-text SMTP alert
  on DEAD transitions when both ``alerts/email_to`` and ``alerts/smtp_host``
  are configured. Silent no-op if either is empty; SMTP failures are logged
  but never propagated.
- ``JobBlockedAlertObserver`` (``job_blocked_after``) — send a plain-text SMTP
  alert when a job is halted (terminal status ``FAILED``) by a deterministic
  configuration/infrastructure fault (a blocked verification verdict). Framed as
  a deployment fault, not an agent failure. Same fail-quiet contract as
  ``AlertEmailObserver``.
- ``SecurityBreachAlertObserver`` (``security_breach_after``) — send a
  plain-text SMTP alert when an inbound channel reports a probable security
  breach (e.g. a spoofed sender). Same fail-quiet contract as
  ``AlertEmailObserver``.
"""
from __future__ import annotations

import logging

from agento.framework import mail
from agento.framework.bootstrap import get_module_config
from agento.framework.database_config import DatabaseConfig
from agento.framework.db import get_connection, pooled
from agento.framework.events import JobVerificationFailed
from agento.framework.toolbox_capability import KIND_MCP_JOB

from .constants import (
    CFG_ALERT_EMAIL_TO,
    CFG_ALERT_SMTP_TLS,
    CFG_SEND_ALERT_ON_MCP_ISSUES,
    MCP_STATUS_CONNECTED,
    MCP_STATUS_NOT_CONNECTED,
    MCP_STATUS_TRANSIENT,
)

logger = logging.getLogger(__name__)

_MODULE_NAME = "app_monitor"

_TOOLBOX_SERVER_NAME = "toolbox"


def _config() -> dict:
    return get_module_config(_MODULE_NAME) or {}


def _flag(key: str) -> bool:
    """Resolve a boolean config flag. Missing key → False; string values
    ``"true"/"yes"/"1"/"on"`` (case-insensitive) → True; anything else → False."""
    raw = _config().get(key)
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _count_toolbox_calls(conn, job) -> int | None:
    """Count the calls the toolbox dispatcher audited on this attempt's MCP capability.

    Each attempt mints exactly one ``mcp_job`` capability, and the attempts of one job
    run one after another, so the newest row is this attempt's. The key is the
    capability, not the execution: ``execution_id`` is NULL when no execution provider
    is registered. ``None`` = unknown: no agent_view (no capability is minted), no
    capability row, or a DB error.
    """
    if getattr(job, "id", None) is None or getattr(job, "agent_view_id", None) is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT MAX(id) AS id FROM toolbox_capability WHERE job_id = %s AND kind = %s",
                (job.id, KIND_MCP_JOB),
            )
            cap_id = (cur.fetchone() or {}).get("id")
            if cap_id is None:
                return None
            cur.execute(
                "SELECT COUNT(*) AS n FROM tool_invocation WHERE capability_id = %s",
                (cap_id,),
            )
            return int(cur.fetchone()["n"])
    except Exception as e:
        # Type name only, as in `_save_mcp_telemetry` (SEC-6).
        logger.warning(
            "McpHealthTelemetryObserver: %s counting toolbox calls for job_id=%s "
            "— count unknown", type(e).__name__, job.id,
        )
        return None


def _save_mcp_telemetry(conn, job_id: int, calls: int | None, connected: bool | None) -> None:
    """Persist both per-attempt MCP signals on the ``job`` row in one UPDATE.

    Always rewrites BOTH columns — including to NULL — because job rows are
    reused across retry attempts (retry-with-fresh-session writes the same row).
    Skipping the write on unknown signals would leave stale values from a prior
    attempt (e.g. attempt 1's ``3/TRUE`` surviving an attempt 2 that couldn't
    count the calls). Best-effort: a DB hiccup logs a warning and returns;
    it never crashes the observer or changes job flow. PyMySQL maps Python
    ``True``→1, ``False``→0, ``None``→NULL for the BOOLEAN column.
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE job SET toolbox_mcp_calls = %s, "
                "toolbox_mcp_connected = %s, updated_at = NOW() WHERE id = %s",
                (calls, connected, job_id),
            )
        conn.commit()
    except Exception as e:
        # Type name, not the traceback: `framework/log.py` now attaches file
        # handlers to this namespace, so `exc_info=True` would persist whatever
        # a DB driver put in the message — a DSN with a password among the
        # possibilities. The exception TYPE is what diagnoses a failed UPDATE.
        logger.warning(
            "Failed to persist MCP telemetry (calls=%r, connected=%r) for "
            "job_id=%s: %s (best-effort)",
            calls, connected, job_id, type(e).__name__,
        )


class McpHealthTelemetryObserver:
    """Record MCP-health telemetry for a finalizing job — no verdict, ever.

    Both signals are independently nullable; missing data is ``NULL``, never
    coerced to ``0`` / ``False``.
    """

    def execute(self, event) -> None:
        # Whole-body backstop: telemetry is best-effort and must never disrupt
        # job flow. Sub-steps already guard their own failures; this catch
        # guarantees the observer never raises even if config access throws.
        try:
            job = getattr(event, "job", None)
            job_id = getattr(job, "id", None)
            harness = getattr(event, "harness", None)
            session_id = getattr(job, "session_id", None) if job is not None else None

            toolbox_connected, toolbox_status = self._resolve_toolbox_status(event)
            # One connection for the count and the UPDATE (SCL-1).
            with pooled(DatabaseConfig.from_env(), get_connection) as conn:
                toolbox_calls = _count_toolbox_calls(conn, job)
                if isinstance(job_id, int) and job_id > 0:
                    _save_mcp_telemetry(conn, job_id, toolbox_calls, toolbox_connected)

            # The raw status word is otherwise only visible at DEBUG, inside the
            # harness's output parser.
            logger.info(
                "McpHealthTelemetryObserver: mcp health",
                extra={
                    "job_id": job_id,
                    "harness": harness,
                    "session_id": session_id,
                    "toolbox_mcp_calls": toolbox_calls,
                    "toolbox_mcp_connected": toolbox_connected,
                    "toolbox_status": toolbox_status,
                },
            )

            self._maybe_alert(
                job, harness, session_id, toolbox_calls, toolbox_connected, toolbox_status,
            )
        except Exception as e:
            # Type name only — see `_persist_mcp_telemetry`: this namespace's
            # records reach a log file now, and this handler wraps everything
            # including the alert path, whose exception text can quote an SMTP
            # credential back at us.
            logger.warning(
                "McpHealthTelemetryObserver: unexpected %s (best-effort, "
                "job_id=%s)", type(e).__name__,
                getattr(getattr(event, "job", None), "id", "?"),
            )
        # event.verdict is intentionally never touched — telemetry only.

    def _resolve_toolbox_status(self, event) -> tuple[bool | None, str]:
        """Resolve ``toolbox_mcp_connected`` + the raw status word behind it.

        The status is the CLI's own vocabulary and an open string on the wire, so
        an unrecognized word resolves to "unknown", never to "not connected" — a
        renamed status must not read as an outage.

        * ``(None, "no-init-report")`` — no init report at all (harness lacks the
          capability, or the stream had no init event). Distinct from ``False``.
        * ``(True, status)``  — ``toolbox`` is listed ``connected``.
        * ``(False, status)`` — ``toolbox`` is listed with a status the CLI treats
          as terminal for this session (``MCP_STATUS_NOT_CONNECTED``).
        * ``(None, status)``  — ``toolbox`` is listed but the status is merely
          indeterminate: ``MCP_STATUS_TRANSIENT`` (``pending`` — the handshake had
          not finished when init was printed) resolves silently; anything
          unrecognized resolves the same way but logs a warning.
        * ``(False, "absent")`` / ``(False, "no-servers")`` — an init report exists
          but ``toolbox`` is not in it (the empty list is a valid report saying "no
          MCP servers visible"). "init present, toolbox not visible" is FALSE.
        """
        job_result = getattr(event, "job_result", None)
        mcp_init = getattr(job_result, "mcp_init", None) if job_result is not None else None
        if mcp_init is None:
            return None, "no-init-report"
        for server in mcp_init.servers:
            if server.name == _TOOLBOX_SERVER_NAME:
                if server.status == MCP_STATUS_CONNECTED:
                    return True, server.status
                if server.status in MCP_STATUS_NOT_CONNECTED:
                    return False, server.status
                if server.status not in MCP_STATUS_TRANSIENT:
                    logger.warning(
                        "McpHealthTelemetryObserver: unrecognized MCP status %r for "
                        "server %r — recording UNKNOWN; extend MCP_STATUS_* if this "
                        "is a real state", server.status, _TOOLBOX_SERVER_NAME,
                    )
                return None, server.status
        return False, ("absent" if mcp_init.servers else "no-servers")

    def _maybe_alert(self, job, harness, session_id, calls, connected, status) -> None:
        """Send one combined alert per attempt when the flag is on, SMTP is
        configured, and at least one explicit-bad signal is present. NULL signals
        ("unknown") never trigger — only ``calls == 0`` or ``connected is False``.

        ``status`` is the raw init status word; it goes into the subject and body
        so an alert says *why* rather than a bare ``Connected: False``.
        """
        if not _flag(CFG_SEND_ALERT_ON_MCP_ISSUES):
            return
        zero_calls = (calls == 0)            # explicit 0, not falsy — NULL must NOT trigger
        not_connected = (connected is False)  # identity check — NULL must NOT trigger
        if not (zero_calls or not_connected):
            return

        smtp = _smtp_config()
        to = (_config().get(CFG_ALERT_EMAIL_TO) or "").strip()
        if smtp is None or not to:
            return  # not configured — silent no-op

        conditions = []
        if zero_calls:
            conditions.append("0 toolbox calls")
        if not_connected:
            conditions.append(f"toolbox not connected ({status})")
        matched = " + ".join(conditions)

        job_id = getattr(job, "id", "?")
        subject = f"[agento] Job {job_id} MCP health — {matched}"
        body = "\n".join([
            f"Job id:        {job_id}",
            f"Source:        {getattr(job, 'source', '?')}",
            f"Reference id:  {getattr(job, 'reference_id', '?')}",
            f"Harness:       {harness}",
            f"Session id:    {session_id}",
            f"Attempt:       {getattr(job, 'attempt', '?')}/{getattr(job, 'max_attempts', '?')}",
            f"Toolbox calls: {calls}",
            f"Connected:     {connected}",
            f"Toolbox status: {status}",
            f"Matched:       {matched}",
        ])
        try:
            send_alert(smtp, to, subject, body)
        except Exception as e:
            _log_alert_failure(
                logger, smtp, e, f"McpHealthTelemetryObserver job_id={job_id}"
            )


def _log_alert_failure(logger, smtp: mail.Relay | None, err: Exception, context: str) -> None:
    """Log a failed alert send without the traceback text.

    ``sanitize`` is framework code (``config_test``), so this needs no ``sequence``
    entry. The exception message is the one string here that quotes what the
    client just sent, and after Task 12 it is written to ``logs/consumer.log``
    permanently.

    ``smtp`` is the ``mail.Relay`` dataclass ``_smtp_config()`` returns — read the
    password with ``getattr``, never ``.get``: this runs inside an ``except``
    block, where an ``AttributeError`` would replace a swallowed send failure
    with a crash in the observer.
    """
    from agento.framework.config_test import sanitize

    values = {"app_monitor/alerts/smtp_password": getattr(smtp, "password", None)}
    logger.warning(
        "SMTP send failed (%s): %s: %s",
        context,
        type(err).__name__,
        sanitize(str(err), values, ("app_monitor/alerts/smtp_password",)),
    )


def _smtp_config() -> mail.Relay | None:
    """The relay (``core/smtp_*``, else the deprecated ``alerts/smtp_*``), read through this module's config."""
    return mail.load_relay(lambda name: _config() if name == _MODULE_NAME else get_module_config(name))


def send_alert(relay: mail.Relay, to: str, subject: str, body: str) -> None:
    """Send through ``framework/mail``. Only the deprecated relay may drop TLS, by ``alerts/smtp_tls``."""
    tls_wanted = not relay.legacy or bool(_config().get(CFG_ALERT_SMTP_TLS, True))
    mail.send(relay, to, subject, body, require_tls=tls_wanted, kind="alert")


def _format_body(event) -> tuple[str, str]:
    """Compose a short subject/body for the DEAD alert.

    When the underlying error is a verification veto, surface
    ``verdict.reason`` and ``verdict.detail`` so ops can immediately tell a
    parser-drift dead-letter from an agent-fault dead-letter without opening
    a transcript.
    """
    job = event.job
    err = event.error
    err_class = err.__class__.__name__
    subject = f"[agento] Job {job.id} DEAD — {err_class}"
    lines = [
        f"Job id:       {job.id}",
        f"Reference id: {job.reference_id}",
        f"Source:       {job.source}",
        f"Attempt:      {job.attempt}/{job.max_attempts}",
        f"Error class:  {err_class}",
        f"Error:        {str(err)[:1000]}",
        f"Elapsed ms:   {event.elapsed_ms}",
    ]
    if isinstance(err, JobVerificationFailed):
        lines.append(f"Verdict reason: {err.verdict.reason.value}")
        if err.verdict.detail:
            lines.append(f"Verdict detail: {err.verdict.detail}")
    return subject, "\n".join(lines)


class AlertEmailObserver:
    """Send a plain-text alert on DEAD-letter transitions."""

    def execute(self, event) -> None:
        cfg = _config()
        to = (cfg.get(CFG_ALERT_EMAIL_TO) or "").strip()
        smtp = _smtp_config()
        if not to or smtp is None:
            return  # not configured — silent no-op
        subject, body = _format_body(event)
        try:
            send_alert(smtp, to, subject, body)
        except Exception as e:
            _log_alert_failure(
                logger, smtp, e,
                f"AlertEmailObserver job_id={getattr(event.job, 'id', '?')}",
            )


def _format_blocked_body(event) -> tuple[str, str]:
    """Compose the subject/body for a blocked-verdict alert.

    A blocked job is halted (terminal status ``FAILED``) by a deterministic
    configuration/infrastructure fault (e.g. a missing MCP credential), not an
    agent failure. The alert says so explicitly and surfaces
    ``verdict.reason``/``verdict.detail`` so ops can fix the deployment rather
    than re-run the job.
    """
    job = event.job
    err = event.error
    err_class = err.__class__.__name__
    subject = f"[agento] Job {job.id} halted — configuration/infrastructure fault (no retry)"
    lines = [
        "This job was halted WITHOUT retry by a blocked verification verdict.",
        "The cause is a deterministic configuration or infrastructure fault "
        "(it will not heal on its own) — NOT an agent failure.",
        "",
        f"Job id:       {job.id}",
        f"Reference id: {getattr(job, 'reference_id', '?')}",
        f"Source:       {getattr(job, 'source', '?')}",
        f"Attempt:      {getattr(job, 'attempt', '?')}/{getattr(job, 'max_attempts', '?')}",
        f"Error class:  {err_class}",
        f"Error:        {str(err)[:1000]}",
        f"Elapsed ms:   {event.elapsed_ms}",
    ]
    if isinstance(err, JobVerificationFailed):
        lines.append(f"Verdict reason: {err.verdict.reason.value}")
        if err.verdict.detail:
            lines.append(f"Verdict detail: {err.verdict.detail}")
    return subject, "\n".join(lines)


class JobBlockedAlertObserver:
    """Send a plain-text alert when a job is halted by a configuration or
    infrastructure fault (a blocked verification verdict) — NOT an agent fault.

    Same fail-quiet contract as ``AlertEmailObserver``: silent no-op unless both
    ``alerts/email_to`` and a mail relay (``core/smtp_host``) are configured; SMTP failures are
    logged but never propagated (the dispatcher also swallows observer errors).
    """

    def execute(self, event) -> None:
        cfg = _config()
        to = (cfg.get(CFG_ALERT_EMAIL_TO) or "").strip()
        smtp = _smtp_config()
        if not to or smtp is None:
            return  # not configured — silent no-op
        subject, body = _format_blocked_body(event)
        try:
            send_alert(smtp, to, subject, body)
        except Exception as e:
            _log_alert_failure(
                logger, smtp, e,
                f"JobBlockedAlertObserver job_id={getattr(event.job, 'id', '?')}",
            )


class SecurityBreachAlertObserver:
    """Send a plain-text alert when an inbound channel reports a probable security breach.

    Same fail-quiet contract as ``AlertEmailObserver``: silent no-op unless both
    ``alerts/email_to`` and a mail relay (``core/smtp_host``) are configured; SMTP failures are logged but
    never propagated (the dispatcher also swallows observer errors).
    """

    def execute(self, event) -> None:
        cfg = _config()
        to = (cfg.get(CFG_ALERT_EMAIL_TO) or "").strip()
        smtp = _smtp_config()
        if not to or smtp is None:
            return  # not configured — silent no-op
        channel = getattr(event, "channel", "?")
        reason = getattr(event, "reason", "?")
        subject = f"[agento] Security breach attempt — {channel} ({reason})"
        body = "\n".join([
            f"Channel:      {channel}",
            f"Reason:       {reason}",
            f"Sender:       {getattr(event, 'sender', '?')}",
            f"Reference id: {getattr(event, 'reference_id', '?')}",
            f"Detail:       {getattr(event, 'detail', '') or ''}",
        ])
        try:
            send_alert(smtp, to, subject, body)
        except Exception as e:
            _log_alert_failure(
                logger, smtp, e, f"SecurityBreachAlertObserver channel={channel}"
            )


# Human-readable expansion of MailboxStalledEvent.reason codes, so the ops email is actionable
# without opening the source. An unknown code still sends (generic line) — never a silent drop.
_STALL_REASONS = {
    "policy_divergence": "Shared-mailbox members disagree on activation-policy config "
                         "(allowed_senders is per-view and does not stall); the group is NOT "
                         "polled until the config is reconciled.",
    "no_bindings": "Routed mode but no active outlook_sender bindings; ALL mail to this mailbox is "
                   "being dropped (configure `agento ingress:bind outlook_sender ...`).",
    "upn_mismatch": "Configured mailbox UPN disagrees with the resolved mailbox; the poll is held "
                    "(no delivery) until the drift is resolved.",
}


class MailboxStalledAlertObserver:
    """Send a plain-text alert when an inbound channel's shared mailbox stops delivering mail due to
    a misconfiguration (divergent policy / no bindings / UPN mismatch).

    Same fail-quiet contract as ``AlertEmailObserver``: silent no-op unless both ``alerts/email_to``
    and a mail relay (``core/smtp_host``) are configured; SMTP failures are logged but never propagated (the
    dispatcher also swallows observer errors).
    """

    def execute(self, event) -> None:
        cfg = _config()
        to = (cfg.get(CFG_ALERT_EMAIL_TO) or "").strip()
        smtp = _smtp_config()
        if not to or smtp is None:
            return  # not configured — silent no-op
        channel = getattr(event, "channel", "?")
        mailbox = getattr(event, "mailbox", "?")
        reason = getattr(event, "reason", "?")
        meaning = _STALL_REASONS.get(reason, "This mailbox is not delivering mail.")
        subject = f"[agento] Mailbox not delivering — {mailbox} ({reason})"
        body = "\n".join([
            f"Channel:      {channel}",
            f"Mailbox:      {mailbox}",
            f"Reason:       {reason}",
            f"Meaning:      {meaning}",
            f"Detail:       {getattr(event, 'detail', '') or ''}",
        ])
        try:
            send_alert(smtp, to, subject, body)
        except Exception as e:
            _log_alert_failure(
                logger, smtp, e,
                f"MailboxStalledAlertObserver channel={channel} mailbox={mailbox}",
            )


class ConnectorErrorAlertObserver:
    """Send a plain-text alert when a connector (``mcp_gateway``) goes to ``error``: its tools stay on the last
    snapshot, so an admin has to know. Same fail-quiet contract as ``AlertEmailObserver``. The text holds the
    identifier and the failure code only, never a header value."""

    def execute(self, event) -> None:
        if getattr(event, "new", None) != "error":
            return
        cfg = _config()
        to = (cfg.get(CFG_ALERT_EMAIL_TO) or "").strip()
        smtp = _smtp_config()
        if not to or smtp is None:
            return  # not configured: silent no-op
        identifier = getattr(event, "identifier", "?")
        code = getattr(event, "reason_code", None) or "unknown"
        subject = f"[agento] Connector in error: {identifier} ({code})"
        body = "\n".join([
            f"Connector:    {identifier}",
            f"Was:          {getattr(event, 'old', '?')}",
            f"Reason:       {code}",
            "Its tools stay on the last snapshot until a sync succeeds.",
        ])
        try:
            send_alert(smtp, to, subject, body)
        except Exception as e:
            _log_alert_failure(logger, smtp, e, f"ConnectorErrorAlertObserver connector={identifier}")
