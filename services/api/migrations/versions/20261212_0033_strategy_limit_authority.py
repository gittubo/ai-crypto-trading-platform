"""Only the owner may declare or raise a strategy's risk limits (ADR 0006 §2a).

Strategy spec v2 may declare ``risk_limits.max_drawdown_pct``. The registry refuses a new
version from anyone but the owner that introduces, raises or removes it; this trigger
refuses the same in the database, so an AI researcher cannot loosen a limit by any path.
It also keeps the stored ``spec_version`` column equal to the spec's own, and the block to
v2 specs.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION strategy_versions_limit_authority() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            actor_kind text;
            parent_limit numeric;
            child_limit numeric;
        BEGIN
            IF NEW.spec ->> 'spec_version' IS DISTINCT FROM NEW.spec_version THEN
                RAISE EXCEPTION 'strategy_versions: spec_version % does not match the spec',
                    NEW.spec_version USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.spec ? 'risk_limits' AND NEW.spec_version <> '2' THEN
                RAISE EXCEPTION 'strategy_versions: risk_limits needs spec_version 2'
                    USING ERRCODE = 'check_violation';
            END IF;
            SELECT kind INTO actor_kind FROM principals WHERE id = NEW.created_by;
            IF actor_kind = 'owner' THEN
                RETURN NEW;
            END IF;
            child_limit := (NEW.spec -> 'risk_limits' ->> 'max_drawdown_pct')::numeric;
            IF NEW.parent_id IS NOT NULL THEN
                SELECT (spec -> 'risk_limits' ->> 'max_drawdown_pct')::numeric
                    INTO parent_limit FROM strategy_versions WHERE id = NEW.parent_id;
            END IF;
            IF parent_limit IS NULL AND child_limit IS NOT NULL THEN
                RAISE EXCEPTION 'strategy_versions: only the owner may declare a maximum '
                    'drawdown' USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF parent_limit IS NOT NULL
               AND (child_limit IS NULL OR child_limit > parent_limit) THEN
                RAISE EXCEPTION 'strategy_versions: only the owner may raise or remove the '
                    'declared maximum drawdown' USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER strategy_versions_limit_authority BEFORE INSERT ON strategy_versions "
        "FOR EACH ROW EXECUTE FUNCTION strategy_versions_limit_authority()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS strategy_versions_limit_authority ON strategy_versions")
    op.execute("DROP FUNCTION IF EXISTS strategy_versions_limit_authority()")
