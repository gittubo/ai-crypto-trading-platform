"""Paper accounts: the register, an account on every trading record, version binding
(plan PH-2A, revision 1.43; D-A1 to D-A3).

``paper_accounts`` has two rows. ``legacy`` is the account that existed before this
migration: every existing row belongs to it. ``protective_halt`` is new and has no rows.

* **Every trading record names its account**, and the name never changes. The column is
  added with the constant ``legacy`` as its default and the default is then dropped, so no
  row is rewritten by an UPDATE, no guard is switched off, and a writer that forgets the
  account is refused.
* **Records of different accounts are never linked.** ``paper_account_refs`` compares each
  new row with the rows it refers to: an order with its version, risk check and entry, a
  fill with its order, and so on.
* **A strategy version is bound to one account for good.** The ``legacy`` account takes no
  new version. A new version starts as a draft, and its venue profile is fixed too.
* ``derived_from_version_id`` records that a new strategy began as a copy of a version of
  another one. It is for display and audit; no evidence, allocation or risk query reads it.
* Balances (``paper_account_snapshots``) and risk policies are read as one series until
  they are kept per account (PH-2B, PH-4), so only ``legacy`` may have them.

The ``legacy`` account's quote currency is the one its snapshots are in, so the register
does not repeat it.

The downgrade refuses if any row belongs to another account: dropping the column would put
it in ``legacy``.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VERSIONS: Final = "strategy_versions"
RECORDS: Final = (
    "risk_policies",
    "paper_account_snapshots",
    "strategy_allocations",
    "risk_checks",
    "orders",
    "order_events",
    "fills",
    "paper_venue_orders",
    "paper_venue_fills",
)

REFS: Final = """
CREATE FUNCTION paper_account_refs() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    refs text[];
    other text;
BEGIN
    CASE TG_TABLE_NAME
    WHEN 'orders' THEN
        refs := ARRAY[
            (SELECT account_id FROM strategy_versions WHERE id = NEW.version_id),
            (SELECT v.account_id FROM trade_decisions d
                JOIN strategy_versions v ON v.id = d.version_id WHERE d.id = NEW.decision_id),
            (SELECT account_id FROM risk_checks WHERE id = NEW.risk_check_id),
            (SELECT account_id FROM orders WHERE id = NEW.parent_order_id),
            (SELECT account_id FROM orders WHERE client_order_id = NEW.one_cancels_other),
            (SELECT account_id FROM paper_venue_orders
                WHERE client_order_id = NEW.client_order_id)];
    WHEN 'order_events', 'fills' THEN
        refs := ARRAY[(SELECT account_id FROM orders WHERE id = NEW.order_id)];
    WHEN 'strategy_allocations' THEN
        refs := ARRAY[(SELECT account_id FROM strategy_versions WHERE id = NEW.version_id)];
    WHEN 'risk_checks' THEN
        refs := ARRAY[
            (SELECT v.account_id FROM trade_decisions d
                JOIN strategy_versions v ON v.id = d.version_id WHERE d.id = NEW.decision_id),
            (SELECT account_id FROM risk_policies WHERE id = NEW.policy_id),
            (SELECT account_id FROM paper_account_snapshots
                WHERE id = NEW.account_snapshot_id)];
    WHEN 'paper_account_snapshots' THEN
        refs := ARRAY['legacy', (SELECT account_id FROM fills WHERE id = NEW.fill_id)];
    WHEN 'risk_policies' THEN
        refs := ARRAY['legacy'];
    WHEN 'paper_venue_orders' THEN
        refs := ARRAY[
            (SELECT account_id FROM orders WHERE client_order_id = NEW.client_order_id),
            (SELECT account_id FROM paper_venue_orders
                WHERE client_order_id = NEW.one_cancels_other)];
    WHEN 'paper_venue_fills' THEN
        refs := ARRAY[(SELECT account_id FROM paper_venue_orders
            WHERE client_order_id = NEW.client_order_id)];
    END CASE;
    FOREACH other IN ARRAY refs LOOP
        IF other <> NEW.account_id THEN
            RAISE EXCEPTION '%: a row of account % may not refer to account %',
                TG_TABLE_NAME, NEW.account_id, other USING ERRCODE = 'check_violation';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$;
"""

BINDING: Final = """
CREATE FUNCTION strategy_versions_binding() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM paper_accounts
               WHERE account_id = NEW.account_id AND accounting_model = 'legacy') THEN
        RAISE EXCEPTION 'strategy_versions: account % takes no new versions', NEW.account_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.state <> 'draft' THEN
        RAISE EXCEPTION 'strategy_versions: a new version starts as a draft, not %', NEW.state
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;
"""

REGISTER: Final = """
CREATE FUNCTION paper_accounts_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'paper_accounts: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""


def _versions_guard(new: str = "", old: str = "") -> str:
    """``strategy_versions_guard_update`` as in 0012, with more columns that never change."""
    return f"""
        CREATE OR REPLACE FUNCTION strategy_versions_guard_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            latest strategy_transitions%ROWTYPE;
        BEGIN
            IF (NEW.id, NEW.strategy_id, NEW.number, NEW.parent_id, NEW.spec_version,
                NEW.spec, NEW.spec_hash, NEW.rationale, NEW.diff, NEW.created_by,
                NEW.created_at{new})
               IS DISTINCT FROM
               (OLD.id, OLD.strategy_id, OLD.number, OLD.parent_id, OLD.spec_version,
                OLD.spec, OLD.spec_hash, OLD.rationale, OLD.diff, OLD.created_by,
                OLD.created_at{old})
            THEN
                RAISE EXCEPTION 'strategy versions are immutable: create a new version'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF NEW.state IS DISTINCT FROM OLD.state THEN
                SELECT * INTO latest FROM strategy_transitions
                WHERE version_id = NEW.id ORDER BY id DESC LIMIT 1;
                IF latest.id IS NULL OR latest.from_state <> OLD.state
                   OR latest.to_state <> NEW.state THEN
                    RAISE EXCEPTION 'state % -> % has no matching transition record',
                        OLD.state, NEW.state
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
        """  # noqa: S608 - fixed text, no input


ASKED_0025: Final = (
    "client_order_id, venue, purpose, decision_id, risk_check_id, version_id, instrument, "
    "side, order_type, quantity, limit_price, stop_price, not_before, expires_at, costs, "
    "created_at, parent_order_id, one_cancels_other"
)
TERMINAL: Final = "'filled', 'cancelled', 'rejected', 'expired'"


def _orders_guard(asked: str) -> str:
    """``orders_guard`` as in 0025, with ``asked`` as the columns that never change."""
    new = ", ".join(f"NEW.{c.strip()}" for c in asked.split(","))
    old = ", ".join(f"OLD.{c.strip()}" for c in asked.split(","))
    return f"""
CREATE OR REPLACE FUNCTION orders_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION 'orders: % is not allowed', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF ({new}) IS DISTINCT FROM ({old}) THEN
        RAISE EXCEPTION 'orders: what was asked cannot change'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.state IN ({TERMINAL}) THEN
        RAISE EXCEPTION 'orders: a % order cannot change', OLD.state
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.filled_quantity < OLD.filled_quantity
       OR NEW.submit_attempts < OLD.submit_attempts THEN
        RAISE EXCEPTION 'orders: fills and send attempts never go down'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


VENUE_ASKED: Final = (
    "client_order_id, venue_order_id, instrument, side, order_type, quantity, limit_price, "
    "stop_price, not_before, expires_at, costs, created_at, one_cancels_other"
)
_VENUE_NEW: Final = ", ".join(f"NEW.{c.strip()}" for c in VENUE_ASKED.split(","))
_VENUE_OLD: Final = ", ".join(f"OLD.{c.strip()}" for c in VENUE_ASKED.split(","))
# Without the second rule a sell could be turned into a buy, past every check of new buys.
VENUE_ACCOUNT: Final = f"""
            IF NEW.account_id IS DISTINCT FROM OLD.account_id THEN
                RAISE EXCEPTION 'paper_venue_orders: an order never changes account'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF ({_VENUE_NEW}) IS DISTINCT FROM ({_VENUE_OLD}) THEN
                RAISE EXCEPTION 'paper_venue_orders: what was asked cannot change'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;"""


def _venue_guard(account: str = "") -> str:
    """``paper_venue_orders_guard`` as in 0023, with the ``account`` rule."""
    return f"""
        CREATE OR REPLACE FUNCTION paper_venue_orders_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'UPDATE' THEN
                RAISE EXCEPTION 'paper_venue_orders: % is not allowed', TG_OP
                    USING ERRCODE = 'insufficient_privilege';
            END IF;{account}
            IF OLD.status <> 'open' OR NEW.filled_quantity < OLD.filled_quantity THEN
                RAISE EXCEPTION 'paper_venue_orders: only an open order changes, forwards'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        """


def _constant(table: str, column: sa.Column[str]) -> None:
    """Add a mandatory column holding its default on every existing row, then drop the
    default. Neither step fires a row trigger or rewrites a row."""
    op.add_column(table, column)
    op.alter_column(table, column.name, server_default=None)


def upgrade() -> None:
    op.create_table(
        "paper_accounts",
        sa.Column("account_id", sa.String(32), primary_key=True),
        sa.Column("accounting_model", sa.String(20), nullable=False),
        sa.Column("entries_state", sa.String(12), nullable=False),
        sa.Column("quote_currency", sa.String(10), nullable=True),
        sa.Column("venue_account", sa.String(32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("venue_account", name="uq_paper_accounts_venue_account"),
        sa.CheckConstraint("account_id ~ '^[a-z][a-z0-9_]{0,31}$'", name="ck_paper_accounts_id"),
        sa.CheckConstraint(
            "accounting_model IN ('legacy', 'protective_halt')", name="ck_paper_accounts_model"
        ),
        # The one legacy account keeps its name: rules and code know it by both.
        sa.CheckConstraint(
            "(accounting_model = 'legacy') = (account_id = 'legacy')",
            name="ck_paper_accounts_legacy",
        ),
        sa.CheckConstraint(
            "entries_state IN ('open', 'inert')", name="ck_paper_accounts_entries_state"
        ),
        sa.CheckConstraint(
            "(accounting_model = 'legacy') = (quote_currency IS NULL)",
            name="ck_paper_accounts_quote_currency",
        ),
    )
    op.execute(
        "INSERT INTO paper_accounts "
        "(account_id, accounting_model, entries_state, quote_currency, venue_account) VALUES "
        "('legacy', 'legacy', 'open', NULL, 'legacy'), "
        "('protective_halt', 'protective_halt', 'inert', 'USD', 'protective_halt')"
    )
    op.execute(REGISTER)
    op.execute(
        "CREATE TRIGGER paper_accounts_guard_rows BEFORE INSERT OR UPDATE OR DELETE "
        "ON paper_accounts FOR EACH ROW EXECUTE FUNCTION paper_accounts_guard()"
    )
    op.execute(
        "CREATE TRIGGER paper_accounts_no_truncate BEFORE TRUNCATE "
        "ON paper_accounts FOR EACH STATEMENT EXECUTE FUNCTION paper_accounts_guard()"
    )

    for table in (VERSIONS, *RECORDS):
        _constant(
            table,
            sa.Column(
                "account_id",
                sa.String(32),
                sa.ForeignKey("paper_accounts.account_id", name=f"fk_{table}_paper_account"),
                nullable=False,
                server_default="legacy",
            ),
        )
    _constant(
        VERSIONS,
        sa.Column("venue_profile", sa.String(20), nullable=False, server_default="legacy_paper"),
    )
    op.add_column(
        VERSIONS,
        sa.Column(
            "derived_from_version_id",
            sa.BigInteger(),
            sa.ForeignKey("strategy_versions.id", name="fk_strategy_versions_derived_from"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_strategy_versions_venue_profile",
        VERSIONS,
        "CASE WHEN account_id = 'legacy' THEN venue_profile = 'legacy_paper' "
        "ELSE venue_profile IN ('conservative', 'atomic_oco') END",
    )
    # Only a new strategy is derived from another one's version; a later version has a parent.
    op.create_check_constraint(
        "ck_strategy_versions_derived_from",
        VERSIONS,
        "derived_from_version_id IS NULL OR parent_id IS NULL",
    )

    op.execute(
        _versions_guard(
            ",\n                NEW.account_id, NEW.venue_profile, NEW.derived_from_version_id",
            ",\n                OLD.account_id, OLD.venue_profile, OLD.derived_from_version_id",
        )
    )
    op.execute(_orders_guard(ASKED_0025 + ", account_id"))
    op.execute(_venue_guard(VENUE_ACCOUNT))
    op.execute(BINDING)
    op.execute(
        "CREATE TRIGGER strategy_versions_binding BEFORE INSERT ON strategy_versions "
        "FOR EACH ROW EXECUTE FUNCTION strategy_versions_binding()"
    )
    op.execute(REFS)
    for table in RECORDS:
        op.execute(
            f"CREATE TRIGGER {table}_account_refs BEFORE INSERT ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION paper_account_refs()"
        )


def downgrade() -> None:
    # Locked first, so no row can arrive between the check and the change.
    tables = (VERSIONS, *RECORDS)
    op.execute(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE")
    for table in tables:
        found = op.get_bind().scalar(
            sa.text(f"SELECT count(*) FROM {table} WHERE account_id <> 'legacy'")  # noqa: S608
        )
        if found:
            raise RuntimeError(
                f"{table} holds {found} row(s) of another account; the downgrade would put "
                "them in the legacy account"
            )
    for table in RECORDS:
        op.execute(f"DROP TRIGGER {table}_account_refs ON {table}")
    op.execute("DROP FUNCTION paper_account_refs()")
    op.execute("DROP TRIGGER strategy_versions_binding ON strategy_versions")
    op.execute("DROP FUNCTION strategy_versions_binding()")
    op.execute(_versions_guard())
    op.execute(_orders_guard(ASKED_0025))
    op.execute(_venue_guard())
    op.drop_constraint("ck_strategy_versions_derived_from", VERSIONS)
    op.drop_constraint("ck_strategy_versions_venue_profile", VERSIONS)
    op.drop_column(VERSIONS, "derived_from_version_id")
    op.drop_column(VERSIONS, "venue_profile")
    for table in tables:
        op.drop_column(table, "account_id")
    op.drop_table("paper_accounts")
    op.execute("DROP FUNCTION paper_accounts_guard()")
