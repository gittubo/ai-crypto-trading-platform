"""Declared venue capabilities (protective-halt design §2.1; plan PH-1).

``venue_capabilities`` holds what a venue profile declares it can do, one row per venue,
profile and version. It is append-only: a protective action will name the row it relied on,
so a row never changes, and different content needs a new version.

``shared`` and ``attached_to_stop`` describe the paper venue as it has worked since M7. The
check constraint allows any other profile only the values the design lists for it.

Expand-only: one new table, no change to an existing one. The downgrade refuses while the
table holds rows, rather than lose what an action relied on.

Revision ID: 0038
Revises: 0037
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "venue_capabilities"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("venue", sa.String(20), nullable=False),
        sa.Column("profile", sa.String(40), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("capabilities", JSONB(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.UniqueConstraint("venue", "profile", "version", name="uq_venue_capabilities_version"),
        sa.CheckConstraint("version >= 1", name="ck_venue_capabilities_version"),
        sa.CheckConstraint(
            "jsonb_typeof(capabilities) = 'object'", name="ck_venue_capabilities_object"
        ),
        sa.CheckConstraint(
            "profile = 'legacy_paper' OR ("
            "coalesce(capabilities ->> 'sell_reservation', 'independent') = 'independent' AND "
            "coalesce(capabilities ->> 'native_oco', 'none') IN ('none', 'atomic_pair'))",
            name="ck_venue_capabilities_legacy_only",
        ),
    )
    op.execute(
        f"""
        CREATE FUNCTION {TABLE}_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '{TABLE} is append-only: % is not allowed', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$;
        """
    )
    op.execute(
        f"CREATE TRIGGER {TABLE}_no_update_delete BEFORE UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {TABLE}_append_only()"
    )
    op.execute(
        f"CREATE TRIGGER {TABLE}_no_truncate BEFORE TRUNCATE ON {TABLE} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {TABLE}_append_only()"
    )


def downgrade() -> None:
    # Locked first, so no row can arrive between the count and the drop.
    op.execute(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    rows = op.get_bind().execute(sa.text("SELECT count(*) FROM venue_capabilities")).scalar_one()
    if rows:
        raise RuntimeError(f"{TABLE} holds {rows} row(s); the downgrade would lose them")
    op.drop_table(TABLE)
    op.execute(f"DROP FUNCTION {TABLE}_append_only()")
