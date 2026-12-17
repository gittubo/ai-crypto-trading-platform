"""Protective actions during a halt (ADR 0010 §10a).

Alert kinds:
- ``protection_failed`` (critical, halting): a protective stop could not be placed or
  confirmed active. It stops new exposure, but protective actions still go through, so a
  failed stop on one instrument does not stop the platform protecting another;
- ``stop_gapped`` (warning): a stop filled below its stop price; the market gapped through.

Replacement stops: ``uq_orders_protection`` (one stop and one take profit per entry, from
migration 0025) becomes one take profit per entry. A stop that was rejected, withdrawn
unsent, cancelled or partly filled is followed by another for what it no longer covers. What
keeps stops from ever offering more than is held is the sell guard of migration 0025, which
is unchanged: working sells plus a new one may not exceed the bought fills less the sold,
under an advisory lock, whoever writes the row.

The downgrade restores the old constraint when no entry has more than one stop. Otherwise it
deletes nothing: under the old name it restores the take-profit rule only, and logs a warning
(as 0036's downgrade restores its check NOT VALID rather than fail on newer rows).

Revision ID: 0037
Revises: 0036
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

OLD: Final = (
    "('order_mismatch', 'critical', true), ('unknown_venue_order', 'critical', true), "
    "('holdings_mismatch', 'critical', true), ('reconciliation_failed', 'critical', true), "
    "('unprotected_position', 'warning', false), ('strategy_held', 'warning', false), "
    "('monitoring_unconfigured', 'warning', false), ('stale_valuation', 'critical', true)"
)
NEW: Final = OLD + ", ('protection_failed', 'critical', true), ('stop_gapped', 'warning', false)"


def _constraint(kinds: str, *, validate: bool) -> None:
    op.drop_constraint("ck_alerts_kind", "alerts", type_="check")
    op.execute(
        f"ALTER TABLE alerts ADD CONSTRAINT ck_alerts_kind CHECK ((kind, severity, halts) "
        f"IN ({kinds})){'' if validate else ' NOT VALID'}"
    )


def upgrade() -> None:
    _constraint(NEW, validate=True)
    # Either the 0025 key or the take-profit-only form a downgrade left (see downgrade).
    op.drop_constraint("uq_orders_protection", "orders")
    op.create_index(
        "uq_orders_take_profit",
        "orders",
        ["parent_order_id"],
        unique=True,
        postgresql_where="purpose = 'take_profit'",
    )


def downgrade() -> None:
    _constraint(OLD, validate=False)
    replaced = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(DISTINCT parent_order_id) FROM ("
                "SELECT parent_order_id FROM orders WHERE purpose = 'stop' "
                "GROUP BY parent_order_id HAVING count(*) > 1) AS r"
            )
        )
        .scalar_one()
    )
    op.drop_index("uq_orders_take_profit", table_name="orders")
    if replaced:
        # The old key cannot hold while an entry has a replacement stop, and nothing is
        # deleted to make it hold. Under the old name (0025's downgrade drops it), one take
        # profit per entry stays enforced; stop quantities stay bounded by 0025's sell guard.
        logger.warning(
            "0037 downgrade: %s entries have replacement stops; uq_orders_protection is "
            "restored for take profits only",
            replaced,
        )
        op.execute(
            "ALTER TABLE orders ADD CONSTRAINT uq_orders_protection EXCLUDE USING btree "
            "(parent_order_id WITH =) WHERE (purpose = 'take_profit')"
        )
        return
    op.create_unique_constraint("uq_orders_protection", "orders", ["parent_order_id", "purpose"])
