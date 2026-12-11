"""Alerts: durable records first, notifications second (ADR 0010 §10, plan A12 and D11).

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-11

An alert is raised by a system principal (the execution service) when something it checks
does not add up. A *halting* alert stops every new order until the owner acknowledges it:
``ensure_trading_allowed`` reads this table beside the kill switch. The same problem seen
again while its alert is open counts as another occurrence of that alert, not a new one
(``dedupe_key``, unique among unacknowledged alerts).

The trigger allows only these changes:
- a system principal inserts an alert, with the severity and halting its kind has;
- while an alert is open, its occurrences go up and ``last_seen_at`` moves forward;
- the owner acknowledges it once, with a note.
Nothing else changes, and nothing is deleted.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
# Each kind has one severity, and whether it halts trading is part of the kind: no caller
# can raise an order mismatch that lets trading go on.
KINDS: Final = (
    "('order_mismatch', 'critical', true), ('unknown_venue_order', 'critical', true), "
    "('holdings_mismatch', 'critical', true), ('reconciliation_failed', 'critical', true), "
    "('unprotected_position', 'warning', false)"
)

GUARD: Final = """
CREATE FUNCTION alerts_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    actor_kind text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        SELECT kind INTO actor_kind FROM principals
            WHERE id = NEW.raised_by AND disabled_at IS NULL;
        IF actor_kind IS DISTINCT FROM 'system' THEN
            RAISE EXCEPTION 'alerts: only a system service raises alerts'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NEW.acknowledged_at IS NOT NULL OR NEW.acknowledged_by IS NOT NULL
           OR NEW.ack_note IS NOT NULL OR NEW.occurrences <> 1
           OR NEW.last_seen_at <> NEW.raised_at THEN
            RAISE EXCEPTION 'alerts: a new alert is open and seen once'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION 'alerts: % is not allowed', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF (NEW.id, NEW.kind, NEW.severity, NEW.halts, NEW.subject, NEW.detail, NEW.dedupe_key,
        NEW.raised_by, NEW.raised_at)
       IS DISTINCT FROM
       (OLD.id, OLD.kind, OLD.severity, OLD.halts, OLD.subject, OLD.detail, OLD.dedupe_key,
        OLD.raised_by, OLD.raised_at) THEN
        RAISE EXCEPTION 'alerts: what was raised cannot change'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.acknowledged_at IS NOT NULL THEN
        RAISE EXCEPTION 'alerts: an acknowledged alert cannot change'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.acknowledged_at IS NULL THEN
        -- Seen again while open.
        IF NEW.acknowledged_by IS NOT NULL OR NEW.ack_note IS NOT NULL
           OR NEW.occurrences <= OLD.occurrences OR NEW.last_seen_at < OLD.last_seen_at THEN
            RAISE EXCEPTION 'alerts: an open alert only counts another occurrence'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    -- Acknowledged.
    SELECT kind INTO actor_kind FROM principals
        WHERE id = NEW.acknowledged_by AND disabled_at IS NULL;
    IF actor_kind IS DISTINCT FROM 'owner' THEN
        RAISE EXCEPTION 'alerts: only the owner acknowledges an alert'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF (NEW.occurrences, NEW.last_seen_at) IS DISTINCT FROM (OLD.occurrences, OLD.last_seen_at)
       OR NEW.ack_note IS NULL OR NEW.acknowledged_at < OLD.last_seen_at THEN
        RAISE EXCEPTION 'alerts: an acknowledgement sets who, when and a note, nothing else'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.create_table(
        "alerts",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("severity", sa.String(10), nullable=False),
        sa.Column("halts", sa.Boolean(), nullable=False),
        sa.Column("subject", sa.String(200), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("dedupe_key", sa.String(300), nullable=False),
        sa.Column(
            "raised_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_alerts_raised_by"),
            nullable=False,
        ),
        sa.Column("raised_at", TZ, nullable=False),
        sa.Column("last_seen_at", TZ, nullable=False),
        sa.Column("occurrences", sa.Integer(), nullable=False),
        sa.Column("acknowledged_at", TZ, nullable=True),
        sa.Column(
            "acknowledged_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_alerts_acknowledged_by"),
            nullable=True,
        ),
        sa.Column("ack_note", sa.Text(), nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(f"(kind, severity, halts) IN ({KINDS})", name="ck_alerts_kind"),
        sa.CheckConstraint(
            "char_length(subject) BETWEEN 1 AND 200 AND char_length(detail) BETWEEN 1 AND 2000 "
            "AND char_length(dedupe_key) BETWEEN 1 AND 300",
            name="ck_alerts_text",
        ),
        sa.CheckConstraint(
            "coalesce((acknowledged_at IS NULL) = (acknowledged_by IS NULL), false) "
            "AND coalesce((acknowledged_at IS NULL) = (ack_note IS NULL), false) "
            "AND coalesce(char_length(ack_note) BETWEEN 1 AND 2000, true)",
            name="ck_alerts_ack",
        ),
        sa.CheckConstraint("occurrences >= 1 AND last_seen_at >= raised_at", name="ck_alerts_seen"),
    )
    # One open alert per problem: seeing it again counts an occurrence.
    op.create_index(
        "uq_alerts_open",
        "alerts",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text("acknowledged_at IS NULL"),
    )
    # What ensure_trading_allowed reads before every order.
    op.create_index(
        "ix_alerts_halting",
        "alerts",
        ["id"],
        postgresql_where=sa.text("halts AND acknowledged_at IS NULL"),
    )
    op.execute(GUARD)
    op.execute(
        "CREATE TRIGGER alerts_guard_rows BEFORE INSERT OR UPDATE OR DELETE ON alerts "
        "FOR EACH ROW EXECUTE FUNCTION alerts_guard()"
    )
    op.execute(
        "CREATE TRIGGER alerts_no_truncate BEFORE TRUNCATE ON alerts "
        "FOR EACH STATEMENT EXECUTE FUNCTION alerts_guard()"
    )


def downgrade() -> None:
    op.drop_table("alerts")
    op.execute("DROP FUNCTION IF EXISTS alerts_guard()")
