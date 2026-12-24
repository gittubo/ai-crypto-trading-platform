"""Paper accounts (plan PH-2A; D-A1 to D-A3, D-A6): the register, the account on every
record, and the binding of a strategy version to one account.

The rules are the database's, so most tests write raw SQL. Two accounts need rows for the
cross-account tests: strategy 3 of the desk is rebound to ``protective_halt`` with the
guard bypassed, which no application code can do (T106).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from app.core import accounts
from app.research import registry
from tests.auth.test_auth_api import _run
from tests.conftest import (
    ACCOUNT_TABLES,
    TEST_DATABASE_URL,
    alembic_config,
    freeze_for_rollback,
    migrate_to_empty,
    requires_db,
)
from tests.execution.test_capabilities import schema
from tests.execution.test_executor import FIRST_BAR, Clock, approved, bars, execute, m5
from tests.execution.test_executor import match_and_sync as settle
from tests.quant.test_backtest import make_spec
from tests.research.conftest import REnv
from tests.risk.test_checks import check, decide, failed, owner_of, unguarded, version_of
from tests.strategies.test_spec import example

pytestmark = requires_db

NEW = accounts.PROTECTIVE_HALT


def traded(env: REnv) -> REnv:
    """One filled legacy entry: a row in every table that names an account."""
    order = execute(env, approved(env))
    bars(env, m5(FIRST_BAR))
    settle(env, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=5)))
    for table in ACCOUNT_TABLES:
        assert env.sql(f"SELECT count(*) FROM {table}").scalar_one() > 0, table  # noqa: S608
    return env


def rebind(env: REnv, strategy_id: int = 3) -> int:
    """Bind a version to the new account, past the guard. Returns its id."""
    vid = version_of(env, strategy_id)
    unguarded(
        env,
        "strategy_versions",
        f"UPDATE strategy_versions SET account_id = '{NEW}', venue_profile = 'conservative' "  # noqa: S608
        "WHERE id = :v",
        v=vid,
    )
    return vid


def copy_row(env: REnv, table: str, account: str, **over: Any) -> None:
    """Insert a copy of ``table``'s newest row, in ``account``, with ``over`` replaced. The
    database labels it with its own profile, unless ``over`` claims one."""
    columns = [
        r.column_name
        for r in env.sql(
            "SELECT column_name FROM information_schema.columns WHERE table_name = :t "
            "AND table_schema = 'public' AND is_identity = 'NO' ORDER BY ordinal_position",
            t=table,
        )
    ]
    values = {"account_id": account} | over
    columns = [c for c in columns if c not in ("venue_profile", "profile_version") or c in over]
    picked = ", ".join(f":{c}" if c in values else c for c in columns)
    env.sql(
        f"INSERT INTO {table} ({', '.join(columns)}) SELECT {picked} FROM {table} "  # noqa: S608
        "ORDER BY id DESC LIMIT 1",
        **values,
    )


# -- the register (D-A1) -----------------------------------------------------------------------


def test_there_are_two_accounts_and_the_new_one_is_inert(renv: REnv) -> None:
    rows = renv.sql(
        "SELECT account_id, accounting_model, entries_state, quote_currency, venue_account "
        "FROM paper_accounts ORDER BY account_id"
    ).all()
    assert [tuple(r) for r in rows] == [
        ("legacy", "legacy", "open", None, "legacy"),
        (NEW, "protective_halt", "inert", "USD", "protective_halt"),
    ]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE paper_accounts SET accounting_model = 'legacy'",
        "UPDATE paper_accounts SET venue_account = 'other' WHERE account_id = 'legacy'",
        "DELETE FROM paper_accounts",
        "TRUNCATE paper_accounts CASCADE",
        "INSERT INTO paper_accounts (account_id, accounting_model, entries_state, "
        "quote_currency, venue_account) VALUES ('x', 'protective_halt', 'open', 'USD', 'x')",
    ],
)
def test_the_register_cannot_be_changed(renv: REnv, statement: str) -> None:
    with pytest.raises(DBAPIError, match="is not allowed"):
        renv.sql(statement)


# -- T103: every record names its account, for good --------------------------------------------


def test_every_record_of_a_legacy_trade_names_the_legacy_account(ready: REnv) -> None:
    traded(ready)
    for table in ACCOUNT_TABLES:
        found = ready.sql(f"SELECT DISTINCT account_id FROM {table}").scalars().all()  # noqa: S608
        assert found == ["legacy"], table


def test_every_table_with_an_account_is_covered_here(renv: REnv) -> None:
    named = renv.sql(
        "SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND column_name = 'account_id' AND is_nullable = 'NO' AND column_default IS NULL"
    ).scalars()
    # 0040's own tables are written for one account at a time and tested in test_entry_pause.
    own = {"paper_accounts", "paper_account_events", "paper_account_enablements"}
    own.add("paper_venue_cash")  # 0042: refuses the legacy account; tested in test_profiles
    # 0045: refuse the legacy account; tested in test_asset_ledger
    own |= {f"asset_ledger_{t}" for t in ("actions", "entries", "freezes", "checks")}
    assert set(named) == {*ACCOUNT_TABLES, *own}


@pytest.mark.parametrize("table", ACCOUNT_TABLES)
def test_no_record_changes_account(ready: REnv, table: str) -> None:
    traded(ready)
    profile = ", venue_profile = 'conservative'" if table == "strategy_versions" else ""
    with pytest.raises(DBAPIError, match=r"append-only|cannot change|never changes|immutable"):
        ready.sql(f"UPDATE {table} SET account_id = :a{profile}", a=NEW)  # noqa: S608
    found = ready.sql(f"SELECT DISTINCT account_id FROM {table}").scalars().all()  # noqa: S608
    assert found == ["legacy"]


def test_an_open_order_does_not_change_account(ready: REnv) -> None:
    """The case above meets terminal orders; an open one is refused for the account itself."""
    execute(ready, approved(ready))
    with pytest.raises(DBAPIError, match="what was asked cannot change"):
        ready.sql("UPDATE orders SET account_id = :a", a=NEW)
    with pytest.raises(DBAPIError, match="never changes account"):
        ready.sql("UPDATE paper_venue_orders SET account_id = :a", a=NEW)


def other(n: int) -> str:
    return f"0acc0000-0000-5000-8000-{n:012d}"


CROSSINGS = [
    ("strategy_allocations", {}),
    ("order_events", {}),
    ("fills", {"venue_fill_id": "another"}),
    ("paper_venue_fills", {"venue_fill_id": "another"}),
    ("orders", {"client_order_id": other(1)}),
]


@pytest.mark.parametrize(("table", "over"), CROSSINGS, ids=[t for t, _ in CROSSINGS])
def test_a_row_is_refused_in_another_account_than_what_it_refers_to(
    ready: REnv, table: str, over: dict[str, Any]
) -> None:
    traded(ready)
    before = ready.sql(f"SELECT count(*) FROM {table}").scalar_one()  # noqa: S608
    with pytest.raises(DBAPIError, match="may not refer to account"):
        copy_row(ready, table, NEW, **over)
    assert ready.sql(f"SELECT count(*) FROM {table}").scalar_one() == before  # noqa: S608


def test_a_risk_check_is_refused_in_another_account_than_its_decisions(ready: REnv) -> None:
    traded(ready)
    waiting = decide(ready, 2)
    clean = {"decision_id": waiting.id, "policy_id": None, "account_snapshot_id": None}
    with pytest.raises(DBAPIError, match="may not refer to account"):
        copy_row(ready, "risk_checks", NEW, **clean)


def test_a_risk_check_is_refused_with_another_accounts_policy_or_balance(ready: REnv) -> None:
    traded(ready)
    rebind(ready)
    waiting = decide(ready, 3)
    policy = ready.sql("SELECT max(id) FROM risk_policies").scalar_one()
    snapshot = ready.sql("SELECT max(id) FROM paper_account_snapshots").scalar_one()
    for policy_id, snapshot_id in ((policy, None), (None, snapshot)):
        with pytest.raises(DBAPIError, match="account protective_halt may not refer to account"):
            copy_row(
                ready,
                "risk_checks",
                NEW,
                decision_id=waiting.id,
                policy_id=policy_id,
                account_snapshot_id=snapshot_id,
            )


@pytest.mark.parametrize("link", ["decision_id", "risk_check_id", "parent_order_id"])
def test_an_order_is_refused_with_a_link_into_another_account(ready: REnv, link: str) -> None:
    """Its version is in its own account; one other thing it refers to is not."""
    traded(ready)
    vid = rebind(ready)
    row = ready.sql("SELECT id, decision_id, risk_check_id FROM orders").one()
    links: dict[str, Any] = {"decision_id": None, "risk_check_id": None, "parent_order_id": None}
    links[link] = row.id if link == "parent_order_id" else getattr(row, link)
    with pytest.raises(DBAPIError, match="account protective_halt may not refer to account legacy"):
        copy_row(ready, "orders", NEW, client_order_id=other(2), version_id=vid, **links)


def test_the_venue_and_the_order_book_agree_on_an_orders_account(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    # The venue's order was made first (the row is copied under the local order's id).
    unguarded(ready, "paper_venue_orders", "DELETE FROM paper_venue_orders")
    with pytest.raises(DBAPIError, match="may not refer to account legacy"):
        ready.sql(
            "INSERT INTO paper_venue_orders (account_id, client_order_id, venue_order_id, "
            "instrument, side, order_type, quantity, not_before, costs, status, "
            "filled_quantity, created_at, updated_at) SELECT :a, client_order_id, 'v', "
            "instrument, side, order_type, quantity, not_before, costs, 'open', 0, now(), now() "
            "FROM orders WHERE client_order_id = :c",
            a=NEW,
            c=order.client_order_id,
        )


@pytest.mark.parametrize("table", ["orders", "paper_venue_orders"])
def test_a_pair_never_spans_accounts(ready: REnv, table: str) -> None:
    """The venue cancels one order of a pair when the other fills."""
    order = execute(ready, approved(ready))
    vid = rebind(ready)
    over: dict[str, Any] = {
        "client_order_id": other(3),
        "side": "sell",
        "order_type": "limit",
        "limit_price": 1,
        "one_cancels_other": order.client_order_id,
    }
    if table == "orders":
        over |= {"version_id": vid, "decision_id": None, "risk_check_id": None}
    else:
        over |= {"venue_order_id": "pair"}
    with pytest.raises(DBAPIError, match="account protective_halt may not refer to account legacy"):
        copy_row(ready, table, NEW, **over)


# -- the binding of a version (D-A3), and T117: nothing is inherited -------------------------


def test_a_new_version_belongs_to_the_new_account(renv: REnv) -> None:
    created = renv.as_owner().create()
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["account_id"], body["accounting_model"], body["venue_profile"]) == (
        NEW,
        "protective_halt",
        "conservative",
    )
    assert body["state"] == "draft" and body["derived_from"] is None


VERSION = (
    "INSERT INTO strategy_versions (strategy_id, number, parent_id, spec_version, spec, "
    "spec_hash, rationale, diff, created_by, account_id, venue_profile, state) "
    "SELECT strategy_id, number + 1, id, spec_version, spec, repeat('a', 64), 'raw', "
    "'[]'::jsonb, created_by, :a, :p, :s FROM strategy_versions WHERE id = :v"
)


def test_a_version_is_bound_to_the_new_account_only_and_starts_as_a_draft(ready: REnv) -> None:
    vid = version_of(ready, 1)
    with pytest.raises(DBAPIError, match="takes no new versions"):
        ready.sql(VERSION, a="legacy", p="legacy_paper", s="draft", v=vid)
    with pytest.raises(DBAPIError, match="starts as a draft"):
        ready.sql(VERSION, a=NEW, p="conservative", s="paper_trading", v=vid)
    with pytest.raises(DBAPIError, match="ck_strategy_versions_venue_profile"):
        ready.sql(VERSION, a=NEW, p="legacy_paper", s="draft", v=vid)
    ready.sql(VERSION, a=NEW, p="conservative", s="draft", v=vid)  # the control


@pytest.mark.parametrize(
    "change",
    [
        "account_id = 'legacy', venue_profile = 'legacy_paper'",
        "venue_profile = 'atomic_oco'",
        "derived_from_version_id = NULL",
    ],
)
def test_a_versions_account_profile_and_origin_never_change(ready: REnv, change: str) -> None:
    copied = derive(ready, 1)
    with pytest.raises(DBAPIError, match="strategy versions are immutable"):
        ready.sql(f"UPDATE strategy_versions SET {change} WHERE id = :v", v=copied.id)  # noqa: S608


def derive(env: REnv, strategy_id: int) -> registry.Version:
    """The strategy's first version, unchanged, as a new strategy record."""

    async def go(conn: Any) -> registry.Version:
        source = await registry.get_version(conn, strategy_id, 1)
        return await registry.create_strategy(
            conn,
            owner_of(env),
            name="the same idea again",
            spec=source.spec,
            rationale="t",
            derived_from=registry.VersionRef(strategy_id, 1),
        )

    version: registry.Version = _run(go, env.url)
    return version


def test_a_copied_strategy_starts_over_and_inherits_nothing(ready: REnv) -> None:
    traded(ready)
    legacy = version_of(ready, 1)
    copied = derive(ready, 1)
    assert copied.state.value == "draft" and copied.account_id == NEW
    assert copied.derived_from == registry.VersionRef(1, 1) and copied.parent_number is None
    for table in ("orders", "strategy_allocations", "trade_decisions", "backtest_runs"):
        assert (
            ready.sql(f"SELECT count(*) FROM {table} WHERE version_id = :v", v=copied.id).scalar()  # noqa: S608
            == 0
        ), table
    # The legacy version's records cannot be claimed either.
    with pytest.raises(DBAPIError, match="may not refer to account"):
        copy_row(ready, "strategy_allocations", "legacy", version_id=copied.id)
    with pytest.raises(DBAPIError, match="may not refer to account"):
        copy_row(ready, "orders", "legacy", client_order_id=other(3), version_id=copied.id)
    assert ready.sql(
        "SELECT count(*) FROM orders WHERE version_id = :v", v=legacy
    ).scalar_one()  # still the legacy version's


def test_a_new_version_of_a_legacy_strategy_starts_over(ready: REnv) -> None:
    ready.as_owner()
    created = ready.post("/strategies/1/versions", {"spec": example(), "rationale": "changed"})
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["account_id"], body["state"], body["parent_number"]) == (NEW, "draft", 1)


def test_only_a_new_strategy_is_derived_from_another(ready: REnv) -> None:
    vid = version_of(ready, 1)
    statement = VERSION.replace(
        "venue_profile, state)", "venue_profile, derived_from_version_id, state)"
    ).replace(":p, :s", ":p, id, :s")
    with pytest.raises(DBAPIError, match="ck_strategy_versions_derived_from"):
        ready.sql(statement, a=NEW, p="conservative", s="draft", v=vid)


def test_the_api_and_the_report_show_where_a_strategy_came_from(ready: REnv) -> None:
    ready.as_owner()
    body = {
        "name": "again",
        "spec": make_spec().model_dump(mode="json"),
        "rationale": "t",
        "derived_from": {"strategy_id": 1, "number": 1},
    }
    created = ready.post("/strategies", body)
    assert created.status_code == 201, created.text
    assert created.json()["derived_from"] == {"strategy_id": 1, "number": 1}
    sid = created.json()["strategy_id"]
    (version,) = ready.get(f"/strategies/{sid}/report").json()["versions"]
    assert version["derived_from"] == {"strategy_id": 1, "number": 1, "trials_total": 0}
    assert version["account_id"] == NEW and version["accounting_model"] == "protective_halt"
    markdown = ready.get(f"/strategies/{sid}/report.md").text
    assert "Copied from strategy 1 version 1" in markdown
    assert "Paper account: protective_halt" in markdown
    unknown = ready.post(
        "/strategies", body | {"name": "x", "derived_from": {"strategy_id": 99, "number": 1}}
    )
    assert unknown.status_code == 404


def test_a_version_of_the_new_account_is_never_judged_by_legacy_money(ready: REnv) -> None:
    rebind(ready)
    result = check(ready, decide(ready, 3).id)
    assert result.outcome == "rejected" and {"account", "policy"} <= failed(result)
    row = ready.sql(
        "SELECT account_id, policy_id, account_snapshot_id FROM risk_checks WHERE id = :i",
        i=result.id,
    ).one()
    assert tuple(row) == (NEW, None, None)


# -- T98: the migration ------------------------------------------------------------------------


def rows(url: str) -> dict[str, list[dict[str, Any]]]:
    """Every row of every table that names an account, without the columns 0039 adds."""
    added = {"account_id", "venue_profile", "derived_from_version_id"}
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return {
                t: [
                    {k: v for k, v in r._mapping.items() if k not in added}
                    for r in conn.execute(text(f"SELECT * FROM {t} ORDER BY id"))  # noqa: S608
                ]
                for t in ACCOUNT_TABLES
            }
    finally:
        engine.dispose()


def test_the_migration_keeps_every_row_and_is_reversible(ready: REnv) -> None:
    traded(ready)
    cfg = alembic_config(ready.url)
    engine = create_engine(ready.url)
    try:
        with engine.begin() as conn:
            freeze_for_rollback(conn)
        command.downgrade(cfg, "0039")
        after, kept = schema(engine), rows(ready.url)
        with engine.connect() as conn:
            # The version of each row: unchanged if, and only if, the row was never rewritten.
            before = {
                t: conn.execute(text(f"SELECT id, xmin::text FROM {t} ORDER BY id")).all()  # noqa: S608
                for t in ACCOUNT_TABLES
            }
        command.downgrade(cfg, "0038")
        assert not any("account_id" in d for _, d in schema(engine))
        assert rows(ready.url) == kept
        command.upgrade(cfg, "0039")
        assert schema(engine) == after and rows(ready.url) == kept
        with engine.connect() as conn:
            for table in ACCOUNT_TABLES:
                now = conn.execute(text(f"SELECT id, xmin::text FROM {table} ORDER BY id")).all()  # noqa: S608
                assert now == before[table], table
                named = conn.execute(text(f"SELECT DISTINCT account_id FROM {table}")).scalars()  # noqa: S608
                assert list(named) == ["legacy"], table
        with pytest.raises(DBAPIError, match="append-only"):
            ready.sql("UPDATE fills SET price = 1")
    finally:
        engine.dispose()


def test_the_migration_restores_the_schema_it_found() -> None:
    assert TEST_DATABASE_URL is not None
    cfg, engine = alembic_config(TEST_DATABASE_URL), create_engine(TEST_DATABASE_URL)
    try:
        migrate_to_empty(TEST_DATABASE_URL)
        command.upgrade(cfg, "0038")
        before = schema(engine)
        command.upgrade(cfg, "0039")
        command.downgrade(cfg, "0038")
        assert schema(engine) == before
    finally:
        engine.dispose()
        migrate_to_empty(TEST_DATABASE_URL)


def test_the_downgrade_refuses_to_move_a_row_into_the_legacy_account(ready: REnv) -> None:
    vid = version_of(ready, 1)
    cfg = alembic_config(ready.url)
    engine = create_engine(ready.url)
    try:
        with engine.begin() as conn:
            freeze_for_rollback(conn)
        command.downgrade(cfg, "0039")
        ready.sql(VERSION, a=NEW, p="conservative", s="draft", v=vid)
        with pytest.raises(RuntimeError, match="strategy_versions holds 1 row"):
            command.downgrade(cfg, "0038")
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0039"
    finally:
        engine.dispose()
