"""Authentication: principals, owner credentials, sessions, agent tokens (ADR 0005).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "principals",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.Column("disabled_at", TZ, nullable=True),
        sa.UniqueConstraint("name", name="uq_principals_name"),
        sa.CheckConstraint("kind IN ('owner', 'agent', 'system')", name="ck_principals_kind"),
    )
    # Personal-first product: exactly one owner. Multi-user is a later, reviewed change.
    op.create_index(
        "uq_principals_single_owner",
        "principals",
        ["kind"],
        unique=True,
        postgresql_where=sa.text("kind = 'owner'"),
    )

    op.create_table(
        "owner_credentials",
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_owner_credentials_principal"),
            primary_key=True,
        ),
        sa.Column("password_hash", sa.Text(), nullable=False),
        # AES-GCM ciphertext (app.core.crypto.SecretBox), bound to the principal id.
        sa.Column("totp_secret_enc", sa.Text(), nullable=False),
        # Highest TOTP time step accepted so far: a code can never be used twice.
        sa.Column("totp_last_step", sa.BigInteger(), nullable=True),
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("locked_until", TZ, nullable=True),
        sa.Column("password_changed_at", TZ, nullable=False, server_default=NOW),
        sa.CheckConstraint("password_hash LIKE '$argon2id$%'", name="ck_owner_password_argon2id"),
        sa.CheckConstraint("totp_secret_enc LIKE 'v1:%'", name="ck_owner_totp_encrypted"),
    )

    op.create_table(
        "sessions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("token_hash", sa.LargeBinary(32), nullable=False),
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_sessions_principal"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.Column("last_seen_at", TZ, nullable=False, server_default=NOW),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("revoked_at", TZ, nullable=True),
        sa.Column("user_agent", sa.String(300), nullable=True),
        sa.Column("client_ip", postgresql.INET(), nullable=True),
        sa.UniqueConstraint("token_hash", name="uq_sessions_token_hash"),
        sa.CheckConstraint("octet_length(token_hash) = 32", name="ck_sessions_token_hash_len"),
    )
    op.create_index("ix_sessions_principal", "sessions", ["principal_id"])

    op.create_table(
        "agent_tokens",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_agent_tokens_principal"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.LargeBinary(32), nullable=False),
        # Non-secret prefix shown in listings so a token can be identified and revoked.
        sa.Column("token_prefix", sa.String(16), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.String(50)), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("revoked_at", TZ, nullable=True),
        sa.Column("last_used_at", TZ, nullable=True),
        sa.UniqueConstraint("token_hash", name="uq_agent_tokens_token_hash"),
        sa.UniqueConstraint("token_prefix", name="uq_agent_tokens_prefix"),
        sa.CheckConstraint("cardinality(scopes) > 0", name="ck_agent_tokens_scopes"),
        sa.CheckConstraint("expires_at > created_at", name="ck_agent_tokens_expiry"),
    )


def downgrade() -> None:
    op.drop_table("agent_tokens")
    op.drop_index("ix_sessions_principal", table_name="sessions")
    op.drop_table("sessions")
    op.drop_table("owner_credentials")
    op.drop_index("uq_principals_single_owner", table_name="principals")
    op.drop_table("principals")
