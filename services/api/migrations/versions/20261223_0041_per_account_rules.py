"""Each paper account under its own locks, balance and risk policy (plan PH-2B, commit 5;
D-A8, D-A12, A17-d, A17-f).

Until now the guards of the balances, allocations, policies and sells read every row as one
account's. Each now reads the rows of the new row's own account only:

* **locks**: ``paper_lock(name, account)`` is the one definition of a per-account lock, for
  the application and the triggers alike. ``risk_checks``, ``orders_sell`` and
  ``paper_account`` are held per account, so one account never waits for the other's pass.
* **balances**: a snapshot follows its own account's newest. An account registered in a
  currency takes no other, and an ``inert`` account takes no balance (PH-4 enrols it).
* **allocations** are counted against their own account's equity.
* **policies** are numbered per account, and one whose quote currency is not its account's is
  refused. The legacy account has no registered currency: sizing refuses a mismatch there, as
  before.
* **sells** are covered by what their own account holds.
* **enablement** needs a policy published for that account. It is refused after that too (M8).

No row is written. The functions are edited in place from their stored text: each change below
must match exactly once, and the downgrade makes the same changes backwards, which restores
the text byte for byte.

The downgrade counts every account as one again, so it refuses while any account but
``legacy`` has a policy, a balance, an allocation, a check or an order.

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0041"
down_revision: str | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _lock(name: str) -> tuple[str, str]:
    return (
        f"PERFORM pg_advisory_xact_lock(hashtext('{name}'));",
        f"PERFORM paper_lock('{name}', NEW.account_id);",
    )


NEWEST: Final = (
    "FROM paper_account_snapshots ORDER BY id DESC LIMIT 1",
    "FROM paper_account_snapshots\n"
    "        WHERE account_id = NEW.account_id ORDER BY id DESC LIMIT 1",
)

BALANCE_RULES: Final = """
    SELECT * INTO register FROM paper_accounts WHERE account_id = NEW.account_id;
    IF register.entries_state = 'inert' THEN
        RAISE EXCEPTION 'paper_account_snapshots: account % takes no balance until it is '
            'enabled', NEW.account_id USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF register.quote_currency <> NEW.quote_currency THEN
        RAISE EXCEPTION 'paper_account_snapshots: account % is in %', NEW.account_id,
            register.quote_currency USING ERRCODE = 'check_violation';
    END IF;"""

# function -> (text before, text after), each found exactly once.
EDITS: Final[dict[str, list[tuple[str, str]]]] = {
    "paper_account_snapshots_guard": [
        ("    f record;\n", "    f record;\n    register paper_accounts%ROWTYPE;\n"),
        (
            _lock("paper_account")[0],
            _lock("paper_account")[1] + BALANCE_RULES,
        ),
        NEWEST,
    ],
    "strategy_allocations_guard": [
        _lock("paper_account"),
        NEWEST,
        (
            "WHERE a.version_id <> NEW.version_id AND v.state <> 'retired'\n",
            "WHERE a.version_id <> NEW.version_id AND v.state <> 'retired'\n"
            "                  AND a.account_id = NEW.account_id\n",
        ),
    ],
    "strategy_allocations_entries": [_lock("paper_account")],
    "orders_sell_guard": [
        _lock("orders_sell"),
        (
            "WHERE o.instrument = NEW.instrument;",
            "WHERE o.instrument = NEW.instrument AND o.account_id = NEW.account_id;",
        ),
        (
            "WHERE instrument = NEW.instrument AND side = 'sell'\n",
            "WHERE instrument = NEW.instrument AND side = 'sell' AND account_id = NEW.account_id\n",
        ),
    ],
    "paper_account_refs": [
        (
            "refs := ARRAY['legacy', (SELECT account_id FROM fills WHERE id = NEW.fill_id)];",
            "refs := ARRAY[(SELECT account_id FROM fills WHERE id = NEW.fill_id)];",
        ),
        ("refs := ARRAY['legacy'];", "refs := ARRAY[]::text[];"),
    ],
    "risk_policies_guard": [
        (
            "            SELECT max(version) INTO newest FROM risk_policies\n"
            "                WHERE environment = NEW.environment;\n",
            """            IF EXISTS (
                SELECT 1 FROM paper_accounts a
                WHERE a.account_id = NEW.account_id AND a.quote_currency IS NOT NULL
                  AND a.quote_currency IS DISTINCT FROM NEW.body ->> 'quote_currency'
            ) THEN
                RAISE EXCEPTION 'risk_policies: the policy is not in the quote currency of '
                    'account %', NEW.account_id USING ERRCODE = 'check_violation';
            END IF;
            SELECT max(version) INTO newest FROM risk_policies
                WHERE environment = NEW.environment AND account_id = NEW.account_id;
""",
        ),
    ],
    "paper_account_enablements_guard": [
        (
            "BEGIN\n    RAISE",
            """BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NOT EXISTS (SELECT 1 FROM risk_policies
                       WHERE id = NEW.risk_policy_id AND account_id = NEW.account_id) THEN
            RAISE EXCEPTION 'paper_account_enablements: account % needs a risk policy '
                'published for it', NEW.account_id USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RAISE""",
        ),
    ],
}

SINGLE_ACCOUNT_TABLES: Final = (
    "risk_policies",
    "paper_account_snapshots",
    "strategy_allocations",
    "risk_checks",
    "orders",
)


def _edit(function: str, edits: Sequence[tuple[str, str]]) -> None:
    body = op.get_bind().scalar(
        sa.text("SELECT pg_get_functiondef(CAST(:f AS regproc))"), {"f": function}
    )
    for old, new in edits:
        if body.count(old) != 1:
            raise RuntimeError(f"{function}() is not the function this migration knows: {old!r}")
        body = body.replace(old, new)
    op.execute(body)


def upgrade() -> None:
    op.execute(
        "CREATE FUNCTION paper_lock(name text, account text) RETURNS void LANGUAGE sql AS $$\n"
        "    SELECT pg_advisory_xact_lock(hashtext(name || ':' || account))\n"
        "$$"
    )
    for function, edits in EDITS.items():
        _edit(function, edits)
    op.drop_constraint("uq_risk_policies_env_version", "risk_policies")
    op.create_unique_constraint(
        "uq_risk_policies_account_version",
        "risk_policies",
        ["account_id", "environment", "version"],
    )
    op.create_index(
        "ix_paper_account_snapshots_account", "paper_account_snapshots", ["account_id", "id"]
    )


def downgrade() -> None:
    conn = op.get_bind()
    op.execute(f"LOCK TABLE {', '.join(SINGLE_ACCOUNT_TABLES)} IN ACCESS EXCLUSIVE MODE")
    for table in SINGLE_ACCOUNT_TABLES:
        found = conn.scalar(
            sa.text(f"SELECT count(*) FROM {table} WHERE account_id <> 'legacy'")  # noqa: S608
        )
        if found:
            raise RuntimeError(
                f"{table} holds {found} row(s) of another account than legacy, which this "
                "downgrade would count as the legacy account's"
            )
    op.drop_index("ix_paper_account_snapshots_account", "paper_account_snapshots")
    op.drop_constraint("uq_risk_policies_account_version", "risk_policies")
    op.create_unique_constraint(
        "uq_risk_policies_env_version", "risk_policies", ["environment", "version"]
    )
    for function, edits in EDITS.items():
        _edit(function, [(new, old) for old, new in reversed(edits)])
    op.execute("DROP FUNCTION paper_lock(text, text)")
