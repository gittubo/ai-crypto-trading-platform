"""AI drafts of strategy specs from reviewed claims (ADR 0006 §6.4).

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-11

A run records what was asked (the claims, the target strategy, the requester), who
answered (provider, requested and served model, prompt version, input hash, tokens) and
what came of it: at most one new DRAFT version, or the reason none was created.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")
MAX_CLAIMS = 30


def upgrade() -> None:
    op.create_table(
        "strategy_draft_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        # Target: an existing strategy (a new version of it) or the name of a new one.
        sa.Column(
            "strategy_id",
            sa.BigInteger(),
            sa.ForeignKey("strategies.id", name="fk_strategy_draft_runs_strategy"),
            nullable=True,
        ),
        sa.Column("new_strategy_name", sa.String(120), nullable=True),
        sa.Column("claim_ids", postgresql.ARRAY(sa.BigInteger()), nullable=False),
        sa.Column("guidance", sa.Text(), nullable=True),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("requested_model", sa.String(100), nullable=False),
        sa.Column("served_model", sa.String(100), nullable=True),
        sa.Column("prompt_version", sa.String(50), nullable=False),
        sa.Column("effort", sa.String(20), nullable=False),
        sa.Column("input_sha256", sa.String(64), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("model_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("cited_claim_ids", postgresql.ARRAY(sa.BigInteger()), nullable=True),
        sa.Column(
            "version_id",
            sa.BigInteger(),
            sa.ForeignKey("strategy_versions.id", name="fk_strategy_draft_runs_version"),
            nullable=True,
            unique=True,
        ),
        # Why no version was created: validation errors, a refusal, a duplicate spec.
        sa.Column("outcome_detail", sa.Text(), nullable=True),
        sa.Column(
            "requested_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_strategy_draft_runs_principal"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.Column("started_at", TZ, nullable=True),
        sa.Column("finished_at", TZ, nullable=True),
        sa.CheckConstraint(
            "(strategy_id IS NULL) <> (new_strategy_name IS NULL)",
            name="ck_strategy_draft_runs_target",
        ),
        sa.CheckConstraint(
            f"cardinality(claim_ids) BETWEEN 1 AND {MAX_CLAIMS}",
            name="ck_strategy_draft_runs_claims",
        ),
        sa.CheckConstraint(
            "guidance IS NULL OR length(guidance) <= 1000", name="ck_strategy_draft_runs_guidance"
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'rejected', 'failed')",
            name="ck_strategy_draft_runs_status",
        ),
        # Only a successful run has a version, and every successful run has one.
        sa.CheckConstraint(
            "(status = 'succeeded') = (version_id IS NOT NULL)",
            name="ck_strategy_draft_runs_version",
        ),
    )
    op.create_index("ix_strategy_draft_runs_strategy", "strategy_draft_runs", ["strategy_id"])


def downgrade() -> None:
    op.drop_table("strategy_draft_runs")
