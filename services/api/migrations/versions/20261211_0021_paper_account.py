"""Paper account snapshots: the trusted account state risk sizes from (ADR 0009 §5).

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "paper_account_snapshots",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("quote_currency", sa.String(6), nullable=False),
        sa.Column("cash", sa.Numeric(), nullable=False),
        sa.Column("equity", sa.Numeric(), nullable=False),
        sa.Column("high_water_mark", sa.Numeric(), nullable=False),
        sa.Column(
            "positions",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        # Only owner deposits exist until M7 adds fills, marks and reconciliation.
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("amount", sa.Numeric(), nullable=True),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_paper_account_principal"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("quote_currency ~ '^[A-Z]{2,6}$'", name="ck_paper_account_currency"),
        sa.CheckConstraint(
            "cash >= 0 AND cash <= 1000000000000 AND equity >= 0",
            name="ck_paper_account_balances",
        ),
        sa.CheckConstraint(
            "high_water_mark > 0 AND high_water_mark >= equity", name="ck_paper_account_hwm"
        ),
        sa.CheckConstraint("jsonb_typeof(positions) = 'array'", name="ck_paper_account_positions"),
        sa.CheckConstraint("source IN ('deposit')", name="ck_paper_account_source"),
        sa.CheckConstraint(
            "source <> 'deposit' OR (amount > 0 AND positions = '[]'::jsonb)",
            name="ck_paper_account_deposit",
        ),
        sa.CheckConstraint("char_length(note) BETWEEN 1 AND 2000", name="ck_paper_account_note"),
    )
    op.execute(
        """
        CREATE FUNCTION paper_account_snapshots_guard() RETURNS trigger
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
            -- A deposit adds to cash, equity and the high-water mark alike: new money
            -- is not a gain, so it must not hide a drawdown.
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
    )
    op.execute(
        "CREATE TRIGGER paper_account_snapshots_guard_rows BEFORE INSERT OR UPDATE OR DELETE "
        "ON paper_account_snapshots FOR EACH ROW EXECUTE FUNCTION paper_account_snapshots_guard()"
    )
    op.execute(
        "CREATE TRIGGER paper_account_snapshots_no_truncate BEFORE TRUNCATE "
        "ON paper_account_snapshots FOR EACH STATEMENT "
        "EXECUTE FUNCTION paper_account_snapshots_guard()"
    )


def downgrade() -> None:
    op.drop_table("paper_account_snapshots")
    op.execute("DROP FUNCTION IF EXISTS paper_account_snapshots_guard()")
