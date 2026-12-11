"""The kill switch, stored in the database (ADR 0009 §4, plan amendment A4).

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-11

One global switch. Each row is an event, either engage or release; the newest event is the
state, and with no events the switch has never been engaged. Rows are append-only.
- An engage may come from the owner or a system principal (the operator CLI).
- A release may come from the owner only.
- Events must alternate, so the history reads as a clean on/off record.
Engaging never closes positions: v1 knows one handling of open positions, "leave_open".
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CLI_PRINCIPAL = "kill-switch-cli"


def upgrade() -> None:
    op.create_table(
        "kill_switch_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("action", sa.String(10), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("open_positions", sa.String(20), nullable=False),
        sa.Column("via", sa.String(10), nullable=False),
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_kill_switch_events_principal"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("action IN ('engage', 'release')", name="ck_kill_switch_action"),
        sa.CheckConstraint("open_positions IN ('leave_open')", name="ck_kill_switch_positions"),
        sa.CheckConstraint("via IN ('api', 'cli', 'sql')", name="ck_kill_switch_via"),
        sa.CheckConstraint("char_length(reason) BETWEEN 1 AND 2000", name="ck_kill_switch_reason"),
    )
    op.execute(
        """
        CREATE FUNCTION kill_switch_events_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            last_action text;
            actor_kind text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'kill_switch_events is append-only: % is not allowed', TG_OP
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            -- One switch: serialise every change to it.
            PERFORM pg_advisory_xact_lock(hashtext('kill_switch'));
            SELECT kind INTO actor_kind FROM principals
                WHERE id = NEW.principal_id AND disabled_at IS NULL;
            IF actor_kind IS NULL OR actor_kind = 'agent'
               OR (NEW.action = 'release' AND actor_kind <> 'owner') THEN
                RAISE EXCEPTION 'kill_switch_events: % is not allowed for this principal',
                    NEW.action USING ERRCODE = 'insufficient_privilege';
            END IF;
            SELECT action INTO last_action FROM kill_switch_events ORDER BY id DESC LIMIT 1;
            IF NEW.action = coalesce(last_action, 'release') THEN
                RAISE EXCEPTION 'kill_switch_events: the last event was already %', NEW.action
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER kill_switch_events_guard_rows BEFORE INSERT OR UPDATE OR DELETE "
        "ON kill_switch_events FOR EACH ROW EXECUTE FUNCTION kill_switch_events_guard()"
    )
    # TRUNCATE skips row triggers, so it gets its own statement-level guard.
    op.execute(
        "CREATE TRIGGER kill_switch_events_no_truncate BEFORE TRUNCATE "
        "ON kill_switch_events FOR EACH STATEMENT EXECUTE FUNCTION kill_switch_events_guard()"
    )
    op.execute(
        sa.text(
            "INSERT INTO principals (kind, name) VALUES ('system', :n) "
            "ON CONFLICT (name) DO NOTHING"
        ).bindparams(n=CLI_PRINCIPAL)
    )


def downgrade() -> None:
    op.drop_table("kill_switch_events")
    op.execute("DROP FUNCTION IF EXISTS kill_switch_events_guard()")
    # The CLI principal is left in place: audit rows may name it.
