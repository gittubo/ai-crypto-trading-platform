"""Market data: instruments, versioned trading rules, immutable candles, revisions.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "market_instruments",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("provider_symbol", sa.String(50), nullable=False),
        sa.Column("base_asset", sa.String(20), nullable=False),
        sa.Column("quote_asset", sa.String(20), nullable=False),
        sa.Column("market_type", sa.String(20), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.UniqueConstraint("provider", "provider_symbol", name="uq_market_instruments_symbol"),
        sa.CheckConstraint("market_type IN ('spot')", name="ck_market_instruments_market_type"),
    )

    # Point-in-time trading rules (finding A6). valid_from is when the rule set was first
    # observed; rules before the first observation are unknown, never back-filled.
    op.create_table(
        "instrument_rules",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("market_instruments.id"),
            nullable=False,
        ),
        sa.Column("valid_from", TZ, nullable=False),
        sa.Column("valid_to", TZ, nullable=True),
        sa.Column("price_increment", sa.Numeric(), nullable=False),
        sa.Column("size_increment", sa.Numeric(), nullable=False),
        sa.Column("min_notional", sa.Numeric(), nullable=True),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("trading_enabled", sa.Boolean(), nullable=False),
        sa.Column("raw", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="ck_instrument_rules_window"
        ),
        sa.CheckConstraint(
            "price_increment > 0 AND size_increment > 0", name="ck_instrument_rules_increments"
        ),
    )
    op.create_index(
        "uq_instrument_rules_current",
        "instrument_rules",
        ["instrument_id"],
        unique=True,
        postgresql_where=sa.text("valid_to IS NULL"),
    )

    op.create_table(
        "market_candles",
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("market_instruments.id"),
            nullable=False,
        ),
        sa.Column("interval", sa.String(5), nullable=False),
        sa.Column("open_time", TZ, nullable=False),
        sa.Column("open", sa.Numeric(), nullable=False),
        sa.Column("high", sa.Numeric(), nullable=False),
        sa.Column("low", sa.Numeric(), nullable=False),
        sa.Column("close", sa.Numeric(), nullable=False),
        sa.Column("volume", sa.Numeric(), nullable=False),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("ingested_at", TZ, nullable=False, server_default=NOW),
        sa.PrimaryKeyConstraint("instrument_id", "interval", "open_time", name="pk_market_candles"),
        sa.CheckConstraint(
            "interval IN ('5m', '15m', '1h', '4h', '1d')", name="ck_market_candles_interval"
        ),
        sa.CheckConstraint("source IN ('provider', 'derived')", name="ck_market_candles_source"),
        sa.CheckConstraint(
            "low > 0 AND low <= LEAST(open, close) AND GREATEST(open, close) <= high",
            name="ck_market_candles_ohlc",
        ),
        sa.CheckConstraint("volume >= 0", name="ck_market_candles_volume"),
    )
    op.create_index("ix_market_candles_ingested_at", "market_candles", ["ingested_at"])

    # Stored candles are immutable (reproducibility). A later fetch that disagrees with a
    # stored candle is recorded here instead of overwriting history.
    op.create_table(
        "candle_revisions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("interval", sa.String(5), nullable=False),
        sa.Column("open_time", TZ, nullable=False),
        sa.Column("observed_at", TZ, nullable=False, server_default=NOW),
        sa.Column("stored", postgresql.JSONB(), nullable=False),
        sa.Column("observed", postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["instrument_id", "interval", "open_time"],
            ["market_candles.instrument_id", "market_candles.interval", "market_candles.open_time"],
            name="fk_candle_revisions_candle",
        ),
    )

    op.execute(
        """
        CREATE FUNCTION market_candles_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'market_candles is immutable: % is not allowed', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER market_candles_no_update_delete
        BEFORE UPDATE OR DELETE ON market_candles
        FOR EACH ROW EXECUTE FUNCTION market_candles_reject_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER market_candles_no_truncate
        BEFORE TRUNCATE ON market_candles
        FOR EACH STATEMENT EXECUTE FUNCTION market_candles_reject_mutation();
        """
    )


def downgrade() -> None:
    op.drop_table("candle_revisions")
    op.execute("DROP TRIGGER IF EXISTS market_candles_no_truncate ON market_candles")
    op.execute("DROP TRIGGER IF EXISTS market_candles_no_update_delete ON market_candles")
    op.execute("DROP FUNCTION IF EXISTS market_candles_reject_mutation()")
    op.drop_index("ix_market_candles_ingested_at", table_name="market_candles")
    op.drop_table("market_candles")
    op.drop_index("uq_instrument_rules_current", table_name="instrument_rules")
    op.drop_table("instrument_rules")
    op.drop_table("market_instruments")
