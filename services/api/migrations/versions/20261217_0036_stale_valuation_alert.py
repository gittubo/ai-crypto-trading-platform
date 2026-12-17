"""Alert kind for a persistently stale valuation (pre-M9 fix 2, ADR 0011 §5a).

The strategy monitor raises ``stale_valuation`` when a version's open positions have had
no current price for longer than the persistent-staleness limit. It is critical and
halting: no new order is placed until the owner acknowledges it, and the next pass raises
it again while the prices are still stale.

Revision ID: 0036
Revises: 0035
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD: Final = (
    "('order_mismatch', 'critical', true), ('unknown_venue_order', 'critical', true), "
    "('holdings_mismatch', 'critical', true), ('reconciliation_failed', 'critical', true), "
    "('unprotected_position', 'warning', false), ('strategy_held', 'warning', false), "
    "('monitoring_unconfigured', 'warning', false)"
)
NEW: Final = OLD + ", ('stale_valuation', 'critical', true)"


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
