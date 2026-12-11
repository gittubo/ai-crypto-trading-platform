"""Paper execution reports over HTTP (ADR 0010 §14, slice F)."""

from __future__ import annotations

import pytest

from app.auth.service import Scope
from tests.conftest import requires_db
from tests.execution.test_cycle import cycle
from tests.execution.test_executor import FIRST_BAR, approved, bars, m5
from tests.execution.test_reconcile import FILLED_AT
from tests.research.conftest import REnv

pytestmark = requires_db

PATHS = ("/execution/orders", "/execution/fills", "/execution/pnl")


def traded(env: REnv) -> REnv:
    """An entry filled at 10:15, applied, protected by a working stop, and marked."""
    approved(env)
    cycle(env)
    bars(env, m5(FIRST_BAR))
    cycle(env, FILLED_AT)
    return env.as_owner()


def test_orders_fills_and_pnl_are_reported_as_simulated(ready: REnv) -> None:
    owner = traded(ready)
    for path in PATHS:
        assert owner.get(path).json()["basis"] == "simulated (paper)", path

    orders = owner.get("/execution/orders").json()["orders"]
    assert [(o["purpose"], o["state"]) for o in orders] == [
        ("stop", "open"),
        ("decision", "filled"),
    ]
    stop, entry = orders
    assert stop["parent_order_id"] == entry["id"] and stop["side"] == "sell"
    assert entry["filled_quantity"] == entry["quantity"]

    (fill,) = owner.get("/execution/fills").json()["fills"]
    assert (fill["order_id"], fill["purpose"], fill["side"]) == (entry["id"], "decision", "buy")
    assert fill["quantity"] == entry["quantity"] and float(fill["fee"]) > 0

    (row,) = owner.get("/execution/pnl").json()["rows"]
    assert (row["version_id"], row["instrument"]) == (entry["version_id"], entry["instrument"])
    assert row["open_quantity"] == fill["quantity"] and row["sold"] == "0"
    assert row["unrealised"] is not None and row["net"] is not None


def test_an_empty_book_reports_nothing(ready: REnv) -> None:
    owner = ready.as_owner()
    assert owner.get("/execution/orders").json() == {"basis": "simulated (paper)", "orders": []}
    assert owner.get("/execution/fills").json()["fills"] == []
    assert owner.get("/execution/pnl").json()["rows"] == []


def test_the_limit_is_bounded(ready: REnv) -> None:
    owner = traded(ready)
    assert len(owner.get("/execution/orders?limit=1").json()["orders"]) == 1
    assert owner.get("/execution/orders?limit=0").status_code == 422
    assert owner.get("/execution/fills?limit=501").status_code == 422


@pytest.mark.parametrize("path", PATHS)
def test_only_the_owner_reads_the_reports(ready: REnv, path: str) -> None:
    assert ready.client.get(path).status_code == 401  # no session
    assert ready.as_agent(*Scope).get(path).status_code == 403
