"""Trade decisions: one stored answer per decision key (ADR 0008 §4).

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-11

Each row is one trade intent or no-trade for one strategy version, instrument, closed
bar and mode, stored as its canonical contract JSON with its hash, the market snapshot
it read, and the engine and policy versions that made it. The decision key is unique,
so a retried job can never give a bar a second answer. Rows are never changed or
deleted.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "trade_decisions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("decision_key", sa.String(64), nullable=False),
        sa.Column(
            "version_id",
            sa.BigInteger(),
            sa.ForeignKey("strategy_versions.id", name="fk_trade_decisions_version"),
            nullable=False,
        ),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("action", sa.String(20), nullable=True),
        sa.Column("reason", sa.String(40), nullable=True),
        sa.Column("instrument", sa.String(20), nullable=False),
        sa.Column("timeframe", sa.String(5), nullable=False),
        sa.Column("bar_open_time", TZ, nullable=False),
        sa.Column("decided_at", TZ, nullable=False),
        sa.Column(
            "market_snapshot_id",
            sa.BigInteger(),
            sa.ForeignKey("market_snapshots.id", name="fk_trade_decisions_snapshot"),
            nullable=True,
        ),
        sa.Column("contract_version", sa.String(10), nullable=False),
        sa.Column("engine_version", sa.String(10), nullable=False),
        sa.Column("policy_version", sa.String(20), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("body", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("decision_key", name="uq_trade_decisions_key"),
        sa.CheckConstraint("mode IN ('research', 'paper')", name="ck_trade_decisions_mode"),
        sa.CheckConstraint(
            "(kind = 'trade_intent' AND action IS NOT NULL AND reason IS NULL) OR "
            "(kind = 'no_trade' AND action IS NULL AND reason IS NOT NULL)",
            name="ck_trade_decisions_kind",
        ),
        sa.CheckConstraint(
            "kind = 'no_trade' OR market_snapshot_id IS NOT NULL",
            name="ck_trade_decisions_intent_snapshot",
        ),
        sa.CheckConstraint(
            "decision_key ~ '^[0-9a-f]{64}$' AND content_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_trade_decisions_hashes",
        ),
    )
    op.create_index(
        "ix_trade_decisions_version_bar", "trade_decisions", ["version_id", "bar_open_time"]
    )
    op.execute(
        """
        CREATE FUNCTION trade_decisions_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'trade_decisions is append-only: % is not allowed', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER trade_decisions_no_update_delete BEFORE UPDATE OR DELETE "
        "ON trade_decisions FOR EACH ROW EXECUTE FUNCTION trade_decisions_reject_mutation()"
    )
    # TRUNCATE skips row triggers, so it gets its own statement-level guard.
    op.execute(
        "CREATE TRIGGER trade_decisions_no_truncate BEFORE TRUNCATE ON trade_decisions "
        "FOR EACH STATEMENT EXECUTE FUNCTION trade_decisions_reject_mutation()"
    )


def downgrade() -> None:
    op.drop_table("trade_decisions")
    op.execute("DROP FUNCTION IF EXISTS trade_decisions_reject_mutation()")
