"""Which conditions a stale valuation leaves unmeasured, and when staleness itself holds
(pre-M9 fix 2, ADR 0011 §5a). Pure: no database."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from app.monitoring.health import (
    PERSISTENT_STALENESS,
    breaches,
    staleness_breach,
    unmeasured,
)
from tests.monitoring.test_evidence import HELD, NOW, health
from tests.monitoring.test_health import policy

D = Decimal


@pytest.mark.parametrize(
    ("valuation", "expected"),
    [
        ("fresh", []),
        ("not_needed", []),
        ("stale", ["version_drawdown"]),
        ("unavailable", ["version_drawdown"]),
    ],
)
def test_only_a_price_dependent_condition_becomes_unmeasured(
    valuation: str, expected: list[str]
) -> None:
    h = health(**HELD, valued_at=NOW, valuation=valuation)
    assert unmeasured(h) == expected


def test_without_open_positions_nothing_needs_a_price() -> None:
    assert unmeasured(health(valuation="stale")) == []


def test_conditions_on_closed_trades_and_decisions_are_still_judged_on_stale_marks() -> None:
    h = health(**HELD, valued_at=NOW, valuation="stale", consecutive_losses=9)
    found = breaches(policy(hold_at_consecutive_losses=3), h)
    assert [b.condition for b in found] == ["consecutive_losses"]


def test_a_drawdown_breach_on_stale_marks_still_holds_and_says_so() -> None:
    h = health(**HELD, valued_at=NOW - timedelta(hours=1), valuation="stale", drawdown=D(50))
    (found,) = breaches(policy(hold_at_version_drawdown="10"), h)
    assert found.condition == "version_drawdown" and "stale" in found.detail


def test_staleness_holds_only_once_it_has_lasted() -> None:
    at_limit = health(**HELD, valued_at=NOW - PERSISTENT_STALENESS, valuation="stale")
    assert staleness_breach(at_limit, NOW) is None
    past = replace(at_limit, valued_at=NOW - PERSISTENT_STALENESS - timedelta(seconds=1))
    found = staleness_breach(past, NOW)
    assert found is not None and found.condition == "stale_valuation"
    assert (found.measured, found.threshold) == ("3601s", "3600s")


def test_a_position_that_cannot_be_valued_at_all_holds_once_it_has_lasted() -> None:
    recent = health(
        open_instruments=("BTC-USD",),
        unrealised=None,
        net=None,
        valued_at=NOW,
        valuation="unavailable",
    )
    assert staleness_breach(recent, NOW) is None
    old = replace(recent, valued_at=NOW - PERSISTENT_STALENESS - timedelta(minutes=1))
    assert staleness_breach(old, NOW) is not None
    nothing = replace(recent, valued_at=None)  # no readable account: no time to wait from
    found = staleness_breach(nothing, NOW)
    assert found is not None and found.measured == "unavailable"


def test_nothing_held_never_goes_stale() -> None:
    h = health(valued_at=None, valuation="not_needed")
    assert staleness_breach(h, NOW + timedelta(days=30)) is None
