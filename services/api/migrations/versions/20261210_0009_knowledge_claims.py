"""AI claim extraction runs and claims with verified quotes (ADR 0005 §5, finding A13).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")


def _fk(column: str, target: str, name: str) -> sa.Column[int]:
    return sa.Column(
        column,
        sa.BigInteger(),
        sa.ForeignKey(target, name=name, ondelete="CASCADE"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        "knowledge_claim_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _fk("source_id", "knowledge_sources.id", "fk_knowledge_claim_runs_source"),
        # Provenance (A13): who answered, with which prompt, over exactly which input.
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("requested_model", sa.String(100), nullable=False),
        sa.Column("prompt_version", sa.String(50), nullable=False),
        sa.Column("effort", sa.String(20), nullable=False),
        sa.Column("input_sha256", sa.String(64), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("batches", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("refused_batches", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("claims_accepted", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("claims_rejected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "requested_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_knowledge_claim_runs_principal"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.Column("started_at", TZ, nullable=True),
        sa.Column("finished_at", TZ, nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'budget_exceeded', 'failed')",
            name="ck_knowledge_claim_runs_status",
        ),
    )
    op.create_index("ix_knowledge_claim_runs_source", "knowledge_claim_runs", ["source_id"])
    op.create_table(
        "knowledge_claims",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _fk("run_id", "knowledge_claim_runs.id", "fk_knowledge_claims_run"),
        _fk("source_id", "knowledge_sources.id", "fk_knowledge_claims_source"),
        _fk("chunk_id", "knowledge_chunks.id", "fk_knowledge_claims_chunk"),
        sa.Column("origin", sa.String(10), nullable=False, server_default="ai"),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("statement", sa.Text(), nullable=False),
        # Verbatim excerpt of the cited chunk, at most 300 characters (ADR 0003 D8).
        sa.Column("quote", sa.String(300), nullable=False),
        sa.Column(
            "instruments", postgresql.ARRAY(sa.String(50)), nullable=False, server_default="{}"
        ),
        sa.Column(
            "timeframes", postgresql.ARRAY(sa.String(50)), nullable=False, server_default="{}"
        ),
        sa.Column("served_model", sa.String(100), nullable=True),
        sa.Column("review_status", sa.String(20), nullable=False, server_default="unreviewed"),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.CheckConstraint("origin IN ('ai', 'owner')", name="ck_knowledge_claims_origin"),
        sa.CheckConstraint(
            "kind IN ('entry_rule', 'exit_rule', 'risk_rule', 'position_sizing', "
            "'indicator', 'market_condition', 'other')",
            name="ck_knowledge_claims_kind",
        ),
        sa.CheckConstraint(
            "review_status IN ('unreviewed', 'accepted', 'rejected', 'corrected')",
            name="ck_knowledge_claims_review",
        ),
    )
    op.create_index("ix_knowledge_claims_source", "knowledge_claims", ["source_id"])
    op.create_index("ix_knowledge_claims_run", "knowledge_claims", ["run_id"])


def downgrade() -> None:
    op.drop_table("knowledge_claims")
    op.drop_table("knowledge_claim_runs")
