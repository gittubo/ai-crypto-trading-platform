"""Alerts (ADR 0010 §10, plan A12 and D11): durable records first, notifications second.

The execution service raises an alert when what it checks does not add up: an order the
venue disagrees about, an order at the venue we never placed, holdings that differ, a
position left without its stop, or a reconciliation pass that could not finish. The
strategy monitor raises a warning when it holds a version and when no monitoring policy is
in force (ADR 0011 §5), and a halting alert when open positions have gone without a current
price for too long (§5a). Each kind
has one severity, and a *halting* kind stops every new order, through the same
``ensure_trading_allowed`` gate as the kill switch, until the owner acknowledges it.

Seeing the same problem again while its alert is open counts another occurrence of that
alert (``dedupe_key``). Acknowledging says the owner has looked; it does not say the
problem is gone. If the next pass still finds it, a new alert is raised and trading stops
again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, PrincipalKind, audit

Kind = Literal[
    "order_mismatch",
    "unknown_venue_order",
    "holdings_mismatch",
    "reconciliation_failed",
    "unprotected_position",
    "strategy_held",
    "monitoring_unconfigured",
    "stale_valuation",
    "protection_failed",
    "stop_gapped",
    "ledger_freeze",
    "ledger_unchecked",
    "snapshot_inconclusive",
]
Severity = Literal["critical", "warning"]


@dataclass(frozen=True)
class KindSpec:
    severity: Severity
    halts: bool


# Mirrors ck_alerts_kind in migrations 0026, 0030, 0036, 0037 and 0045.
KINDS: Final[dict[str, KindSpec]] = {
    "order_mismatch": KindSpec("critical", True),
    "unknown_venue_order": KindSpec("critical", True),
    "holdings_mismatch": KindSpec("critical", True),
    "reconciliation_failed": KindSpec("critical", True),
    "unprotected_position": KindSpec("warning", False),
    # Raised by the strategy monitor (ADR 0011 §5). A hold already stops the version's
    # entries, so neither kind stops trading as a whole.
    "strategy_held": KindSpec("warning", False),
    "monitoring_unconfigured": KindSpec("warning", False),
    # Open positions have had no current price for longer than the monitor allows (ADR 0011
    # §5a): nothing new is placed until the owner has looked, and again while it lasts.
    "stale_valuation": KindSpec("critical", True),
    # A protective stop could not be placed or confirmed (ADR 0010 §10a). It halts new
    # exposure, but protective actions still go through (``PROTECTIVE_EXEMPT``).
    "protection_failed": KindSpec("critical", True),
    # A stop filled below its stop price: the market gapped through it (ADR 0010 §10a).
    "stop_gapped": KindSpec("warning", False),
    # A balance of a ``protective_halt`` account is not explained (plan PH-4). It never halts
    # through an alert, because a halting alert stops every account: the freeze itself, with
    # its own scope, is in ``asset_ledger_freezes``.
    "ledger_freeze": KindSpec("critical", False),
    # Its ledger could not be compared with the venue at all. The account opens nothing new in
    # that pass; it does not halt the others, for the same reason.
    "ledger_unchecked": KindSpec("critical", False),
    # Its venue could not be read consistently for ten checks in a row (A15).
    "snapshot_inconclusive": KindSpec("warning", False),
}
MAX_SUBJECT: Final = 200
MAX_DETAIL: Final = 2000
MAX_NOTE: Final = 2000
MAX_KEY: Final = 300
LIST_LIMIT: Final = 100


class AlertConflictError(Exception):
    """The alert was already acknowledged."""


@dataclass(frozen=True)
class Alert:
    id: int
    kind: str
    severity: str
    halts: bool
    subject: str
    detail: str
    dedupe_key: str
    raised_by: str
    raised_at: datetime
    last_seen_at: datetime
    occurrences: int
    acknowledged_at: datetime | None
    acknowledged_by: str | None
    ack_note: str | None

    @property
    def open(self) -> bool:
        return self.acknowledged_at is None


@dataclass(frozen=True)
class Raised:
    alert: Alert
    created: bool  # False: an open alert for the same problem counted another occurrence


_SELECT = """
    SELECT a.id, a.kind, a.severity, a.halts, a.subject, a.detail, a.dedupe_key,
           r.name AS raised_by, a.raised_at, a.last_seen_at, a.occurrences,
           a.acknowledged_at, k.name AS acknowledged_by, a.ack_note
    FROM alerts a JOIN principals r ON r.id = a.raised_by
    LEFT JOIN principals k ON k.id = a.acknowledged_by
"""


def _alert(row: Any) -> Alert:
    return Alert(**row._asdict())


def _text(value: str, limit: int, what: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= limit:
        raise ValueError(f"{what} of 1 to {limit} characters is required")
    return value


async def get_alert(conn: AsyncConnection, alert_id: int) -> Alert | None:
    row = (await conn.execute(text(_SELECT + " WHERE a.id = :id"), {"id": alert_id})).one_or_none()
    return _alert(row) if row else None


async def list_alerts(
    conn: AsyncConnection, *, open_only: bool = False, limit: int = LIST_LIMIT
) -> list[Alert]:
    """Newest first."""
    where = " WHERE a.acknowledged_at IS NULL" if open_only else ""
    rows = await conn.execute(text(_SELECT + where + " ORDER BY a.id DESC LIMIT :n"), {"n": limit})
    return [_alert(r) for r in rows]


async def open_halting(conn: AsyncConnection) -> list[Alert]:
    """Every open halting alert, oldest first. ``trading_gate`` reads this."""
    rows = await conn.execute(
        text(_SELECT + " WHERE a.halts AND a.acknowledged_at IS NULL ORDER BY a.id")
    )
    return [_alert(r) for r in rows]


async def first_halting(conn: AsyncConnection) -> Alert | None:
    """The oldest open halting alert, or None."""
    row = (
        await conn.execute(
            text(_SELECT + " WHERE a.halts AND a.acknowledged_at IS NULL ORDER BY a.id LIMIT 1")
        )
    ).one_or_none()
    return _alert(row) if row else None


async def raise_alert(
    conn: AsyncConnection,
    principal: Principal,
    *,
    kind: Kind,
    subject: str,
    detail: str,
    dedupe_key: str,
    now: datetime,
) -> Raised:
    """Record an alert, or count another occurrence of the open one for the same problem.
    Only a system service raises alerts; the caller's transaction keeps it."""
    if principal.kind is not PrincipalKind.SYSTEM:
        raise PermissionError("only a system service raises alerts")
    spec = KINDS[kind]
    params = {
        "kind": kind,
        "severity": spec.severity,
        "halts": spec.halts,
        "subject": _text(subject, MAX_SUBJECT, "a subject"),
        "detail": _text(detail, MAX_DETAIL, "a detail"),
        "key": _text(dedupe_key, MAX_KEY, "a dedupe key"),
        "by": principal.id,
        "now": now,
    }
    row = (
        await conn.execute(
            text(
                "INSERT INTO alerts (kind, severity, halts, subject, detail, dedupe_key, "
                "raised_by, raised_at, last_seen_at, occurrences) "
                "VALUES (:kind, :severity, :halts, :subject, :detail, :key, :by, :now, :now, 1) "
                "ON CONFLICT (dedupe_key) WHERE acknowledged_at IS NULL DO UPDATE SET "
                "occurrences = alerts.occurrences + 1, "
                "last_seen_at = GREATEST(alerts.last_seen_at, EXCLUDED.last_seen_at) "
                "RETURNING id, (xmax = 0) AS created"
            ),
            params,
        )
    ).one()
    alert = await get_alert(conn, row.id)
    if alert is None:  # pragma: no cover - the row was just written in this transaction
        raise RuntimeError("alert vanished")
    if row.created:
        await audit(
            conn,
            actor=principal.name,
            action="alerts.raised",
            payload={
                "alert_id": alert.id,
                "kind": kind,
                "severity": spec.severity,
                "halts": spec.halts,
                "subject": alert.subject,
            },
        )
    return Raised(alert, bool(row.created))


async def acknowledge(
    conn: AsyncConnection, principal: Principal, alert_id: int, *, note: str, now: datetime
) -> Alert:
    """The owner has looked at the alert. Owner only; the API re-authenticates first.
    Raises ``LookupError`` for an unknown alert and ``AlertConflictError`` for one already
    acknowledged."""
    if not principal.is_owner:
        raise PermissionError("only the owner may acknowledge an alert")
    note = _text(note, MAX_NOTE, "a note")
    row = (
        await conn.execute(
            text("SELECT acknowledged_at FROM alerts WHERE id = :id FOR UPDATE"), {"id": alert_id}
        )
    ).one_or_none()
    if row is None:
        raise LookupError("alert not found")
    if row.acknowledged_at is not None:
        raise AlertConflictError("the alert is already acknowledged")
    await conn.execute(
        text(
            "UPDATE alerts SET acknowledged_at = GREATEST(:now, last_seen_at), "
            "acknowledged_by = :by, ack_note = :note WHERE id = :id"
        ),
        {"now": now, "by": principal.id, "note": note, "id": alert_id},
    )
    alert = await get_alert(conn, alert_id)
    if alert is None:  # pragma: no cover - locked above
        raise RuntimeError("alert vanished")
    await audit(
        conn,
        actor=principal.name,
        action="alerts.acknowledged",
        payload={"alert_id": alert_id, "kind": alert.kind, "note": note},
    )
    return alert
