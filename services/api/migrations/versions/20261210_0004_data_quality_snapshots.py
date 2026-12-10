"""Data-quality gap reports and immutable dataset snapshots.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "data_quality_reports",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("market_instruments.id", name="fk_dq_reports_instrument"),
            nullable=False,
        ),
        sa.Column("interval", sa.String(5), nullable=False),
        sa.Column("range_start", TZ, nullable=False),
        sa.Column("range_end", TZ, nullable=False),
        sa.Column("expected_buckets", sa.Integer(), nullable=False),
        sa.Column("present_buckets", sa.Integer(), nullable=False),
        sa.Column("missing_buckets", sa.Integer(), nullable=False),
        # Contiguous missing runs [[start, end), ...]; capped, see missing_runs_truncated.
        sa.Column("missing_runs", postgresql.JSONB(), nullable=False),
        sa.Column("missing_runs_truncated", sa.Boolean(), nullable=False),
        # Coinbase publishes nothing for buckets without trades, so a gap is either
        # "no trades" or "not delivered"; the data cannot tell which.
        sa.Column(
            "gap_classification",
            sa.String(30),
            nullable=False,
            server_default="no_trades_or_missing",
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.CheckConstraint("range_start < range_end", name="ck_dq_reports_range"),
        sa.CheckConstraint(
            "present_buckets + missing_buckets = expected_buckets", name="ck_dq_reports_counts"
        ),
    )
    op.create_index(
        "ix_dq_reports_lookup", "data_quality_reports", ["instrument_id", "interval", "created_at"]
    )

    op.create_table(
        "dataset_snapshots",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column(
            "instrument_id",
            sa.BigInteger(),
            sa.ForeignKey("market_instruments.id", name="fk_dataset_snapshots_instrument"),
            nullable=False,
        ),
        sa.Column("interval", sa.String(5), nullable=False),
        sa.Column("range_start", TZ, nullable=False),
        sa.Column("range_end", TZ, nullable=False),
        # Only candles ingested at or before as_of belong to the snapshot.
        sa.Column("as_of", TZ, nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("hash_version", sa.SmallInteger(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.UniqueConstraint("name", name="uq_dataset_snapshots_name"),
        sa.CheckConstraint("range_start < range_end", name="ck_dataset_snapshots_range"),
        sa.CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="ck_dataset_snapshots_sha"),
    )
    # Snapshots are evidence for backtests: never edited or deleted once recorded.
    op.execute(
        """
        CREATE FUNCTION dataset_snapshots_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'dataset_snapshots is immutable: % is not allowed', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER dataset_snapshots_no_update_delete
        BEFORE UPDATE OR DELETE ON dataset_snapshots
        FOR EACH ROW EXECUTE FUNCTION dataset_snapshots_reject_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER dataset_snapshots_no_truncate
        BEFORE TRUNCATE ON dataset_snapshots
        FOR EACH STATEMENT EXECUTE FUNCTION dataset_snapshots_reject_mutation();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS dataset_snapshots_no_truncate ON dataset_snapshots")
    op.execute("DROP TRIGGER IF EXISTS dataset_snapshots_no_update_delete ON dataset_snapshots")
    op.drop_table("dataset_snapshots")
    op.execute("DROP FUNCTION IF EXISTS dataset_snapshots_reject_mutation()")
    op.drop_index("ix_dq_reports_lookup", table_name="data_quality_reports")
    op.drop_table("data_quality_reports")
