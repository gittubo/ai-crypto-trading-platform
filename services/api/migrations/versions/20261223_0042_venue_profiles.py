"""Venue profiles: every paper record names its own, and the venue's cash (plan PH-2B).

Revision ID: 0042
Revises: 0041

* Orders, fills, account snapshots and the paper venue's orders and fills carry
  ``venue_profile`` and ``profile_version``. The database derives both: an order's profile is
  its strategy version's, a fill's is its order's, and what belongs to no order has its
  account's. A row that claims another profile is refused, and no label ever changes.
  Every existing row is ``legacy_paper`` version 2, whose behaviour is what it was made
  under: version 2 differs from 1 only while an account is paused, and none was before 0040.
* ``paper_venue_cash`` is the money the paper venue holds for an account, append-only. It
  starts empty, so the venue refuses every buy of the new account (M10). The only source it
  accepts yet is ``fixture``, for tests; it takes none for an inert account or the legacy one,
  whose cash the venue has never known.

The downgrade refuses while there is a row that the previous revision could not tell apart.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0042"
down_revision: str | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CASH: Final = "paper_venue_cash"
RECORDS: Final = (
    "orders",
    "fills",
    "paper_account_snapshots",
    "paper_venue_orders",
    "paper_venue_fills",
)

# The version new records are made under. A new version of a profile is a new migration.
VERSION: Final = """
CREATE FUNCTION paper_profile_version(profile text) RETURNS integer
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE profile WHEN 'legacy_paper' THEN 2
                        WHEN 'conservative' THEN 1
                        WHEN 'atomic_oco' THEN 1 END
$$;
"""

LABEL: Final = """
CREATE FUNCTION paper_profile_label() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    profile text;
    version integer;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (NEW.venue_profile, NEW.profile_version)
            IS DISTINCT FROM (OLD.venue_profile, OLD.profile_version) THEN
            RAISE EXCEPTION '%: the venue profile of a record never changes', TG_TABLE_NAME
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    CASE TG_TABLE_NAME
    WHEN 'orders' THEN
        SELECT v.venue_profile INTO profile FROM strategy_versions v WHERE v.id = NEW.version_id;
    WHEN 'fills' THEN
        SELECT o.venue_profile, o.profile_version INTO profile, version
            FROM orders o WHERE o.id = NEW.order_id;
    WHEN 'paper_account_snapshots' THEN
        SELECT f.venue_profile, f.profile_version INTO profile, version
            FROM fills f WHERE f.id = NEW.fill_id;
    WHEN 'paper_venue_orders' THEN
        SELECT o.venue_profile, o.profile_version INTO profile, version
            FROM orders o WHERE o.client_order_id = NEW.client_order_id;
    WHEN 'paper_venue_fills' THEN
        SELECT o.venue_profile, o.profile_version INTO profile, version
            FROM paper_venue_orders o WHERE o.client_order_id = NEW.client_order_id;
    END CASE;
    IF profile IS NULL THEN
        -- Of no order of ours: a deposit, a mark, or an order only the venue knows.
        SELECT CASE accounting_model WHEN 'legacy' THEN 'legacy_paper' ELSE 'conservative' END
            INTO profile FROM paper_accounts WHERE account_id = NEW.account_id;
    END IF;
    version := coalesce(version, paper_profile_version(profile));
    IF coalesce(NEW.venue_profile, profile) IS DISTINCT FROM profile
        OR coalesce(NEW.profile_version, version) IS DISTINCT FROM version THEN
        RAISE EXCEPTION '%: a record made under % version % may not be labelled % version %',
            TG_TABLE_NAME, profile, version, NEW.venue_profile, NEW.profile_version
            USING ERRCODE = 'check_violation';
    END IF;
    NEW.venue_profile := profile;
    NEW.profile_version := version;
    RETURN NEW;
END;
$$;
"""

CASH_GUARD: Final = """
CREATE FUNCTION paper_venue_cash_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    owner paper_accounts%ROWTYPE;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'paper_venue_cash is append-only: % is not allowed', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO owner FROM paper_accounts WHERE account_id = NEW.account_id;
    IF owner.accounting_model = 'legacy' OR owner.entries_state = 'inert' THEN
        RAISE EXCEPTION 'paper_venue_cash: account % takes no venue cash', NEW.account_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.asset IS DISTINCT FROM owner.quote_currency THEN
        RAISE EXCEPTION 'paper_venue_cash: account % is in %, not %',
            NEW.account_id, owner.quote_currency, NEW.asset USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.execute(VERSION)
    for table in RECORDS:
        # A constant default labels the existing rows without rewriting an append-only one.
        for column in (
            sa.Column(
                "venue_profile", sa.String(20), nullable=False, server_default="legacy_paper"
            ),
            sa.Column("profile_version", sa.Integer(), nullable=False, server_default="2"),
        ):
            op.add_column(table, column)
            op.alter_column(table, column.name, server_default=None)
    op.execute(LABEL)
    for table in RECORDS:
        op.execute(
            f"CREATE TRIGGER {table}_profile BEFORE INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION paper_profile_label()"
        )

    op.create_table(
        CASH,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "account_id",
            sa.String(32),
            sa.ForeignKey("paper_accounts.account_id", name=f"fk_{CASH}_paper_account"),
            nullable=False,
        ),
        sa.Column("asset", sa.String(10), nullable=False),
        sa.Column("amount", sa.Numeric(38, 18), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount > 0 AND amount < 'Infinity'", name=f"ck_{CASH}_amount"),
        sa.CheckConstraint("source = 'fixture'", name=f"ck_{CASH}_source"),
    )
    op.create_index(f"ix_{CASH}_account", CASH, ["account_id"])
    op.execute(CASH_GUARD)
    op.execute(
        f"CREATE TRIGGER {CASH}_guard_rows BEFORE INSERT OR UPDATE OR DELETE ON {CASH} "
        f"FOR EACH ROW EXECUTE FUNCTION {CASH}_guard()"
    )
    op.execute(
        f"CREATE TRIGGER {CASH}_no_truncate BEFORE TRUNCATE ON {CASH} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {CASH}_guard()"
    )


def downgrade() -> None:
    # Locked first, so no row can arrive between the check and the change.
    op.execute(f"LOCK TABLE {', '.join((*RECORDS, CASH))} IN ACCESS EXCLUSIVE MODE")
    for table, condition in (
        *((t, "venue_profile <> 'legacy_paper' OR profile_version <> 2") for t in RECORDS),
        (CASH, "true"),
    ):
        found = op.get_bind().scalar(
            sa.text(f"SELECT count(*) FROM {table} WHERE {condition}")  # noqa: S608
        )
        if found:
            raise RuntimeError(f"{table} holds {found} row(s) that this downgrade would lose")
    op.drop_table(CASH)
    op.execute(f"DROP FUNCTION {CASH}_guard()")
    for table in RECORDS:
        op.execute(f"DROP TRIGGER {table}_profile ON {table}")
        op.drop_column(table, "profile_version")
        op.drop_column(table, "venue_profile")
    op.execute("DROP FUNCTION paper_profile_label()")
    op.execute("DROP FUNCTION paper_profile_version(text)")
