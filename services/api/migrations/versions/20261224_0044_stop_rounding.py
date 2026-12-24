"""A protective stop is a multiple of the tick and never below its approved price (PH-3).

Revision ID: 0044
Revises: 0043

A stop order of a ``protective_halt`` account records the exact approved price
(``stop_price_raw``) and the tick it was rounded up to (``stop_tick``). The database refuses
one without them, one that is no multiple of its tick, and one below the exact price: a stop
rounded down risks more than was approved (N4). None of the three ever changes.

The legacy account is excluded (A18): its stops keep both columns empty, and so does every
order that is not a stop. Existing rows are untouched.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS: Final = ("stop_price_raw", "stop_tick")

ROUNDING: Final = """
CREATE FUNCTION orders_stop_rounding() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    needed boolean := NEW.order_type = 'stop' AND EXISTS (
        SELECT 1 FROM paper_accounts a
        WHERE a.account_id = NEW.account_id AND a.accounting_model <> 'legacy');
BEGIN
    IF needed AND (NEW.stop_price_raw IS NULL OR NEW.stop_tick IS NULL) THEN
        RAISE EXCEPTION 'orders: a stop of account % needs its exact price and its tick',
            NEW.account_id USING ERRCODE = 'check_violation';
    END IF;
    IF NOT needed AND (NEW.stop_price_raw IS NOT NULL OR NEW.stop_tick IS NOT NULL) THEN
        RAISE EXCEPTION 'orders: only a stop outside the legacy account has an exact price '
            'and a tick' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""

ASKED_0039: Final = (
    "client_order_id, venue, purpose, decision_id, risk_check_id, version_id, instrument, "
    "side, order_type, quantity, limit_price, stop_price, not_before, expires_at, costs, "
    "created_at, parent_order_id, one_cancels_other, account_id"
)
TERMINAL: Final = "'filled', 'cancelled', 'rejected', 'expired'"


def _orders_guard(asked: str) -> str:
    """``orders_guard`` as in 0039, with ``asked`` as the columns that never change."""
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


def _positions(name: str, signature: str, keys: Sequence[str], where: str = "") -> str:
    """One of 0024's views of a snapshot's positions, comparing ``keys``."""
    fields = "".join(f",\n        '{k}', (e->>'{k}')::numeric" for k in keys)
    return f"""
CREATE OR REPLACE FUNCTION {name}({signature}) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'instrument', e->>'instrument'{fields}) ORDER BY e->>'instrument'), '[]'::jsonb)
    FROM jsonb_array_elements(p) e{where}
$$;
"""  # noqa: S608 - fixed text, no input


HELD: Final = ("quantity", "entry_price", "stop_price")


def _views(*extra: str) -> tuple[str, str]:
    """What a mark may not change, and what a fill of another instrument may not."""
    return (
        _positions("paper_holdings", "p jsonb", (*HELD, *extra)),
        _positions(
            "paper_other_positions",
            "p jsonb, instrument text",
            (*HELD, "mark_price", *extra),
            " WHERE e->>'instrument' <> instrument",
        ),
    )


def upgrade() -> None:
    for column in COLUMNS:
        op.add_column("orders", sa.Column(column, sa.Numeric(), nullable=True))
    op.create_check_constraint(
        "ck_orders_stop_rounding",
        "orders",
        "(stop_price_raw IS NULL AND stop_tick IS NULL) OR coalesce(order_type = 'stop' "
        "AND stop_tick > 0 AND stop_price_raw > 0 AND stop_price >= stop_price_raw "
        "AND mod(stop_price, nullif(stop_tick, 0)) = 0, false)",
    )
    op.execute(_orders_guard(f"{ASKED_0039}, {', '.join(COLUMNS)}"))
    op.execute(ROUNDING)
    op.execute(
        "CREATE TRIGGER orders_stop_rounding BEFORE INSERT ON orders "
        "FOR EACH ROW EXECUTE FUNCTION orders_stop_rounding()"
    )
    for view in _views("stop_price_raw"):
        op.execute(view)


def downgrade() -> None:
    op.execute("LOCK TABLE orders, paper_account_snapshots IN ACCESS EXCLUSIVE MODE")
    for table, condition in (
        ("orders", "stop_price_raw IS NOT NULL OR stop_tick IS NOT NULL"),
        ("paper_account_snapshots", "jsonb_path_exists(positions, '$[*].stop_price_raw')"),
    ):
        found = op.get_bind().scalar(
            sa.text(f"SELECT count(*) FROM {table} WHERE {condition}")  # noqa: S608
        )
        if found:
            raise RuntimeError(f"{table} holds {found} row(s) that this downgrade would lose")
    for view in _views():
        op.execute(view)
    op.execute("DROP TRIGGER orders_stop_rounding ON orders")
    op.execute("DROP FUNCTION orders_stop_rounding()")
    op.execute(_orders_guard(ASKED_0039))
    op.drop_constraint("ck_orders_stop_rounding", "orders", type_="check")
    for column in reversed(COLUMNS):
        op.drop_column("orders", column)
