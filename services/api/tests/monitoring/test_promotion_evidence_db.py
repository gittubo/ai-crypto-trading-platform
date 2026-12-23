"""Promotion pinning and the paper evidence v2 loader (ADR 0011 §9a), against PostgreSQL."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError

from app.execution.accounting import apply_fills, mark
from app.monitoring import evidence
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_executor import FIRST_BAR, Clock, approved, bars, execute, m5
from tests.execution.test_executor import match_and_sync as fill_order
from tests.monitoring.test_drift_db import ENTERED, backtest, enter_paper
from tests.research.conftest import REnv
from tests.risk.test_checks import T0, owner_of
from tests.risk.test_holds import version_id

pytestmark = requires_db


def verdict(env: REnv, now: Any) -> evidence.PaperVerdict:
    found: evidence.PaperVerdict = _run(
        lambda c: evidence.paper_evidence(c, version_id(env), now=now), env.url
    )
    return found


def paper_move(env: REnv) -> int:
    return int(
        env.sql(
            "SELECT id FROM strategy_transitions WHERE version_id = :v "
            "AND to_state = 'paper_trading' ORDER BY id LIMIT 1",
            v=version_id(env),
        ).scalar_one()
    )


def pin(env: REnv, transition: int, run: int, version: int | None = None) -> None:
    env.sql(
        "INSERT INTO promotion_evidence (version_id, transition_id, backtest_run_id) "
        "VALUES (:v, :t, :r)",
        v=version if version is not None else version_id(env),
        t=transition,
        r=run,
    )


def test_promotion_evidence_is_append_only_and_checked(ready: REnv) -> None:
    run = backtest(ready, finished=T0, test_trades=40)
    enter_paper(ready)
    pin(ready, paper_move(ready), run)
    for statement in (
        "UPDATE promotion_evidence SET backtest_run_id = backtest_run_id",
        "DELETE FROM promotion_evidence",
        "TRUNCATE promotion_evidence",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            ready.sql(statement)

    other = backtest(ready, finished=T0, test_trades=40, strategy_id=2)
    with pytest.raises(DBAPIError, match="not a successful backtest of this version"):
        pin(ready, paper_move(ready), other)
    unrelated = ready.sql(
        "INSERT INTO strategy_transitions (version_id, from_state, to_state, reason, "
        "created_by) VALUES (:v, 'paper_trading', 'paused', 't', :p) RETURNING id",
        v=version_id(ready),
        p=owner_of(ready).id,
    ).scalar_one()
    with pytest.raises(DBAPIError, match="not this version's move into paper trading"):
        pin(ready, unrelated, run)


def test_a_version_without_a_pin_is_judged_on_the_reconstructed_run(ready: REnv) -> None:
    early = backtest(ready, finished=T0, test_trades=40)
    backtest(ready, finished=ENTERED + timedelta(minutes=1), test_trades=40)  # after the move
    enter_paper(ready)
    v = verdict(ready, ENTERED + timedelta(hours=1))
    assert v.promotion == {
        "run_id": early,
        "source": "reconstructed",
        "modelled_per_side_bps": "10.0",
    }

    pin(ready, paper_move(ready), early)
    assert verdict(ready, ENTERED + timedelta(hours=1)).promotion["source"] == "recorded"


def test_no_promotion_backtest_is_a_stated_reason(ready: REnv) -> None:
    enter_paper(ready)
    v = verdict(ready, ENTERED + timedelta(hours=1))
    assert v.promotion["run_id"] is None and v.promotion["modelled_per_side_bps"] is None
    assert not v.met


def test_the_loader_measures_nav_drawdown_and_shortfall_from_the_paper_record(
    ready: REnv,
) -> None:
    run = backtest(ready, finished=T0, test_trades=40)
    enter_paper(ready)
    order = execute(ready, approved(ready))  # a market buy, after entry into paper trading
    bars(ready, m5(FIRST_BAR), m5(FIRST_BAR + timedelta(minutes=5)))
    clock = Clock(FIRST_BAR + timedelta(minutes=6))
    fill_order(ready, order.client_order_id, clock)

    v = verdict(ready, FIRST_BAR + timedelta(minutes=10))
    assert v.policy_version == "3" and v.since == ENTERED
    assert v.promotion["run_id"] == run and v.promotion["source"] == "reconstructed"
    assert v.drawdown is not None and v.drawdown["problem"] is None, v.drawdown
    assert Decimal(v.drawdown["max_drawdown_pct"]) >= 0
    assert v.modelled_costs is not None and v.modelled_costs["problem"] is None, v.modelled_costs
    assert v.modelled_costs["fills"] == 1
    assert v.modelled_costs["limit_bps"] == "15.00"
    # The example spec declares no drawdown limit, so the version is not eligible, and says so.
    assert not v.met
    assert any("declares no maximum drawdown" in r for r in v.reasons)
    criteria = {c["name"]: c["status"] for c in v.criteria}
    assert criteria["execution_shortfall"] == "unmeasured"  # always, in paper
    assert v.modelled_costs["kind"].startswith("modelled")


def test_open_positions_need_current_marks(ready: REnv) -> None:
    backtest(ready, finished=T0, test_trades=40)
    enter_paper(ready)
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR), m5(FIRST_BAR + timedelta(minutes=5)))
    marked = FIRST_BAR + timedelta(minutes=10)  # 10:25: the 10:20 bar has closed
    fill_order(ready, order.client_order_id, Clock(marked))

    def criteria(v: evidence.PaperVerdict) -> dict[str, str]:
        return {c["name"]: c["status"] for c in v.criteria}

    # Filled but not yet booked: the account holds no position, so no mark values it.
    unbooked = verdict(ready, marked)
    assert unbooked.valuation is not None and unbooked.valuation["status"] == "unavailable"
    assert criteria(unbooked)["net_after_fees"] == "unmeasured" and unbooked.net is None

    _run(lambda c: apply_fills(c, "legacy"), ready.url)
    assert _run(lambda c: mark(c, "legacy", now=marked), ready.url) is not None
    fresh = verdict(ready, marked + timedelta(minutes=5))
    assert fresh.valuation is not None and fresh.valuation["status"] == "fresh"
    assert criteria(fresh)["net_after_fees"] != "unmeasured" and fresh.net is not None

    # No newer candles: the marks age past the 20 minutes allowed and are not used.
    stale = verdict(ready, marked + timedelta(minutes=21))
    assert stale.valuation is not None and stale.valuation["status"] == "stale"
    assert criteria(stale)["net_after_fees"] == "unmeasured" and stale.net is None


def test_a_missing_candle_while_holding_fails_closed(ready: REnv) -> None:
    backtest(ready, finished=T0, test_trades=40)
    enter_paper(ready)
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR), m5(FIRST_BAR + timedelta(minutes=5)))
    fill_order(ready, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=6)))

    later = FIRST_BAR + timedelta(hours=2)  # no candles after 10:20, well past the lag
    v = verdict(ready, later)
    assert v.drawdown is not None and v.drawdown["max_drawdown_pct"] is None
    assert "no 5m candle" in v.drawdown["problem"]
    assert any("could not be measured" in r for r in v.reasons)
