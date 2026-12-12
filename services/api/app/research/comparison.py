"""Two versions of a strategy side by side (ADR 0011 §8, slice F): the pure parts.

Nothing here reads a database. Every block of figures carries its basis, and figures of
different bases are never combined or set against each other: a backtest figure and a
paper figure appear in separate blocks, each labelled.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from app.research.registry import spec_diff

BACKTEST_BASIS: Final = "backtest (simulated on historical data)"
STATEMENT: Final = (
    "Every figure is simulated: backtests replay historical data and paper trading fills "
    "simulated orders against live prices. Neither is a live result. Compare figures only "
    "within one basis; a backtest figure and a paper figure measure different things over "
    "different periods."
)
HEADLINE: Final = (
    "net_return_pct",
    "max_drawdown_pct",
    "trade_count",
    "expectancy_pct",
    "profit_factor",
    "sharpe",
    "exposure_pct",
)


def _headline(evaluation: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not evaluation:
        return None
    strategy = evaluation.get("strategy") or {}
    return {
        "from": evaluation.get("from"),
        "to": evaluation.get("to"),
        **{k: strategy.get(k) for k in HEADLINE},
        "buy_and_hold_net_return_pct": evaluation.get("buy_and_hold_net_return_pct"),
    }


def latest_succeeded(
    runs: Sequence[Mapping[str, Any]], version_number: int
) -> Mapping[str, Any] | None:
    """The version's newest succeeded backtest run, or None."""
    done = [r for r in runs if r["version_number"] == version_number and r["status"] == "succeeded"]
    return max(done, key=lambda r: r["id"]) if done else None


def backtest_block(run: Mapping[str, Any] | None) -> dict[str, Any]:
    """The figures of one backtest run, labelled, or why there are none."""
    if run is None:
        return {"basis": BACKTEST_BASIS, "run_id": None, "missing": "no successful backtest"}
    result = run.get("result") or {}
    split = result.get("split") or {}
    walk = result.get("walk_forward") or {}
    return {
        "basis": BACKTEST_BASIS,
        "run_id": run["id"],
        "missing": None,
        "finished_at": run.get("finished_at"),
        "snapshot": run.get("snapshot"),
        "costs": run.get("costs"),
        "from": result.get("from"),
        "to": result.get("to"),
        "in_sample": _headline(split.get("in_sample")),
        "out_of_sample": _headline(split.get("out_of_sample")),
        "walk_forward": {
            "folds": len(walk.get("folds") or []),
            "stitched_return_pct": walk.get("stitched_return_pct"),
            "test_trades": walk.get("test_trades"),
            "profitable_fold_fraction": walk.get("profitable_fold_fraction"),
        },
        "trials": result.get("trials"),
        "verdicts": run.get("verdicts"),
    }


def diff_specs(a: Mapping[str, Any], b: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Leaf-level changes from version a's spec to version b's."""
    return spec_diff(dict(a), dict(b))
