"""Drift's baseline and the monitor's drift holds (ADR 0011 §6), against PostgreSQL."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from app.monitoring.drift import BASIS
from app.monitoring.service import version_health
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.monitoring.test_monitor import DATA_ONLY, hold_events, monitor
from tests.monitoring.test_monitoring_db import HEALTH, publish_as
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT, T0, owner_of, unguarded
from tests.risk.test_holds import version_id

pytestmark = requires_db

ENTERED = T0 + timedelta(minutes=30)
COSTS = {"fee_bps": 10.0, "half_spread_bps": 5.0, "slippage_bps": 5.0}
# No condition but drift can hold.
QUIET = DATA_ONLY | {"hold_at_consecutive_data_no_trades": 1000}


def walk_forward(test_trades: int, test_bars: int = 100) -> dict[str, Any]:
    test = {
        "bars": [0, test_bars],
        "strategy": {"trade_count": test_trades, "expectancy_pct": 0.5},
    }
    return {"walk_forward": {"folds": [{"train_end": 0, "chosen": None, "test": test}]}}


def enter_paper(env: REnv, strategy_id: int = 1, at: datetime = ENTERED) -> None:
    unguarded(
        env,
        "strategy_transitions",
        "INSERT INTO strategy_transitions (version_id, from_state, to_state, reason, "
        "created_by, created_at) VALUES (:v, 'walk_forward', 'paper_trading', 't', :p, :at)",
        v=version_id(env, strategy_id),
        p=owner_of(env).id,
        at=at,
    )


def backtest(
    env: REnv,
    finished: datetime,
    test_trades: int,
    strategy_id: int = 1,
    walk_forward_shown: bool = True,
) -> int:
    """A succeeded run, inserted directly: the backtest pipeline has its own tests."""
    owner = owner_of(env).id
    experiment = env.sql(
        "INSERT INTO strategy_experiments (strategy_id, purpose, search_space, trial_budget, "
        "created_by) VALUES (:s, 't', '{}', 100, :p) RETURNING id",
        s=strategy_id,
        p=owner,
    ).scalar_one()
    snapshot = env.sql(
        "INSERT INTO dataset_snapshots (name, instrument_id, interval, range_start, range_end, "
        "as_of, row_count, hash_version, content_sha256) SELECT :n, id, '1h', :a, :b, :b, 10, "
        "1, repeat('a', 64) FROM market_instruments ORDER BY id LIMIT 1 RETURNING id",
        n=f"snap {experiment}",
        a=T0 - timedelta(days=30),
        b=T0,
    ).scalar_one()
    verdicts = [{"requirement": "walk_forward_evidence", "satisfied": walk_forward_shown}]
    run = {"id": 0}

    def insert() -> None:
        run["id"] = env.sql(
            "INSERT INTO backtest_runs (strategy_id, experiment_id, version_id, snapshot_id, "
            "snapshot_sha256, spec_hash, engine_version, costs, policy_version, search_space, "
            "first_ordinal, trial_count, status, result, verdicts, requested_by, started_at, "
            "finished_at) VALUES (:s, :x, :v, :snap, repeat('a', 64), repeat('b', 64), '1', "
            "CAST(:costs AS jsonb), '1', '{}', 1, 1, 'succeeded', CAST(:r AS jsonb), "
            "CAST(:verdicts AS jsonb), :p, :f, :f) RETURNING id",
            s=strategy_id,
            x=experiment,
            v=version_id(env, strategy_id),
            snap=snapshot,
            costs=json.dumps(COSTS),
            r=json.dumps(walk_forward(test_trades)),
            verdicts=json.dumps(verdicts),
            p=owner,
            f=finished,
        ).scalar_one()

    env.sql("ALTER TABLE backtest_runs DISABLE TRIGGER USER")
    try:
        insert()
    finally:
        env.sql("ALTER TABLE backtest_runs ENABLE TRIGGER USER")
    return run["id"]


def drift_of(env: REnv, strategy_id: int = 1) -> Any:
    found = _run(lambda c: version_health(c, now=CHECK_AT), env.url)
    (h,) = [h for h in found if h.strategy_id == strategy_id]
    return h.drift


def test_the_baseline_is_the_run_the_promotion_rested_on(ready: REnv) -> None:
    earlier = backtest(ready, ENTERED - timedelta(hours=2), test_trades=10)
    promoted_on = backtest(ready, ENTERED - timedelta(hours=1), test_trades=50)
    backtest(ready, ENTERED + timedelta(hours=1), test_trades=90)  # after: not the promotion's
    enter_paper(ready)
    d = drift_of(ready)
    assert earlier != promoted_on
    assert d.baseline.run_id == promoted_on and d.no_baseline is None
    assert d.since == ENTERED and d.paper_bars == 10 and d.paper_trades == 0
    assert str(d.expected_per_100_bars) == "50.0000"  # 50 trades in 100 test bars
    assert str(d.modelled_cost_bps) == "40.0"


def test_without_walk_forward_evidence_or_paper_entry_there_is_no_baseline(
    ready: REnv,
) -> None:
    backtest(ready, ENTERED - timedelta(hours=1), test_trades=50, walk_forward_shown=False)
    enter_paper(ready)
    d = drift_of(ready)
    assert d.baseline is None and "did not show walk-forward evidence" in d.no_baseline
    enter_paper(ready, strategy_id=2)
    assert "no successful backtest had finished" in drift_of(ready, 2).no_baseline
    assert drift_of(ready, 3).no_baseline == "it never entered paper trading"


def test_the_health_view_shows_drift_with_its_basis(ready: REnv) -> None:
    run = backtest(ready, ENTERED - timedelta(hours=1), test_trades=50)
    enter_paper(ready)
    body = ready.as_owner().get(HEALTH).json()
    by_strategy = {v["strategy_id"]: v["drift"] for v in body["versions"]}
    assert by_strategy[1]["basis"] == BASIS and by_strategy[1]["baseline"]["run_id"] == run
    assert by_strategy[2]["baseline"] is None and by_strategy[2]["no_baseline"]


def test_the_monitor_holds_a_version_that_stopped_trading_against_its_expectation(
    ready: REnv,
) -> None:
    backtest(ready, ENTERED - timedelta(hours=1), test_trades=50)
    enter_paper(ready)
    publish_as(
        ready,
        owner_of(ready),
        **QUIET,
        drift={"min_trades": 3, "hold_at_frequency_ratio": "2"},
    )
    report = monitor(ready)
    # 5 trades expected in 10 bars and none made; versions without a baseline are not judged.
    assert report.held == [version_id(ready, 1)]
    assert hold_events(ready) == [(version_id(ready, 1), "hold", "monitor", "drift_frequency")]


def test_new_policies_are_published_as_contract_3(ready: REnv) -> None:
    with pytest.raises(ValueError, match="new policies use contract 3"):
        publish_as(
            ready, owner_of(ready), contract_version="1", drift=None, max_strategy_drawdown_pct=None
        )
    with pytest.raises(ValueError, match="new policies use contract 3"):
        publish_as(ready, owner_of(ready), contract_version="2", max_strategy_drawdown_pct=None)
    assert ready.sql("SELECT count(*) FROM monitoring_policies").scalar() == 0
