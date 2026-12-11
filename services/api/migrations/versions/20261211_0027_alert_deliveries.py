"""Alert deliveries: which alerts a notification channel has sent (ADR 0010 §12, D11).

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-11

One row per alert and channel, written once the channel accepted the message. Append-only:
a delivery that happened cannot be undone, and the alert itself stays the record.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)

GUARD: Final = """
CREATE FUNCTION alert_deliveries_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'alert_deliveries: append-only (% refused)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""


def upgrade() -> None:
    op.create_table(
        "alert_deliveries",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "alert_id",
            sa.BigInteger(),
            sa.ForeignKey("alerts.id", name="fk_alert_deliveries_alert"),
            nullable=False,
        ),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("delivered_at", TZ, nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("channel IN ('telegram')", name="ck_alert_deliveries_channel"),
        sa.UniqueConstraint("alert_id", "channel", name="uq_alert_deliveries_once"),
    )
    op.execute(GUARD)
    op.execute(
        "CREATE TRIGGER alert_deliveries_no_update_delete BEFORE UPDATE OR DELETE "
        "ON alert_deliveries FOR EACH ROW EXECUTE FUNCTION alert_deliveries_append_only()"
    )
    op.execute(
        "CREATE TRIGGER alert_deliveries_no_truncate BEFORE TRUNCATE ON alert_deliveries "
        "FOR EACH STATEMENT EXECUTE FUNCTION alert_deliveries_append_only()"
    )


def downgrade() -> None:
    op.drop_table("alert_deliveries")
    op.execute("DROP FUNCTION IF EXISTS alert_deliveries_append_only()")
