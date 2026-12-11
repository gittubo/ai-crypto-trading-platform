"""Protective stop and take-profit orders (ADR 0010 §9, slice C).

A filled entry is protected by a stop and, when the intent has a target, a take profit.
Both name the entry (``parent_order_id``); the take profit names its stop
(``one_cancels_other``), and the venue cancels whichever leg has not traded as soon as the
other one fills.

A trigger on every new sell keeps sales within what is held: the quantity still offered by
working sells, plus the new one, may not exceed the bought fills less the sold fills in that
instrument. A take profit shares its stop's quantity, so it is checked differently: it may
only be placed beside an untouched working stop of the same entry, for the same quantity. So
an exit must cancel the protective orders before it can sell.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TERMINAL: Final = "'filled', 'cancelled', 'rejected', 'expired'"
ASKED_0023: Final = (
    "client_order_id, venue, purpose, decision_id, risk_check_id, version_id, instrument, "
    "side, order_type, quantity, limit_price, stop_price, not_before, expires_at, costs, "
    "created_at"
)
ASKED: Final = ASKED_0023 + ", parent_order_id, one_cancels_other"


def _guard(asked: str) -> str:
    """``orders_guard`` as in 0023, with ``asked`` as the columns that never change."""
    new = ", ".join(f"NEW.{c.strip()}" for c in asked.split(","))
    old = ", ".join(f"OLD.{c.strip()}" for c in asked.split(","))
    return f"""
CREATE OR REPLACE FUNCTION orders_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION 'orders: % is not allowed', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF ({new}) IS DISTINCT FROM ({old}) THEN
        RAISE EXCEPTION 'orders: what was asked cannot change'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.state IN ({TERMINAL}) THEN
        RAISE EXCEPTION 'orders: a % order cannot change', OLD.state
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.filled_quantity < OLD.filled_quantity
       OR NEW.submit_attempts < OLD.submit_attempts THEN
        RAISE EXCEPTION 'orders: fills and send attempts never go down'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


SELL_GUARD: Final = """
CREATE FUNCTION orders_sell_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    held numeric;
    offered numeric;
    stop_leg orders%ROWTYPE;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('orders_sell'));
    IF NEW.purpose = 'take_profit' THEN
        SELECT * INTO stop_leg FROM orders WHERE client_order_id = NEW.one_cancels_other;
        IF NOT FOUND OR stop_leg.purpose <> 'stop'
           OR stop_leg.parent_order_id IS DISTINCT FROM NEW.parent_order_id
           OR stop_leg.state IN ('filled', 'cancelled', 'rejected', 'expired')
           OR stop_leg.filled_quantity > 0
           OR stop_leg.quantity <> NEW.quantity THEN
            RAISE EXCEPTION 'orders: a take profit pairs with the untouched working stop of '
                'its position, for the same quantity' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    SELECT coalesce(sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity END), 0)
        INTO held FROM fills f JOIN orders o ON o.id = f.order_id
        WHERE o.instrument = NEW.instrument;
    SELECT coalesce(sum(quantity - filled_quantity), 0) INTO offered FROM orders
        WHERE instrument = NEW.instrument AND side = 'sell'
          AND state NOT IN ('filled', 'cancelled', 'rejected', 'expired');
    IF offered + NEW.quantity > held THEN
        RAISE EXCEPTION 'orders: a sell may not exceed what is held less what is already '
            'offered (held %, offered %, asked %)', held, offered, NEW.quantity
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column(
            "parent_order_id",
            sa.BigInteger(),
            sa.ForeignKey("orders.id", name="fk_orders_parent"),
            nullable=True,
        ),
    )
    op.add_column("orders", sa.Column("one_cancels_other", sa.String(36), nullable=True))
    op.create_check_constraint(
        "ck_orders_protective",
        "orders",
        "coalesce((purpose IN ('stop', 'take_profit')) = (parent_order_id IS NOT NULL), false)"
        " AND coalesce((purpose = 'take_profit') = (one_cancels_other IS NOT NULL), false)",
    )
    op.create_check_constraint(
        "ck_orders_purpose_type",
        "orders",
        "coalesce((purpose = 'decision' AND order_type = 'market') OR "
        "(purpose = 'stop' AND order_type = 'stop') OR "
        "(purpose = 'take_profit' AND order_type = 'limit'), false)",
    )
    # One stop and one take profit per entry.
    op.create_unique_constraint("uq_orders_protection", "orders", ["parent_order_id", "purpose"])
    op.execute(_guard(ASKED))
    op.execute(SELL_GUARD)
    op.execute(
        "CREATE TRIGGER orders_sell_guard_rows BEFORE INSERT ON orders FOR EACH ROW "
        "WHEN (NEW.side = 'sell') EXECUTE FUNCTION orders_sell_guard()"
    )

    op.add_column(
        "paper_venue_orders", sa.Column("one_cancels_other", sa.String(36), nullable=True)
    )
    op.create_check_constraint(
        "ck_paper_venue_pairing",
        "paper_venue_orders",
        "one_cancels_other IS NULL OR order_type = 'limit'",
    )


def downgrade() -> None:
    op.drop_constraint("ck_paper_venue_pairing", "paper_venue_orders", type_="check")
    op.drop_column("paper_venue_orders", "one_cancels_other")
    op.execute("DROP TRIGGER IF EXISTS orders_sell_guard_rows ON orders")
    op.execute("DROP FUNCTION IF EXISTS orders_sell_guard()")
    op.execute(_guard(ASKED_0023))
    op.drop_constraint("uq_orders_protection", "orders", type_="unique")
    op.drop_constraint("ck_orders_purpose_type", "orders", type_="check")
    op.drop_constraint("ck_orders_protective", "orders", type_="check")
    op.drop_column("orders", "one_cancels_other")
    op.drop_column("orders", "parent_order_id")
