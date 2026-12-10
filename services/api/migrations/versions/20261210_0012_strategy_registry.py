"""Strategy registry: strategies, immutable versions, append-only lifecycle transitions.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-10

The database itself enforces what ADR 0006 §4-5 promise, so no code path can bypass it:
- a version's content never changes after insert, and versions are never deleted;
- a version's state changes only together with a transition row recording that change;
- transitions and strategies are never updated or deleted.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = (
    "'draft', 'research', 'backtesting', 'out_of_sample', 'walk_forward', 'paper_trading', "
    "'eligible_for_review', 'approved_for_live', 'live', 'paused', 'retired'"
)


def _created(name: str) -> list[sa.Column[Any]]:
    return [
        sa.Column(
            "created_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name=f"fk_{name}_principal"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "strategies",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        *_created("strategies"),
        sa.UniqueConstraint("name", name="uq_strategies_name"),
        sa.CheckConstraint("length(btrim(name)) > 0", name="ck_strategies_name"),
    )
    op.create_table(
        "strategy_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "strategy_id",
            sa.BigInteger(),
            sa.ForeignKey("strategies.id", name="fk_strategy_versions_strategy"),
            nullable=False,
        ),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column(
            "parent_id",
            sa.BigInteger(),
            sa.ForeignKey("strategy_versions.id", name="fk_strategy_versions_parent"),
            nullable=True,
        ),
        sa.Column("spec_version", sa.String(10), nullable=False),
        sa.Column("spec", postgresql.JSONB(), nullable=False),
        sa.Column("spec_hash", sa.CHAR(64), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("diff", postgresql.JSONB(), nullable=False),
        sa.Column("state", sa.String(30), nullable=False, server_default="draft"),
        sa.Column(
            "state_changed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        *_created("strategy_versions"),
        sa.UniqueConstraint("strategy_id", "number", name="uq_strategy_versions_number"),
        # The same spec twice in one strategy would be a "new version" that changes nothing.
        sa.UniqueConstraint("strategy_id", "spec_hash", name="uq_strategy_versions_spec"),
        sa.CheckConstraint("number > 0", name="ck_strategy_versions_number"),
        sa.CheckConstraint(
            "(number = 1) = (parent_id IS NULL)", name="ck_strategy_versions_parent"
        ),
        sa.CheckConstraint("spec_hash ~ '^[0-9a-f]{64}$'", name="ck_strategy_versions_hash"),
        sa.CheckConstraint(
            "length(btrim(rationale)) BETWEEN 1 AND 4000", name="ck_strategy_versions_rationale"
        ),
        sa.CheckConstraint(f"state IN ({STATES})", name="ck_strategy_versions_state"),
    )
    op.create_table(
        "strategy_transitions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "version_id",
            sa.BigInteger(),
            sa.ForeignKey("strategy_versions.id", name="fk_strategy_transitions_version"),
            nullable=False,
        ),
        sa.Column("from_state", sa.String(30), nullable=False),
        sa.Column("to_state", sa.String(30), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        *_created("strategy_transitions"),
        sa.CheckConstraint(f"from_state IN ({STATES})", name="ck_strategy_transitions_from"),
        sa.CheckConstraint(f"to_state IN ({STATES})", name="ck_strategy_transitions_to"),
        sa.CheckConstraint("from_state <> to_state", name="ck_strategy_transitions_moves"),
        sa.CheckConstraint(
            "length(btrim(reason)) BETWEEN 1 AND 2000", name="ck_strategy_transitions_reason"
        ),
    )
    op.create_index("ix_strategy_versions_strategy", "strategy_versions", ["strategy_id"])
    op.create_index("ix_strategy_transitions_version", "strategy_transitions", ["version_id"])

    op.execute(
        """
        CREATE FUNCTION strategy_registry_reject() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$
        """
    )
    for table in ("strategies", "strategy_versions", "strategy_transitions"):
        op.execute(
            f"""
            CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION strategy_registry_reject()
            """
        )
    for table in ("strategies", "strategy_transitions"):
        op.execute(
            f"""
            CREATE TRIGGER {table}_no_update BEFORE UPDATE ON {table}
            FOR EACH ROW EXECUTE FUNCTION strategy_registry_reject()
            """
        )
    # A version's content is frozen; only its state moves, and only as the latest
    # transition recorded for it says.
    op.execute(
        """
        CREATE FUNCTION strategy_versions_guard_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            latest strategy_transitions%ROWTYPE;
        BEGIN
            IF (NEW.id, NEW.strategy_id, NEW.number, NEW.parent_id, NEW.spec_version,
                NEW.spec, NEW.spec_hash, NEW.rationale, NEW.diff, NEW.created_by,
                NEW.created_at)
               IS DISTINCT FROM
               (OLD.id, OLD.strategy_id, OLD.number, OLD.parent_id, OLD.spec_version,
                OLD.spec, OLD.spec_hash, OLD.rationale, OLD.diff, OLD.created_by,
                OLD.created_at)
            THEN
                RAISE EXCEPTION 'strategy versions are immutable: create a new version'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF NEW.state IS DISTINCT FROM OLD.state THEN
                SELECT * INTO latest FROM strategy_transitions
                WHERE version_id = NEW.id ORDER BY id DESC LIMIT 1;
                IF latest.id IS NULL OR latest.from_state <> OLD.state
                   OR latest.to_state <> NEW.state THEN
                    RAISE EXCEPTION 'state % -> % has no matching transition record',
                        OLD.state, NEW.state
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER strategy_versions_guard BEFORE UPDATE ON strategy_versions
        FOR EACH ROW EXECUTE FUNCTION strategy_versions_guard_update()
        """
    )


def downgrade() -> None:
    op.drop_table("strategy_transitions")
    op.drop_table("strategy_versions")
    op.drop_table("strategies")
    op.execute("DROP FUNCTION IF EXISTS strategy_versions_guard_update()")
    op.execute("DROP FUNCTION IF EXISTS strategy_registry_reject()")
