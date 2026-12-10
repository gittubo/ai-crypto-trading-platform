"""Chunk embeddings in pgvector, one row per (chunk, model).

Creating the ``vector`` extension needs a superuser (or a database owner on a server
where the extension is trusted). The compose and CI databases run as a superuser; any
other server must have it created once by an administrator. The downgrade leaves the
extension in place: other objects may use it.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(
        """
        CREATE TABLE knowledge_chunk_embeddings (
            chunk_id BIGINT NOT NULL
                CONSTRAINT fk_knowledge_chunk_embeddings_chunk
                REFERENCES knowledge_chunks (id) ON DELETE CASCADE,
            model VARCHAR(200) NOT NULL,
            embedding vector(384) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT pk_knowledge_chunk_embeddings PRIMARY KEY (chunk_id, model)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_knowledge_chunk_embeddings_hnsw ON knowledge_chunk_embeddings "
        "USING hnsw (embedding vector_cosine_ops)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE knowledge_chunk_embeddings")
