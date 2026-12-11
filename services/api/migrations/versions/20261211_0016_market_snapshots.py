"""Market snapshots: the closed candles a decision used (ADR 0008 §3).

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-11

A market snapshot is a complete, gap-free window of closed candles ending at one
decision bar, identified by its content hash. Decisions (slice C) cite it. Rows are
never changed or deleted; capturing the same window twice returns the same row.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "market_snapshots",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("market_instruments.id", name="fk_market_snapshots_instrument"),
            nullable=False,
        ),
        sa.Column("interval", sa.String(5), nullable=False),
        # The decision bar: the newest candle in the window.
        sa.Column("bar_open_time", TZ, nullable=False),
        sa.Column("window_start", TZ, nullable=False),
        sa.Column("bar_count", sa.Integer(), nullable=False),
        # Database time at capture; only candles ingested by then were read.
        sa.Column("as_of", TZ, nullable=False),
        sa.Column("hash_version", sa.SmallInteger(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("window_start <= bar_open_time", name="ck_market_snapshots_window"),
        sa.CheckConstraint("bar_count >= 1", name="ck_market_snapshots_count"),
        sa.CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="ck_market_snapshots_sha"),
        sa.UniqueConstraint(
            "instrument_id",
            "interval",
            "bar_open_time",
            "window_start",
            "content_sha256",
            name="uq_market_snapshots_window",
        ),
    )
    op.execute(
        """
        CREATE FUNCTION market_snapshots_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'market_snapshots is immutable: % is not allowed', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER market_snapshots_no_update_delete BEFORE UPDATE OR DELETE "
        "ON market_snapshots FOR EACH ROW EXECUTE FUNCTION market_snapshots_reject_mutation()"
    )
    # TRUNCATE skips row triggers, so it gets its own statement-level guard.
    op.execute(
        "CREATE TRIGGER market_snapshots_no_truncate BEFORE TRUNCATE ON market_snapshots "
        "FOR EACH STATEMENT EXECUTE FUNCTION market_snapshots_reject_mutation()"
    )


def downgrade() -> None:
    op.drop_table("market_snapshots")
    op.execute("DROP FUNCTION IF EXISTS market_snapshots_reject_mutation()")
