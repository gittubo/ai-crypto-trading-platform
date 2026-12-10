"""Knowledge sources with provenance and permission metadata (ADR 0005 §2).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "knowledge_sources",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("source_kind", sa.String(20), nullable=False),
        sa.Column("media_type", sa.String(100), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=True),
        sa.Column("blob_sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        # Provenance: who made it, where it came from.
        sa.Column("author", sa.String(200), nullable=True),
        sa.Column("acquired_from", sa.String(500), nullable=True),
        # Permissions (blueprint §4.3, finding A15): the owner's attestation of rights.
        sa.Column("rights_basis", sa.String(30), nullable=False),
        sa.Column("rights_note", sa.Text(), nullable=True),
        # Owner consent to send excerpts of this source to the external LLM provider.
        sa.Column("allow_ai_processing", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="uploaded"),
        sa.Column("status_detail", sa.Text(), nullable=True),
        sa.Column(
            "uploaded_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_knowledge_sources_uploaded_by"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.Column("updated_at", TZ, nullable=False, server_default=NOW),
        sa.UniqueConstraint("blob_sha256", name="uq_knowledge_sources_blob"),
        sa.CheckConstraint(
            "source_kind IN ('pdf', 'text', 'markdown', 'audio', 'video')",
            name="ck_knowledge_sources_kind",
        ),
        sa.CheckConstraint(
            "rights_basis IN ('own_work', 'licensed_personal_use', 'public_domain', "
            "'open_license', 'permission_granted')",
            name="ck_knowledge_sources_rights",
        ),
        sa.CheckConstraint(
            "status IN ('uploaded', 'extracting', 'extracted', 'failed')",
            name="ck_knowledge_sources_status",
        ),
        sa.CheckConstraint("blob_sha256 ~ '^[0-9a-f]{64}$'", name="ck_knowledge_sources_sha"),
        sa.CheckConstraint("size_bytes > 0", name="ck_knowledge_sources_size"),
    )


def downgrade() -> None:
    op.drop_table("knowledge_sources")
