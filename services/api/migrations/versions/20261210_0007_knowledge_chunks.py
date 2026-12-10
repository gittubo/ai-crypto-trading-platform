"""Knowledge extractions and citable, immutable text chunks with full-text search.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "knowledge_extractions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "source_id",
            sa.BigInteger(),
            sa.ForeignKey(
                "knowledge_sources.id", name="fk_knowledge_extractions_source", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        # e.g. "pypdf/1": a new extractor version produces a new extraction, never edits one.
        sa.Column("extractor", sa.String(50), nullable=False),
        sa.Column("text_sha256", sa.String(64), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("char_count", sa.Integer(), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.UniqueConstraint("source_id", "extractor", name="uq_knowledge_extractions_version"),
    )
    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "extraction_id",
            sa.BigInteger(),
            sa.ForeignKey(
                "knowledge_extractions.id",
                name="fk_knowledge_chunks_extraction",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column(
            "source_id",
            sa.BigInteger(),
            sa.ForeignKey(
                "knowledge_sources.id", name="fk_knowledge_chunks_source", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("char_start", sa.Integer(), nullable=False),
        sa.Column("char_end", sa.Integer(), nullable=False),
        sa.Column("page_start", sa.Integer(), nullable=True),
        sa.Column("page_end", sa.Integer(), nullable=True),
        sa.Column("line_start", sa.Integer(), nullable=False),
        sa.Column("line_end", sa.Integer(), nullable=False),
        sa.Column(
            "search",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('english', text)", persisted=True),
            nullable=False,
        ),
        sa.UniqueConstraint("extraction_id", "ordinal", name="uq_knowledge_chunks_ordinal"),
        sa.CheckConstraint(
            "char_end > char_start AND line_end >= line_start", name="ck_knowledge_chunks_span"
        ),
    )
    op.create_index(
        "ix_knowledge_chunks_search", "knowledge_chunks", ["search"], postgresql_using="gin"
    )
    op.create_index("ix_knowledge_chunks_source", "knowledge_chunks", ["source_id"])
    # Chunks are citation targets: a citation must keep meaning what it meant. Rows may be
    # deleted (with their source) but never rewritten.
    op.execute(
        """
        CREATE FUNCTION knowledge_chunks_reject_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'knowledge_chunks rows are immutable';
        END $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER knowledge_chunks_immutable BEFORE UPDATE ON knowledge_chunks
        FOR EACH ROW EXECUTE FUNCTION knowledge_chunks_reject_update()
        """
    )


def downgrade() -> None:
    op.drop_table("knowledge_chunks")
    op.execute("DROP FUNCTION IF EXISTS knowledge_chunks_reject_update()")
    op.drop_table("knowledge_extractions")
