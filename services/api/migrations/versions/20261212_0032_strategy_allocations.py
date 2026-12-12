"""Virtual capital allocations per strategy version (ADR 0009 §5a).

Each row is an event: the owner sets one version's allocation to an absolute amount. The
newest row per version is its allocation. Rows are append-only, so every change stays on
record; the paper evidence of a version (ADR 0011 §9) reads the whole history.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "strategy_allocations",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "version_id",
            sa.BigInteger(),
            sa.ForeignKey("strategy_versions.id", name="fk_strategy_allocations_version"),
            nullable=False,
        ),
        # Paper only. Live capital is a separate decision (M9) and gets its own table.
        sa.Column("environment", sa.String(10), nullable=False),
        sa.Column("quote_currency", sa.String(6), nullable=False),
        sa.Column("amount", sa.Numeric(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_strategy_allocations_principal"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("environment = 'paper'", name="ck_strategy_allocations_environment"),
        sa.CheckConstraint(
            "quote_currency ~ '^[A-Z]{2,6}$'", name="ck_strategy_allocations_currency"
        ),
        sa.CheckConstraint(
            "amount >= 0 AND amount <= 1000000000000", name="ck_strategy_allocations_amount"
        ),
        sa.CheckConstraint(
            "char_length(note) BETWEEN 1 AND 2000", name="ck_strategy_allocations_note"
        ),
    )
    op.create_index("ix_strategy_allocations_version", "strategy_allocations", ["version_id", "id"])
    op.execute(
        """
        CREATE FUNCTION strategy_allocations_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            actor_kind text;
            version_state text;
            account paper_account_snapshots%ROWTYPE;
            total numeric;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'strategy_allocations is append-only: % is not allowed',
                    TG_OP USING ERRCODE = 'insufficient_privilege';
            END IF;
            -- The same lock as deposits: the account cannot change while this is checked.
            PERFORM pg_advisory_xact_lock(hashtext('paper_account'));
            SELECT kind INTO actor_kind FROM principals
                WHERE id = NEW.principal_id AND disabled_at IS NULL;
            IF actor_kind IS DISTINCT FROM 'owner' THEN
                RAISE EXCEPTION 'strategy_allocations: only the owner may allocate capital'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            SELECT state INTO version_state FROM strategy_versions WHERE id = NEW.version_id;
            IF version_state IS NULL OR version_state IN ('retired', 'live') THEN
                RAISE EXCEPTION 'strategy_allocations: version % cannot be allocated paper '
                    'capital in state %', NEW.version_id, version_state
                    USING ERRCODE = 'check_violation';
            END IF;
            SELECT * INTO account FROM paper_account_snapshots ORDER BY id DESC LIMIT 1;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'strategy_allocations: fund the paper account first'
                    USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.quote_currency <> account.quote_currency THEN
                RAISE EXCEPTION 'strategy_allocations: the account is in %',
                    account.quote_currency USING ERRCODE = 'check_violation';
            END IF;
            -- Allocations of every version that is not retired, this one at its new
            -- amount, may not add up to more than the account's equity.
            SELECT coalesce(sum(latest.amount), 0) INTO total FROM (
                SELECT DISTINCT ON (a.version_id) a.version_id, a.amount
                FROM strategy_allocations a
                JOIN strategy_versions v ON v.id = a.version_id
                WHERE a.version_id <> NEW.version_id AND v.state <> 'retired'
                ORDER BY a.version_id, a.id DESC
            ) latest;
            IF total + NEW.amount > account.equity THEN
                RAISE EXCEPTION 'strategy_allocations: allocations of % would exceed the '
                    'account equity of %', total + NEW.amount, account.equity
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER strategy_allocations_guard_rows BEFORE INSERT OR UPDATE OR DELETE "
        "ON strategy_allocations FOR EACH ROW EXECUTE FUNCTION strategy_allocations_guard()"
    )
    op.execute(
        "CREATE TRIGGER strategy_allocations_no_truncate BEFORE TRUNCATE "
        "ON strategy_allocations FOR EACH STATEMENT "
        "EXECUTE FUNCTION strategy_allocations_guard()"
    )


def downgrade() -> None:
    op.drop_table("strategy_allocations")
    op.execute("DROP FUNCTION IF EXISTS strategy_allocations_guard()")
