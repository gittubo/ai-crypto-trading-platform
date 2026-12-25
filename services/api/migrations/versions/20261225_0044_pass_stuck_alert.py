"""Alert kind for an execution pass that hangs (ADR 0010 §13, plan revision 1.47).

The execution worker's watchdog raises ``pass_stuck`` when one pass has held an account's
lock for several minutes. It is critical, and not halting: nothing runs for that account
while it lasts, and once it ends there is nothing left to stop.

Revision ID: 0044
Revises: 0043
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD: Final = (
    "('order_mismatch', 'critical', true), ('unknown_venue_order', 'critical', true), "
    "('holdings_mismatch', 'critical', true), ('reconciliation_failed', 'critical', true), "
    "('unprotected_position', 'warning', false), ('strategy_held', 'warning', false), "
    "('monitoring_unconfigured', 'warning', false), ('stale_valuation', 'critical', true), "
    "('protection_failed', 'critical', true), ('stop_gapped', 'warning', false)"
)
NEW: Final = OLD + ", ('pass_stuck', 'critical', false)"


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
