"""Owner-published monitoring policies (ADR 0011 §4).

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-11

Each row is one version of the owner's monitoring thresholds for an environment (only
'paper' in v1): the conditions on which the monitor holds a strategy version. Rows are
append-only, accepted only from an owner principal and only as the next version number.
The newest version is the active policy; the service re-checks its content hash when it
loads it, and fails closed on a mismatch.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)

GUARD: Final = """
CREATE FUNCTION monitoring_policies_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    newest integer;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'monitoring_policies is append-only: % is not allowed', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM principals
        WHERE id = NEW.created_by AND kind = 'owner' AND disabled_at IS NULL
    ) THEN
        RAISE EXCEPTION 'monitoring_policies: only the owner may publish a policy'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('monitoring_policies:' || NEW.environment));
    SELECT max(version) INTO newest FROM monitoring_policies
        WHERE environment = NEW.environment;
    IF NEW.version <> coalesce(newest, 0) + 1 THEN
        RAISE EXCEPTION 'monitoring_policies: version % is not the next version', NEW.version
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.create_table(
        "monitoring_policies",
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
            sa.ForeignKey("principals.id", name="fk_monitoring_policies_created_by"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("environment", "version", name="uq_monitoring_policies_env_version"),
        sa.CheckConstraint("environment IN ('paper')", name="ck_monitoring_policies_environment"),
        sa.CheckConstraint("version >= 1", name="ck_monitoring_policies_version"),
        sa.CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="ck_monitoring_policies_sha"),
        sa.CheckConstraint(
            "char_length(rationale) BETWEEN 1 AND 2000", name="ck_monitoring_policies_rationale"
        ),
    )
    op.execute(GUARD)
    op.execute(
        "CREATE TRIGGER monitoring_policies_guard_rows BEFORE INSERT OR UPDATE OR DELETE "
        "ON monitoring_policies FOR EACH ROW EXECUTE FUNCTION monitoring_policies_guard()"
    )
    # TRUNCATE skips row triggers, so it gets its own statement-level guard.
    op.execute(
        "CREATE TRIGGER monitoring_policies_no_truncate BEFORE TRUNCATE "
        "ON monitoring_policies FOR EACH STATEMENT EXECUTE FUNCTION monitoring_policies_guard()"
    )


def downgrade() -> None:
    op.drop_table("monitoring_policies")
    op.execute("DROP FUNCTION IF EXISTS monitoring_policies_guard()")
