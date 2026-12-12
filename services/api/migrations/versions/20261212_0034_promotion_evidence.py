"""Which backtest a version was promoted to paper trading on (ADR 0011 §9a).

Paper evidence v2 measures execution shortfall against the modelled per-side cost of the
exact backtest whose walk-forward evidence let a version move WALK_FORWARD ->
PAPER_TRADING. From this migration on, that move records the run here, in the same
transaction. Earlier promotions have no row: the evaluator reconstructs them as the
highest-id successful run that had finished by the move, and every verdict says which
source it used. Rows are append-only.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "promotion_evidence",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "version_id", sa.BigInteger(), sa.ForeignKey("strategy_versions.id"), nullable=False
        ),
        sa.Column(
            "transition_id",
            sa.BigInteger(),
            sa.ForeignKey("strategy_transitions.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "backtest_run_id", sa.BigInteger(), sa.ForeignKey("backtest_runs.id"), nullable=False
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_promotion_evidence_version", "promotion_evidence", ["version_id", "id"])
    op.execute(
        """
        CREATE FUNCTION promotion_evidence_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            moved record;
            run record;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'promotion_evidence is append-only: % is not allowed', TG_OP
                    USING ERRCODE = 'restrict_violation';
            END IF;
            SELECT version_id, from_state, to_state INTO moved
                FROM strategy_transitions WHERE id = NEW.transition_id;
            IF moved.version_id IS DISTINCT FROM NEW.version_id
               OR moved.from_state <> 'walk_forward' OR moved.to_state <> 'paper_trading' THEN
                RAISE EXCEPTION 'promotion_evidence: transition % is not this version''s '
                    'move into paper trading', NEW.transition_id USING ERRCODE = 'check_violation';
            END IF;
            SELECT version_id, status INTO run FROM backtest_runs WHERE id = NEW.backtest_run_id;
            IF run.version_id IS DISTINCT FROM NEW.version_id OR run.status <> 'succeeded' THEN
                RAISE EXCEPTION 'promotion_evidence: run % is not a successful backtest of '
                    'this version', NEW.backtest_run_id USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER promotion_evidence_guard BEFORE INSERT OR UPDATE OR DELETE "
        "ON promotion_evidence FOR EACH ROW EXECUTE FUNCTION promotion_evidence_guard()"
    )
    op.execute(
        "CREATE TRIGGER promotion_evidence_no_truncate BEFORE TRUNCATE ON promotion_evidence "
        "FOR EACH STATEMENT EXECUTE FUNCTION promotion_evidence_guard()"
    )


def downgrade() -> None:
    op.drop_table("promotion_evidence")
    op.execute("DROP FUNCTION IF EXISTS promotion_evidence_guard()")
