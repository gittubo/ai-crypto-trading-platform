"""Risk checks: one append-only verdict per paper trade intent (ADR 0009 §6).

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "risk_checks",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "decision_id",
            sa.BigInteger(),
            sa.ForeignKey("trade_decisions.id", name="fk_risk_checks_decision"),
            nullable=False,
        ),
        sa.Column("instrument", sa.String(20), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("expires_at", TZ, nullable=True),  # null if the intent did not verify
        sa.Column("outcome", sa.String(10), nullable=False),
        sa.Column("quantity", sa.Numeric(), nullable=True),
        sa.Column("notional", sa.Numeric(), nullable=True),
        sa.Column("risk_amount", sa.Numeric(), nullable=True),
        sa.Column("cash_required", sa.Numeric(), nullable=True),
        sa.Column("binding_limit", sa.String(30), nullable=True),
        sa.Column("failures", postgresql.JSONB(), nullable=False),
        sa.Column("inputs", postgresql.JSONB(), nullable=False),
        sa.Column(
            "policy_id",
            sa.BigInteger(),
            sa.ForeignKey("risk_policies.id", name="fk_risk_checks_policy"),
            nullable=True,
        ),
        sa.Column(
            "account_snapshot_id",
            sa.BigInteger(),
            sa.ForeignKey("paper_account_snapshots.id", name="fk_risk_checks_account"),
            nullable=True,
        ),
        sa.Column("evaluated_at", TZ, nullable=False),
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_risk_checks_principal"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        # One verdict per intent: asking again returns it, never a second opinion.
        sa.UniqueConstraint("decision_id", name="uq_risk_checks_decision"),
        sa.CheckConstraint("outcome IN ('approved', 'rejected')", name="ck_risk_checks_outcome"),
        sa.CheckConstraint("action IN ('open_long', 'close_long')", name="ck_risk_checks_action"),
        sa.CheckConstraint(
            "jsonb_typeof(failures) = 'array' AND jsonb_typeof(inputs) = 'object'",
            name="ck_risk_checks_json",
        ),
        # A CHECK passes when its expression is NULL, so every comparison on a nullable
        # column is guarded: an approval with a missing quantity must fail, not pass.
        sa.CheckConstraint(
            "coalesce("
            "(outcome = 'approved' AND failures = '[]'::jsonb"
            " AND quantity IS NOT NULL AND quantity > 0"
            " AND notional IS NOT NULL AND notional > 0"
            " AND risk_amount IS NOT NULL AND risk_amount >= 0"
            " AND cash_required IS NOT NULL AND cash_required >= 0"
            " AND expires_at IS NOT NULL AND policy_id IS NOT NULL"
            " AND account_snapshot_id IS NOT NULL) OR "
            "(outcome = 'rejected' AND jsonb_array_length(failures) > 0 AND quantity IS NULL"
            " AND notional IS NULL AND risk_amount IS NULL AND cash_required IS NULL),"
            " false)",
            name="ck_risk_checks_verdict",
        ),
    )
    op.create_index(
        "ix_risk_checks_pending",
        "risk_checks",
        ["instrument", "expires_at"],
        postgresql_where=sa.text("outcome = 'approved'"),
    )
    op.execute(
        """
        CREATE FUNCTION risk_checks_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            actor_kind text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'risk_checks is append-only: % is not allowed', TG_OP
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            SELECT kind INTO actor_kind FROM principals
                WHERE id = NEW.principal_id AND disabled_at IS NULL;
            IF actor_kind IS NULL OR actor_kind NOT IN ('owner', 'system') THEN
                RAISE EXCEPTION 'risk_checks: only the owner or the system may record a check'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER risk_checks_guard_rows BEFORE INSERT OR UPDATE OR DELETE "
        "ON risk_checks FOR EACH ROW EXECUTE FUNCTION risk_checks_guard()"
    )
    op.execute(
        "CREATE TRIGGER risk_checks_no_truncate BEFORE TRUNCATE "
        "ON risk_checks FOR EACH STATEMENT EXECUTE FUNCTION risk_checks_guard()"
    )


def downgrade() -> None:
    op.drop_table("risk_checks")
    op.execute("DROP FUNCTION IF EXISTS risk_checks_guard()")
