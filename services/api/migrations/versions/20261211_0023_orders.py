"""Orders, order events and fills, and the paper venue's own book (ADR 0010 §6, slice B).

``orders`` is the local projection of each order. It may only move forward: a trigger
keeps what was asked fixed, never lets an order leave a terminal state, and never lets
fills or send attempts go down. ``order_events`` and ``fills`` are append-only. Every
order is on the paper venue: a constraint refuses any other.

``paper_venue_orders`` and ``paper_venue_fills`` are the simulated exchange's book. It is
the authority local state is reconciled against, so it is kept apart from ``orders``.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
STATES = (
    "'pending_submit', 'unknown', 'open', 'partially_filled', 'filled', 'cancelled', "
    "'rejected', 'expired'"
)
TERMINAL = "'filled', 'cancelled', 'rejected', 'expired'"
VENUE_STATUSES = "'open', 'filled', 'cancelled', 'rejected', 'expired'"


def _request_columns() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column("instrument", sa.String(20), nullable=False),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("order_type", sa.String(10), nullable=False),
        sa.Column("quantity", sa.Numeric(), nullable=False),
        sa.Column("limit_price", sa.Numeric(), nullable=True),
        sa.Column("stop_price", sa.Numeric(), nullable=True),
        sa.Column("not_before", TZ, nullable=False),
        sa.Column("expires_at", TZ, nullable=True),
        sa.Column("costs", postgresql.JSONB(), nullable=False),
    ]


def _request_checks(prefix: str) -> list[sa.CheckConstraint]:
    return [
        sa.CheckConstraint("side IN ('buy', 'sell')", name=f"ck_{prefix}_side"),
        sa.CheckConstraint(
            "coalesce("
            "(order_type = 'market' AND stop_price IS NULL) OR "
            "(order_type = 'stop' AND side = 'sell' AND stop_price > 0 AND limit_price IS NULL)"
            " OR (order_type = 'limit' AND side = 'sell' AND limit_price > 0"
            " AND stop_price IS NULL), false)",
            name=f"ck_{prefix}_type",
        ),
        sa.CheckConstraint(
            "quantity > 0 AND coalesce(limit_price > 0, true) AND "
            "coalesce(expires_at > not_before, true)",
            name=f"ck_{prefix}_amounts",
        ),
        sa.CheckConstraint("jsonb_typeof(costs) = 'object'", name=f"ck_{prefix}_costs"),
    ]


def _append_only(table: str) -> None:
    op.execute(
        f"""
        CREATE FUNCTION {table}_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '{table} is append-only: % is not allowed', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$;
        """
    )
    op.execute(
        f"CREATE TRIGGER {table}_no_update_delete BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {table}_append_only()"
    )
    op.execute(
        f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {table}_append_only()"
    )


def upgrade() -> None:
    # -- the local projection ---------------------------------------------------------
    op.create_table(
        "orders",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("client_order_id", sa.String(36), nullable=False),
        sa.Column("venue", sa.String(20), nullable=False),
        sa.Column("purpose", sa.String(12), nullable=False),
        sa.Column(
            "decision_id",
            sa.BigInteger(),
            sa.ForeignKey("trade_decisions.id", name="fk_orders_decision"),
            nullable=True,
        ),
        sa.Column(
            "risk_check_id",
            sa.BigInteger(),
            sa.ForeignKey("risk_checks.id", name="fk_orders_risk_check"),
            nullable=True,
        ),
        sa.Column(
            "version_id",
            sa.BigInteger(),
            sa.ForeignKey("strategy_versions.id", name="fk_orders_version"),
            nullable=False,
        ),
        *_request_columns(),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("filled_quantity", sa.Numeric(), nullable=False),
        sa.Column("submit_attempts", sa.SmallInteger(), nullable=False),
        sa.Column("venue_order_id", sa.String(80), nullable=True),
        sa.Column("venue_updated_at", TZ, nullable=True),
        sa.Column("reason", sa.String(200), nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("client_order_id", name="uq_orders_client_order_id"),
        # One order per approval, and so per decision.
        sa.UniqueConstraint("risk_check_id", name="uq_orders_risk_check"),
        # M7 trades on paper only; a live venue needs a reviewed migration (ADR 0010 §1).
        sa.CheckConstraint("venue = 'paper'", name="ck_orders_paper_only"),
        sa.CheckConstraint(
            "purpose IN ('decision', 'stop', 'take_profit')", name="ck_orders_purpose"
        ),
        sa.CheckConstraint(
            "coalesce(purpose <> 'decision' OR "
            "(decision_id IS NOT NULL AND risk_check_id IS NOT NULL), false)",
            name="ck_orders_decision",
        ),
        sa.CheckConstraint(f"state IN ({STATES})", name="ck_orders_state"),
        sa.CheckConstraint(
            "filled_quantity >= 0 AND filled_quantity <= quantity", name="ck_orders_filled"
        ),
        sa.CheckConstraint("submit_attempts BETWEEN 0 AND 3", name="ck_orders_attempts"),
        sa.CheckConstraint(
            "coalesce(state <> 'filled' OR filled_quantity = quantity, false)",
            name="ck_orders_filled_state",
        ),
        *_request_checks("orders"),
    )
    op.create_index(
        "ix_orders_working",
        "orders",
        ["state"],
        postgresql_where=sa.text(f"state NOT IN ({TERMINAL})"),
    )
    op.execute(
        f"""
        CREATE FUNCTION orders_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'UPDATE' THEN
                RAISE EXCEPTION 'orders: % is not allowed', TG_OP
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF (NEW.client_order_id, NEW.venue, NEW.purpose, NEW.decision_id,
                NEW.risk_check_id, NEW.version_id, NEW.instrument, NEW.side, NEW.order_type,
                NEW.quantity, NEW.limit_price, NEW.stop_price, NEW.not_before,
                NEW.expires_at, NEW.costs, NEW.created_at)
               IS DISTINCT FROM
               (OLD.client_order_id, OLD.venue, OLD.purpose, OLD.decision_id,
                OLD.risk_check_id, OLD.version_id, OLD.instrument, OLD.side, OLD.order_type,
                OLD.quantity, OLD.limit_price, OLD.stop_price, OLD.not_before,
                OLD.expires_at, OLD.costs, OLD.created_at) THEN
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
    )
    op.execute(
        "CREATE TRIGGER orders_guard_rows BEFORE UPDATE OR DELETE ON orders "
        "FOR EACH ROW EXECUTE FUNCTION orders_guard()"
    )
    op.execute(
        "CREATE TRIGGER orders_no_truncate BEFORE TRUNCATE ON orders "
        "FOR EACH STATEMENT EXECUTE FUNCTION orders_guard()"
    )

    op.create_table(
        "order_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "order_id",
            sa.BigInteger(),
            sa.ForeignKey("orders.id", name="fk_order_events_order"),
            nullable=False,
        ),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("filled_quantity", sa.Numeric(), nullable=False),
        sa.Column("submit_attempts", sa.SmallInteger(), nullable=False),
        sa.Column("event", sa.String(30), nullable=False),
        sa.Column("reason", sa.String(200), nullable=True),
        sa.Column("at", TZ, nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(f"state IN ({STATES})", name="ck_order_events_state"),
    )
    op.create_index("ix_order_events_order", "order_events", ["order_id", "id"])
    _append_only("order_events")

    op.create_table(
        "fills",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "order_id",
            sa.BigInteger(),
            sa.ForeignKey("orders.id", name="fk_fills_order"),
            nullable=False,
        ),
        sa.Column("venue_fill_id", sa.String(80), nullable=False),
        sa.Column("quantity", sa.Numeric(), nullable=False),
        sa.Column("price", sa.Numeric(), nullable=False),
        sa.Column("fee", sa.Numeric(), nullable=False),
        sa.Column("fee_currency", sa.String(6), nullable=False),
        sa.Column("liquidity", sa.String(5), nullable=False),
        sa.Column("filled_at", TZ, nullable=False),
        sa.Column("recorded_at", TZ, nullable=False, server_default=sa.text("now()")),
        # A fill reported twice is recorded once.
        sa.UniqueConstraint("order_id", "venue_fill_id", name="uq_fills_venue_fill"),
        sa.CheckConstraint("quantity > 0 AND price > 0 AND fee >= 0", name="ck_fills_amounts"),
        sa.CheckConstraint("liquidity IN ('maker', 'taker')", name="ck_fills_liquidity"),
    )
    _append_only("fills")

    # -- the simulated venue ----------------------------------------------------------
    op.create_table(
        "paper_venue_orders",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("client_order_id", sa.String(36), nullable=False),
        sa.Column("venue_order_id", sa.String(80), nullable=False),
        *_request_columns(),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("filled_quantity", sa.Numeric(), nullable=False),
        sa.Column("reason", sa.String(200), nullable=True),
        sa.Column("matched_through", TZ, nullable=True),  # newest bar applied
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.UniqueConstraint("client_order_id", name="uq_paper_venue_orders_client"),
        sa.UniqueConstraint("venue_order_id", name="uq_paper_venue_orders_venue"),
        sa.CheckConstraint(f"status IN ({VENUE_STATUSES})", name="ck_paper_venue_status"),
        sa.CheckConstraint(
            "filled_quantity >= 0 AND filled_quantity <= quantity", name="ck_paper_venue_filled"
        ),
        *_request_checks("paper_venue"),
    )
    op.create_index(
        "ix_paper_venue_orders_open",
        "paper_venue_orders",
        ["id"],
        postgresql_where=sa.text("status = 'open'"),
    )
    op.execute(
        """
        CREATE FUNCTION paper_venue_orders_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'UPDATE' THEN
                RAISE EXCEPTION 'paper_venue_orders: % is not allowed', TG_OP
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF OLD.status <> 'open' OR NEW.filled_quantity < OLD.filled_quantity THEN
                RAISE EXCEPTION 'paper_venue_orders: only an open order changes, forwards'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER paper_venue_orders_guard_rows BEFORE UPDATE OR DELETE "
        "ON paper_venue_orders FOR EACH ROW EXECUTE FUNCTION paper_venue_orders_guard()"
    )
    op.execute(
        "CREATE TRIGGER paper_venue_orders_no_truncate BEFORE TRUNCATE ON paper_venue_orders "
        "FOR EACH STATEMENT EXECUTE FUNCTION paper_venue_orders_guard()"
    )

    op.create_table(
        "paper_venue_fills",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("venue_fill_id", sa.String(80), nullable=False),
        sa.Column(
            "client_order_id",
            sa.String(36),
            sa.ForeignKey("paper_venue_orders.client_order_id", name="fk_paper_venue_fills_order"),
            nullable=False,
        ),
        sa.Column("quantity", sa.Numeric(), nullable=False),
        sa.Column("price", sa.Numeric(), nullable=False),
        sa.Column("fee", sa.Numeric(), nullable=False),
        sa.Column("liquidity", sa.String(5), nullable=False),
        sa.Column("bar_open_time", TZ, nullable=False),
        sa.Column("filled_at", TZ, nullable=False),
        sa.UniqueConstraint("venue_fill_id", name="uq_paper_venue_fills_id"),
        # One fill per order per bar.
        sa.UniqueConstraint("client_order_id", "bar_open_time", name="uq_paper_venue_fills_bar"),
        sa.CheckConstraint(
            "quantity > 0 AND price > 0 AND fee >= 0", name="ck_paper_venue_fills_amounts"
        ),
    )
    _append_only("paper_venue_fills")


def downgrade() -> None:
    for table in ("paper_venue_fills", "paper_venue_orders", "fills", "order_events", "orders"):
        op.drop_table(table)
    for function in (
        "paper_venue_fills_append_only",
        "paper_venue_orders_guard",
        "fills_append_only",
        "order_events_append_only",
        "orders_guard",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {function}()")
