"""Fills and marks as paper account snapshots (ADR 0010 §8, slice C).

Two new sources join the owner's deposits, both written only by the system principal
``paper-execution``:

* ``fill``: one snapshot per recorded fill, naming it. The trigger checks that cash moved
  by the fill's amount and fee, that the fill's position moved by its quantity, and that no
  other position changed.
* ``mark``: positions revalued at newer prices. Cash and holdings stay as they were.

For every snapshot, equity is cash plus the positions at their marks. Outside deposits, the
high-water mark is the highest equity reached.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SYSTEM_PRINCIPAL: Final = "paper-execution"

HELPERS: Final = """
CREATE FUNCTION paper_positions_value(p jsonb) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(sum((e->>'quantity')::numeric * (e->>'mark_price')::numeric), 0)
    FROM jsonb_array_elements(p) e
$$;

-- What is held, without prices: a mark may change nothing else.
CREATE FUNCTION paper_holdings(p jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'instrument', e->>'instrument',
        'quantity', (e->>'quantity')::numeric,
        'entry_price', (e->>'entry_price')::numeric,
        'stop_price', (e->>'stop_price')::numeric) ORDER BY e->>'instrument'), '[]'::jsonb)
    FROM jsonb_array_elements(p) e
$$;

-- Every position but one, prices included: a fill may change no other position.
CREATE FUNCTION paper_other_positions(p jsonb, instrument text) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'instrument', e->>'instrument',
        'quantity', (e->>'quantity')::numeric,
        'entry_price', (e->>'entry_price')::numeric,
        'stop_price', (e->>'stop_price')::numeric,
        'mark_price', (e->>'mark_price')::numeric) ORDER BY e->>'instrument'), '[]'::jsonb)
    FROM jsonb_array_elements(p) e WHERE e->>'instrument' <> instrument
$$;

CREATE FUNCTION paper_quantity(p jsonb, instrument text) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(sum((e->>'quantity')::numeric), 0)
    FROM jsonb_array_elements(p) e WHERE e->>'instrument' = instrument
$$;
"""

GUARD: Final = """
CREATE OR REPLACE FUNCTION paper_account_snapshots_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    prev paper_account_snapshots%ROWTYPE;
    actor_kind text;
    f record;
    expected_cash numeric;
    moved numeric;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'paper_account_snapshots is append-only: % is not allowed',
            TG_OP USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('paper_account'));
    SELECT kind INTO actor_kind FROM principals
        WHERE id = NEW.principal_id AND disabled_at IS NULL;
    IF NEW.source = 'deposit' AND actor_kind IS DISTINCT FROM 'owner' THEN
        RAISE EXCEPTION 'paper_account_snapshots: only the owner may fund the account'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.source <> 'deposit' AND actor_kind IS DISTINCT FROM 'system' THEN
        RAISE EXCEPTION 'paper_account_snapshots: only the execution service records '
            'fills and marks' USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO prev FROM paper_account_snapshots ORDER BY id DESC LIMIT 1;
    IF NOT FOUND THEN
        IF NEW.source <> 'deposit' OR NEW.cash <> NEW.amount
           OR NEW.equity <> NEW.amount OR NEW.high_water_mark <> NEW.amount THEN
            RAISE EXCEPTION 'paper_account_snapshots: the first snapshot is a deposit '
                'of the whole balance' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.quote_currency <> prev.quote_currency THEN
        RAISE EXCEPTION 'paper_account_snapshots: the account is in %',
            prev.quote_currency USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.as_of < prev.as_of THEN
        RAISE EXCEPTION 'paper_account_snapshots: as_of may not go backwards'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.source = 'deposit' THEN
        -- New money is not a gain, so it must not hide a drawdown.
        IF prev.positions <> '[]'::jsonb
           OR NEW.cash <> prev.cash + NEW.amount
           OR NEW.equity <> prev.equity + NEW.amount
           OR NEW.high_water_mark <> prev.high_water_mark + NEW.amount THEN
            RAISE EXCEPTION 'paper_account_snapshots: a deposit must add its amount to '
                'the previous balances, with no open positions'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.equity <> NEW.cash + paper_positions_value(NEW.positions) THEN
        RAISE EXCEPTION 'paper_account_snapshots: equity must equal cash plus the '
            'positions at their marks' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.high_water_mark <> greatest(prev.high_water_mark, NEW.equity) THEN
        RAISE EXCEPTION 'paper_account_snapshots: the high-water mark is the highest '
            'equity reached' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.source = 'mark' THEN
        IF NEW.cash <> prev.cash
           OR paper_holdings(NEW.positions) <> paper_holdings(prev.positions) THEN
            RAISE EXCEPTION 'paper_account_snapshots: a mark changes prices only'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    -- source = 'fill'
    SELECT fl.quantity, fl.price, fl.fee, o.side, o.instrument INTO f
        FROM fills fl JOIN orders o ON o.id = fl.order_id WHERE fl.id = NEW.fill_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'paper_account_snapshots: no such fill'
            USING ERRCODE = 'check_violation';
    END IF;
    IF f.side = 'buy' THEN
        expected_cash := prev.cash - f.quantity * f.price - f.fee;
        moved := f.quantity;
    ELSE
        expected_cash := prev.cash + f.quantity * f.price - f.fee;
        moved := -f.quantity;
    END IF;
    IF NEW.cash <> expected_cash THEN
        RAISE EXCEPTION 'paper_account_snapshots: a fill moves cash by its amount and fee'
            USING ERRCODE = 'check_violation';
    END IF;
    IF paper_quantity(NEW.positions, f.instrument)
           <> paper_quantity(prev.positions, f.instrument) + moved
       OR paper_other_positions(NEW.positions, f.instrument)
           <> paper_other_positions(prev.positions, f.instrument) THEN
        RAISE EXCEPTION 'paper_account_snapshots: a fill moves its own position by its '
            'quantity and no other' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""

# The guard as migration 0021 left it, restored on downgrade.
GUARD_0021: Final = """
CREATE OR REPLACE FUNCTION paper_account_snapshots_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    prev paper_account_snapshots%ROWTYPE;
    actor_kind text;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'paper_account_snapshots is append-only: % is not allowed',
            TG_OP USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('paper_account'));
    SELECT kind INTO actor_kind FROM principals
        WHERE id = NEW.principal_id AND disabled_at IS NULL;
    IF actor_kind IS DISTINCT FROM 'owner' THEN
        RAISE EXCEPTION 'paper_account_snapshots: only the owner may fund the account'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO prev FROM paper_account_snapshots ORDER BY id DESC LIMIT 1;
    IF NOT FOUND THEN
        IF NEW.source <> 'deposit' OR NEW.cash <> NEW.amount
           OR NEW.equity <> NEW.amount OR NEW.high_water_mark <> NEW.amount THEN
            RAISE EXCEPTION 'paper_account_snapshots: the first snapshot is a deposit '
                'of the whole balance' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.quote_currency <> prev.quote_currency THEN
        RAISE EXCEPTION 'paper_account_snapshots: the account is in %',
            prev.quote_currency USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.as_of < prev.as_of THEN
        RAISE EXCEPTION 'paper_account_snapshots: as_of may not go backwards'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.source = 'deposit' AND (
        prev.positions <> '[]'::jsonb
        OR NEW.cash <> prev.cash + NEW.amount
        OR NEW.equity <> prev.equity + NEW.amount
        OR NEW.high_water_mark <> prev.high_water_mark + NEW.amount
    ) THEN
        RAISE EXCEPTION 'paper_account_snapshots: a deposit must add its amount to '
            'the previous balances, with no open positions'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.add_column(
        "paper_account_snapshots",
        sa.Column(
            "fill_id",
            sa.BigInteger(),
            sa.ForeignKey("fills.id", name="fk_paper_account_fill"),
            nullable=True,
        ),
    )
    op.create_unique_constraint(
        "uq_paper_account_fill", "paper_account_snapshots", ["fill_id"]
    )  # each fill is applied once
    op.drop_constraint("ck_paper_account_source", "paper_account_snapshots", type_="check")
    op.create_check_constraint(
        "ck_paper_account_source",
        "paper_account_snapshots",
        "source IN ('deposit', 'fill', 'mark')",
    )
    op.create_check_constraint(
        "ck_paper_account_fill",
        "paper_account_snapshots",
        "coalesce((source = 'fill') = (fill_id IS NOT NULL), false)",
    )
    op.create_check_constraint(
        "ck_paper_account_amount",
        "paper_account_snapshots",
        "coalesce(source = 'deposit' OR amount IS NULL, false)",
    )
    op.execute(HELPERS)
    op.execute(GUARD)
    op.execute(
        sa.text(
            "INSERT INTO principals (kind, name) VALUES ('system', :n) "
            "ON CONFLICT (name) DO NOTHING"
        ).bindparams(n=SYSTEM_PRINCIPAL)
    )


def downgrade() -> None:
    op.execute(GUARD_0021)
    for signature in (
        "paper_quantity(jsonb, text)",
        "paper_other_positions(jsonb, text)",
        "paper_holdings(jsonb)",
        "paper_positions_value(jsonb)",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    op.drop_constraint("ck_paper_account_amount", "paper_account_snapshots", type_="check")
    op.drop_constraint("ck_paper_account_fill", "paper_account_snapshots", type_="check")
    op.drop_constraint("ck_paper_account_source", "paper_account_snapshots", type_="check")
    # NOT VALID: snapshots written since upgrade stay; new rows are deposits only again.
    op.execute(
        "ALTER TABLE paper_account_snapshots ADD CONSTRAINT ck_paper_account_source "
        "CHECK (source IN ('deposit')) NOT VALID"
    )
    op.drop_column("paper_account_snapshots", "fill_id")
    # The system principal is left in place: audit rows may name it.
