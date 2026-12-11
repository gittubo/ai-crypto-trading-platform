"""Strategy holds: a per-version stop on new exposure (ADR 0011 §2).

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-11

Each row is an event, hold or release, for one strategy version; the newest event for a
version is its state, and a version with no events is not held. Rows are append-only.
- A hold may come from the owner or a system principal (the monitor).
- A release may come from the owner only.
- Events for one version must alternate.
- A monitor hold names the predefined condition that triggered it; an owner event names none.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GUARD: Final = """
CREATE FUNCTION strategy_holds_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    last_action text;
    actor_kind text;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'strategy_holds is append-only: % is not allowed', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Serialise every change to one version's hold.
    PERFORM pg_advisory_xact_lock(hashtext('strategy_hold'), NEW.version_id::int);
    SELECT kind INTO actor_kind FROM principals
        WHERE id = NEW.principal_id AND disabled_at IS NULL;
    IF actor_kind IS NULL OR actor_kind = 'agent'
       OR (NEW.action = 'release' AND actor_kind <> 'owner')
       OR (NEW.source = 'owner' AND actor_kind <> 'owner')
       OR (NEW.source = 'monitor' AND actor_kind <> 'system') THEN
        RAISE EXCEPTION 'strategy_holds: % is not allowed for this principal', NEW.action
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT action INTO last_action FROM strategy_holds
        WHERE version_id = NEW.version_id ORDER BY id DESC LIMIT 1;
    IF NEW.action = coalesce(last_action, 'release') THEN
        RAISE EXCEPTION 'strategy_holds: the last event for this version was already %',
            NEW.action USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.create_table(
        "strategy_holds",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "version_id",
            sa.BigInteger(),
            sa.ForeignKey("strategy_versions.id", name="fk_strategy_holds_version"),
            nullable=False,
        ),
        sa.Column("action", sa.String(10), nullable=False),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("condition", sa.String(64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_strategy_holds_principal"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("action IN ('hold', 'release')", name="ck_strategy_holds_action"),
        sa.CheckConstraint("source IN ('owner', 'monitor')", name="ck_strategy_holds_source"),
        sa.CheckConstraint(
            "(source = 'monitor' AND action = 'hold' AND condition IS NOT NULL "
            "AND condition ~ '^[a-z][a-z0-9_]{0,63}$') "
            "OR (source = 'owner' AND condition IS NULL)",
            name="ck_strategy_holds_condition",
        ),
        sa.CheckConstraint(
            "char_length(reason) BETWEEN 1 AND 2000", name="ck_strategy_holds_reason"
        ),
    )
    op.create_index("ix_strategy_holds_version", "strategy_holds", ["version_id", "id"])
    op.execute(GUARD)
    op.execute(
        "CREATE TRIGGER strategy_holds_guard_rows BEFORE INSERT OR UPDATE OR DELETE "
        "ON strategy_holds FOR EACH ROW EXECUTE FUNCTION strategy_holds_guard()"
    )
    # TRUNCATE skips row triggers, so it gets its own statement-level guard.
    op.execute(
        "CREATE TRIGGER strategy_holds_no_truncate BEFORE TRUNCATE "
        "ON strategy_holds FOR EACH STATEMENT EXECUTE FUNCTION strategy_holds_guard()"
    )


def downgrade() -> None:
    op.drop_table("strategy_holds")
    op.execute("DROP FUNCTION IF EXISTS strategy_holds_guard()")
