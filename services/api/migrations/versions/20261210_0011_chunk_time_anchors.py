"""Time anchors for chunks of transcribed recordings (ADR 0005 §7).

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Adding columns does not fire the row-level immutability trigger; existing chunks
    # (documents) simply have no time span.
    op.add_column("knowledge_chunks", sa.Column("time_start_ms", sa.BigInteger(), nullable=True))
    op.add_column("knowledge_chunks", sa.Column("time_end_ms", sa.BigInteger(), nullable=True))
    op.create_check_constraint(
        "ck_knowledge_chunks_time_span",
        "knowledge_chunks",
        "(time_start_ms IS NULL AND time_end_ms IS NULL) OR "
        "(time_start_ms >= 0 AND time_end_ms >= time_start_ms)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_knowledge_chunks_time_span", "knowledge_chunks")
    op.drop_column("knowledge_chunks", "time_end_ms")
    op.drop_column("knowledge_chunks", "time_start_ms")
