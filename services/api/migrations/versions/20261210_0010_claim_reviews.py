"""Owner review of AI claims: append-only review history, current correction on the claim.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = (
    "'entry_rule', 'exit_rule', 'risk_rule', 'position_sizing', "
    "'indicator', 'market_condition', 'other'"
)


def upgrade() -> None:
    # The AI's original statement and kind stay untouched; the owner's correction sits
    # beside them, so both remain visible.
    op.add_column("knowledge_claims", sa.Column("corrected_statement", sa.Text(), nullable=True))
    op.add_column("knowledge_claims", sa.Column("corrected_kind", sa.String(30), nullable=True))
    op.add_column(
        "knowledge_claims", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        "ck_knowledge_claims_corrected_kind",
        "knowledge_claims",
        f"corrected_kind IS NULL OR corrected_kind IN ({KINDS})",
    )
    op.create_table(
        "knowledge_claim_reviews",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "claim_id",
            sa.BigInteger(),
            # Reviews go with their claim when a source is deleted (ADR 0003 D8).
            sa.ForeignKey("knowledge_claims.id", name="fk_claim_reviews_claim", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("action", sa.String(10), nullable=False),
        sa.Column("statement", sa.Text(), nullable=True),
        sa.Column("kind", sa.String(30), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "reviewed_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_claim_reviews_principal"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "action IN ('accept', 'reject', 'correct')", name="ck_claim_reviews_action"
        ),
    )
    op.create_index("ix_claim_reviews_claim", "knowledge_claim_reviews", ["claim_id"])
    op.execute(
        """
        CREATE FUNCTION knowledge_claim_reviews_reject_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'knowledge_claim_reviews rows are append-only';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER knowledge_claim_reviews_append_only
        BEFORE UPDATE ON knowledge_claim_reviews
        FOR EACH ROW EXECUTE FUNCTION knowledge_claim_reviews_reject_update()
        """
    )


def downgrade() -> None:
    op.drop_table("knowledge_claim_reviews")
    op.execute("DROP FUNCTION IF EXISTS knowledge_claim_reviews_reject_update()")
    op.drop_constraint("ck_knowledge_claims_corrected_kind", "knowledge_claims")
    op.drop_column("knowledge_claims", "reviewed_at")
    op.drop_column("knowledge_claims", "corrected_kind")
    op.drop_column("knowledge_claims", "corrected_statement")
