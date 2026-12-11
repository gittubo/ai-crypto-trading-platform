"""Owner-published risk policies (ADR 0009 §2).

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-11

Each row is one version of the owner's risk limits for an environment (only 'paper' in
v1). Rows are append-only. A row is accepted only from an owner principal, and only as the
next version number. The newest version is the active policy. The service re-checks each
row's content hash when it loads the policy, and fails closed on a mismatch.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "risk_policies",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("environment", sa.String(10), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("contract_version", sa.String(10), nullable=False),
        sa.Column("body", postgresql.JSONB(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column(
            "created_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_risk_policies_created_by"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("environment", "version", name="uq_risk_policies_env_version"),
        # A live environment needs a new, reviewed contract and migration (ADR 0009 §1).
        sa.CheckConstraint("environment IN ('paper')", name="ck_risk_policies_environment"),
        sa.CheckConstraint("version >= 1", name="ck_risk_policies_version"),
        sa.CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="ck_risk_policies_sha"),
        sa.CheckConstraint(
            "char_length(rationale) BETWEEN 1 AND 2000", name="ck_risk_policies_rationale"
        ),
    )
    op.execute(
        """
        CREATE FUNCTION risk_policies_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            newest integer;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'risk_policies is append-only: % is not allowed', TG_OP
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM principals
                WHERE id = NEW.created_by AND kind = 'owner' AND disabled_at IS NULL
            ) THEN
                RAISE EXCEPTION 'risk_policies: only the owner may publish a policy'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            SELECT max(version) INTO newest FROM risk_policies
                WHERE environment = NEW.environment;
            IF NEW.version <> coalesce(newest, 0) + 1 THEN
                RAISE EXCEPTION 'risk_policies: version % is not the next version', NEW.version
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER risk_policies_guard_rows BEFORE INSERT OR UPDATE OR DELETE "
        "ON risk_policies FOR EACH ROW EXECUTE FUNCTION risk_policies_guard()"
    )
    # TRUNCATE skips row triggers, so it gets its own statement-level guard.
    op.execute(
        "CREATE TRIGGER risk_policies_no_truncate BEFORE TRUNCATE "
        "ON risk_policies FOR EACH STATEMENT EXECUTE FUNCTION risk_policies_guard()"
    )


def downgrade() -> None:
    op.drop_table("risk_policies")
    op.execute("DROP FUNCTION IF EXISTS risk_policies_guard()")
