"""Version comparison (ADR 0011 §8): the pure parts."""

from __future__ import annotations

from typing import Any

from app.research.comparison import (
    BACKTEST_BASIS,
    STATEMENT,
    backtest_block,
    diff_specs,
    latest_succeeded,
)


def run(run_id: int, number: int, status: str = "succeeded") -> dict[str, Any]:
    evaluation = {
        "from": "2026-01-01T00:00:00+00:00",
        "to": "2026-02-01T00:00:00+00:00",
        "strategy": {"net_return_pct": 1.5, "trade_count": 7, "sharpe": 0.4, "win_rate_pct": 60},
        "buy_and_hold_net_return_pct": 2.0,
    }
    return {
        "id": run_id,
        "version_number": number,
        "status": status,
        "snapshot": "s",
        "costs": {"fee_bps": 10},
        "verdicts": [],
        "finished_at": None,
        "result": {
            "split": {"in_sample": evaluation, "out_of_sample": None},
            "walk_forward": {"folds": [{}, {}], "stitched_return_pct": -0.5, "test_trades": 3},
            "trials": 12,
        },
    }


def test_the_newest_succeeded_run_of_the_version_is_used() -> None:
    runs = [run(1, 1), run(2, 2), run(3, 1), run(4, 1, "failed")]
    found = latest_succeeded(runs, 1)
    assert found is not None and found["id"] == 3
    assert latest_succeeded(runs, 9) is None


def test_a_backtest_block_is_labelled_and_keeps_only_headline_figures() -> None:
    block = backtest_block(run(3, 1))
    assert block["basis"] == BACKTEST_BASIS and block["run_id"] == 3 and block["missing"] is None
    assert block["in_sample"]["net_return_pct"] == 1.5
    assert "win_rate_pct" not in block["in_sample"]  # win rate alone is not a headline
    assert block["out_of_sample"] is None
    assert block["walk_forward"] == {
        "folds": 2,
        "stitched_return_pct": -0.5,
        "test_trades": 3,
        "profitable_fold_fraction": None,
    }


def test_without_a_run_the_block_says_so() -> None:
    block = backtest_block(None)
    assert block == {"basis": BACKTEST_BASIS, "run_id": None, "missing": "no successful backtest"}


def test_the_diff_goes_from_a_to_b() -> None:
    (change,) = diff_specs({"name": "a", "x": 1}, {"name": "b", "x": 1})
    assert change["path"] == "name" and (change["old"], change["new"]) == ("a", "b")
    assert "Neither is a live result" in STATEMENT
