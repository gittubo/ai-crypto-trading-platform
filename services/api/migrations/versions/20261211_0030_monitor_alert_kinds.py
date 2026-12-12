"""Alert kinds raised by the strategy monitor (ADR 0011 §5).

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-11

Two warning kinds, neither of which halts trading: ``strategy_held`` (the monitor held a
strategy version on a condition of the owner's monitoring policy) and
``monitoring_unconfigured`` (no verified monitoring policy is in force, so the monitor
holds nothing). The downgrade restores the old list as NOT VALID: alerts already raised
are an append-only record and are kept, while new rows are checked against the old list.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD: Final = (
    "('order_mismatch', 'critical', true), ('unknown_venue_order', 'critical', true), "
    "('holdings_mismatch', 'critical', true), ('reconciliation_failed', 'critical', true), "
    "('unprotected_position', 'warning', false)"
)
NEW: Final = (
    OLD + ", ('strategy_held', 'warning', false), ('monitoring_unconfigured', 'warning', false)"
)


def _constraint(kinds: str, *, validate: bool) -> None:
    op.drop_constraint("ck_alerts_kind", "alerts", type_="check")
    op.execute(
        f"ALTER TABLE alerts ADD CONSTRAINT ck_alerts_kind CHECK ((kind, severity, halts) "
        f"IN ({kinds})){'' if validate else ' NOT VALID'}"
    )


def upgrade() -> None:
    _constraint(NEW, validate=True)


def downgrade() -> None:
    _constraint(OLD, validate=False)
