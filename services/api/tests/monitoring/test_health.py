"""The monitoring policy and version health (ADR 0011 §4), as pure functions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from app.monitoring.health import (
    BASIS,
    DecisionRow,
    FillRow,
    HealthInputError,
    VersionHealth,
    breaches,
    summarise,
    trades,
)
from app.monitoring.policy import CONDITIONS, DRIFT_CONDITIONS, MonitoringPolicy
from app.monitoring.service import DECISION_WINDOW

T0 = datetime(2024, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)


def example(**overrides: Any) -> dict[str, Any]:
    """Test values only. They are not recommended thresholds: those are the owner's to set."""
    body: dict[str, Any] = {
        "contract_version": "3",
        "environment": "paper",
        "quote_currency": "USD",
        "hold_at_version_drawdown": "50",
        "hold_at_consecutive_losses": 3,
        "hold_at_consecutive_data_no_trades": 5,
        "hold_at_decision_gap_bars": 4,
        "drift": {"min_trades": 5},
        "max_strategy_drawdown_pct": "30",
    }
    return body | overrides


def policy(**overrides: Any) -> MonitoringPolicy:
    return MonitoringPolicy.model_validate(example(**overrides))


def fill(side: str, qty: str, price: str, fee: str = "0", at: int = 0, i: str = "X") -> FillRow:
    return FillRow(i, side, Decimal(qty), Decimal(price), Decimal(fee), T0 + at * HOUR)  # type: ignore[arg-type]


def nt(hour: int, reason: str = "stale_data") -> DecisionRow:
    return DecisionRow("no_trade", reason, T0 + hour * HOUR)


def intent(hour: int) -> DecisionRow:
    return DecisionRow("trade_intent", None, T0 + hour * HOUR)


def health(
    fills: list[FillRow] | None = None,
    decisions: list[DecisionRow] | None = None,
    marks: dict[str, str] | None = None,
    now: datetime = T0 + 5 * HOUR + timedelta(minutes=10),
    active_since: datetime = T0 + timedelta(minutes=30),
    **kw: Any,
) -> VersionHealth:
    return summarise(
        version_id=7,
        strategy_id=3,
        version_number=1,
        state="paper_trading",
        timeframe="1h",
        held=False,
        fills=fills or [],
        decisions=decisions or [],
        marks={k: Decimal(v) for k, v in (marks or {}).items()},
        active_since=active_since,
        now=now,
        **kw,
    )


# -- the policy --------------------------------------------------------------------------------


def test_the_example_is_a_valid_policy() -> None:
    p = policy()
    assert p.environment == "paper" and p.hold_at_version_drawdown == Decimal(50)


@pytest.mark.parametrize(
    "override",
    [
        {"environment": "live"},
        {"contract_version": "4"},
        {"contract_version": "1"},  # contract 1 has no drift section
        {"contract_version": "2"},  # contract 2 has no drawdown ceiling
        {"max_strategy_drawdown_pct": None},  # contract 3 needs one: no default
        {"max_strategy_drawdown_pct": "0"},
        {"max_strategy_drawdown_pct": "100.01"},
        {"max_strategy_drawdown_pct": "12.34567"},
        {"drift": None},
        {"drift": {"min_trades": 0}},
        {"drift": {"min_trades": 5, "hold_at_frequency_ratio": "1"}},
        {"drift": {"min_trades": 5, "hold_at_expectancy_shortfall_pct": "0"}},
        {"drift": {"min_trades": 5, "hold_at_cost_excess_bps": "1001"}},
        {"drift": {"min_trades": 5, "unexpected": 1}},
        {"quote_currency": "usd"},
        {"hold_at_version_drawdown": "0"},
        {"hold_at_version_drawdown": "-1"},
        {"hold_at_consecutive_losses": 0},
        {"hold_at_consecutive_losses": 101},
        {"hold_at_consecutive_data_no_trades": 0},
        {"hold_at_consecutive_data_no_trades": DECISION_WINDOW + 1},
        {"hold_at_decision_gap_bars": 0},
        {"hold_at_decision_gap_bars": 1001},
        {"unexpected": 1},
    ],
)
def test_out_of_bounds_policies_are_refused(override: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        policy(**override)


def test_every_threshold_is_required() -> None:
    for field in [k for k in example() if k.startswith("hold_at_")]:
        body = example()
        del body[field]
        with pytest.raises(ValidationError):
            MonitoringPolicy.model_validate(body)


def test_the_hash_follows_the_content() -> None:
    assert policy().content_hash() == policy().content_hash()
    assert policy().content_hash() != policy(hold_at_consecutive_losses=4).content_hash()
    assert len(policy().content_hash()) == 64


def test_the_policy_is_frozen() -> None:
    with pytest.raises(ValidationError):
        policy().hold_at_consecutive_losses = 9  # type: ignore[misc]


# -- trades and PnL ----------------------------------------------------------------------------


def test_a_round_trip_nets_fees_on_both_sides() -> None:
    (t,) = trades([fill("buy", "1", "100", "1", 0), fill("sell", "1", "90", "1", 2)])
    assert t.net == Decimal(-12) and t.opened_at == T0 and t.closed_at == T0 + 2 * HOUR


def test_a_trade_closes_only_when_the_quantity_returns_to_zero() -> None:
    fills = [
        fill("buy", "1", "100", at=0),
        fill("buy", "1", "110", at=1),
        fill("sell", "1", "120", at=2),
    ]
    assert trades(fills) == []
    (t,) = trades([*fills, fill("sell", "1", "100", at=3)])
    assert t.net == Decimal(10) and t.opened_at == T0


def test_instruments_are_separate_trades() -> None:
    closed = trades(
        [
            fill("buy", "1", "100", i="A"),
            fill("buy", "1", "50", i="B"),
            fill("sell", "1", "40", at=1, i="B"),
            fill("sell", "1", "130", at=2, i="A"),
        ]
    )
    assert [(t.instrument, t.net) for t in closed] == [("B", Decimal(-10)), ("A", Decimal(30))]


def test_selling_more_than_was_bought_is_refused() -> None:
    with pytest.raises(HealthInputError):
        trades([fill("buy", "1", "100"), fill("sell", "2", "100", at=1)])
    with pytest.raises(HealthInputError):
        health([fill("sell", "1", "100")])


def test_realised_pnl_uses_the_average_cost() -> None:
    h = health(
        [fill("buy", "1", "100"), fill("buy", "1", "200", at=1), fill("sell", "1", "180", at=2)],
        marks={"X": "150"},
    )
    assert h.realised == Decimal(30) and h.unrealised == Decimal(0)
    assert h.net == Decimal(30) and h.open_instruments == ("X",)


def test_an_open_position_is_valued_at_its_mark() -> None:
    h = health([fill("buy", "2", "100", "1")], marks={"X": "110"})
    assert h.unrealised == Decimal(20) and h.net == Decimal(19)
    assert h.peak_net == Decimal(19) and h.drawdown == Decimal(0)


def test_an_open_position_without_a_mark_is_left_unmeasured() -> None:
    h = health([fill("buy", "2", "100", "1")])
    assert h.unrealised is None and h.net is None and h.drawdown is None
    assert h.fees == Decimal(1) and h.peak_net == Decimal(0)


def test_drawdown_is_measured_from_the_versions_own_peak() -> None:
    h = health(
        [
            fill("buy", "1", "100", at=0),
            fill("sell", "1", "120", at=1),  # +20
            fill("buy", "1", "100", at=2),
            fill("sell", "1", "105", at=3),  # +5: the peak, 25
            fill("buy", "1", "100", at=3),
            fill("sell", "1", "90", at=4),  # -10
        ]
    )
    assert (h.closed_trades, h.wins, h.losses, h.consecutive_losses) == (3, 2, 1, 1)
    assert h.net == Decimal(15) and h.peak_net == Decimal(25) and h.drawdown == Decimal(10)


def test_losses_from_the_start_are_a_drawdown_from_zero() -> None:
    h = health([fill("buy", "1", "100", "1"), fill("sell", "1", "90", "1", at=1)])
    assert h.net == Decimal(-12) and h.peak_net == Decimal(0) and h.drawdown == Decimal(12)


def test_a_win_ends_a_losing_streak() -> None:
    losing = [fill("buy", "1", "100", at=0), fill("sell", "1", "99", at=1)] * 2
    h = health([*losing, fill("buy", "1", "100", at=2), fill("sell", "1", "101", at=3)])
    assert h.consecutive_losses == 0 and h.losses == 2
    assert health(losing).consecutive_losses == 2


def test_a_version_with_nothing_is_flat() -> None:
    h = health()
    assert h.net == Decimal(0) and h.drawdown == Decimal(0) and h.closed_trades == 0
    assert h.basis == BASIS == "simulated (paper)"


# -- decisions ---------------------------------------------------------------------------------


def test_data_no_trades_count_the_newest_in_a_row_in_bar_order() -> None:
    decisions = [nt(4), nt(3, "invalid_data"), intent(1), nt(2, "insufficient_history"), nt(0)]
    assert health(decisions=decisions).consecutive_data_no_trades == 3
    assert health(decisions=[nt(1), intent(4)]).consecutive_data_no_trades == 0


def test_a_no_trade_for_another_reason_breaks_the_data_streak() -> None:
    assert health(decisions=[nt(1), nt(2), nt(3, "no_signal")]).consecutive_data_no_trades == 0


def test_the_gap_counts_closed_bars_since_the_newest_decision() -> None:
    # now 05:10: the newest closed bar opened at 04:00
    assert health(decisions=[intent(4)]).decision_gap_bars == 0
    assert health(decisions=[intent(1)]).decision_gap_bars == 3
    assert health(decisions=[intent(1)]).last_decided_bar == T0 + HOUR


def test_without_decisions_the_gap_counts_from_entering_the_state() -> None:
    h = health()  # in its state since 00:30, so from the 00:00 bar
    assert h.decision_gap_bars == 4 and h.last_decided_bar is None and h.decisions == 0
    fresh = health(active_since=T0 + 5 * HOUR)
    assert fresh.decision_gap_bars == 0


def test_the_count_of_decisions_can_exceed_those_read() -> None:
    assert health(decisions=[intent(4)], decision_count=1500).decisions == 1500
    assert health(decisions=[intent(4), intent(3)]).decisions == 2


# -- breaches ----------------------------------------------------------------------------------


def _breached(h: VersionHealth, **over: Any) -> list[str]:
    return [b.condition for b in breaches(policy(**over), h)]


def test_a_healthy_version_breaches_nothing() -> None:
    assert _breached(health(decisions=[intent(4)])) == []


def test_each_condition_breaches_at_its_threshold_not_below() -> None:
    losing = [fill("buy", "1", "100", at=0), fill("sell", "1", "75", at=1)] * 2  # -50, 2 losses
    h = health(losing, decisions=[nt(2), nt(3), nt(4)])
    assert h.decision_gap_bars == 0
    assert _breached(h) == ["version_drawdown"]
    assert _breached(h, hold_at_version_drawdown="50.00000001") == []
    assert _breached(h, hold_at_version_drawdown="60", hold_at_consecutive_losses=2) == [
        "consecutive_losses"
    ]
    assert _breached(h, hold_at_version_drawdown="60", hold_at_consecutive_data_no_trades=3) == [
        "data_no_trades"
    ]
    assert _breached(h, hold_at_version_drawdown="60", hold_at_consecutive_data_no_trades=4) == []
    gap = health(decisions=[intent(0)])
    assert gap.decision_gap_bars == 4 and _breached(gap) == ["decision_gap"]
    assert _breached(gap, hold_at_decision_gap_bars=5) == []


def test_all_conditions_can_breach_together_in_a_fixed_order() -> None:
    losing = [fill("buy", "1", "100", at=0), fill("sell", "1", "50", at=1)] * 3
    h = health(losing, decisions=[nt(h) for h in range(5)], now=T0 + 20 * HOUR)
    found = breaches(policy(), h)
    # The example's drift section sets no threshold, so only the other four can breach.
    assert tuple(b.condition for b in found) == tuple(
        c for c in CONDITIONS if c not in DRIFT_CONDITIONS
    )
    first = found[0]
    assert (first.measured, first.threshold) == ("150", "50")
    assert "USD" in first.detail


def test_an_unmeasured_drawdown_is_not_a_breach() -> None:
    h = health(
        [fill("buy", "1", "100"), fill("sell", "1", "10", at=1), fill("buy", "1", "5", at=2)]
    )
    assert h.drawdown is None
    assert "version_drawdown" not in _breached(h)


# -- after a release ---------------------------------------------------------------------------

RELEASED = T0 + 2 * HOUR + timedelta(minutes=30)


def test_after_a_release_the_losing_streak_counts_only_later_trades() -> None:
    losing = [
        fill("buy", "1", "100", at=0),
        fill("sell", "1", "90", at=1),
        fill("buy", "1", "100", at=3),
        fill("sell", "1", "95", at=4),
    ]
    assert health(losing).consecutive_losses == 2
    after = health(losing, since=RELEASED)
    assert after.consecutive_losses == 1 and after.losses == 2  # lifetime figures stay
    assert after.measured_since == RELEASED


def test_after_a_release_the_drawdown_starts_from_the_net_then() -> None:
    fills = [fill("buy", "1", "100", at=0), fill("sell", "1", "60", at=1)]  # -40 before
    assert health(fills).drawdown == Decimal(40)
    after = health(fills, since=RELEASED)
    assert after.peak_net == Decimal(-40) and after.drawdown == Decimal(0)
    worse = health([*fills, fill("buy", "1", "100", at=3)], marks={"X": "90"}, since=RELEASED)
    assert worse.net == Decimal(-50) and worse.drawdown == Decimal(10)


def test_a_position_open_at_the_release_is_valued_at_the_marks_then() -> None:
    # X bought at 100, worth 70 at the release; Y bought after it.
    fills = [fill("buy", "1", "100", at=0), fill("buy", "1", "10", at=3, i="Y")]
    marks = {"X": "65", "Y": "10"}
    assert health(fills, marks=marks).drawdown == Decimal(35)  # from the zero start
    after = health(fills, marks=marks, since=RELEASED, since_marks={"X": Decimal(70)})
    assert after.peak_net == Decimal(-30) and after.drawdown == Decimal(5)
    still_open = health(
        [fill("buy", "1", "100", at=0)],
        marks={"X": "65"},
        since=RELEASED,
        since_marks={"X": Decimal(70)},
    )
    assert still_open.peak_net == Decimal(-30) and still_open.drawdown == Decimal(5)


def test_the_peak_values_open_positions_at_their_newest_fill_price() -> None:
    # A rise seen only through a later buy at a higher price counts towards the peak.
    h = health([fill("buy", "1", "100", at=0), fill("buy", "1", "150", at=1)], marks={"X": "120"})
    assert h.peak_net == Decimal(50) and h.net == Decimal(-10) and h.drawdown == Decimal(60)


def test_without_marks_at_the_release_the_drawdown_is_unmeasured() -> None:
    h = health([fill("buy", "1", "100", at=0)], marks={"X": "10"}, since=RELEASED)
    assert h.net == Decimal(-90) and h.drawdown is None and h.peak_net is None
    assert "version_drawdown" not in _breached(h, hold_at_version_drawdown="1")


def test_after_a_release_decisions_count_from_bars_that_closed_since() -> None:
    decisions = [nt(0), nt(1), nt(2), nt(3)]  # the 02:00 bar closed at 03:00, after 02:30
    assert health(decisions=decisions).consecutive_data_no_trades == 4
    assert health(decisions=decisions, since=RELEASED).consecutive_data_no_trades == 2
    # now 05:10, newest closed bar 04:00: the gap counts from the release's 02:00 bar
    assert health(decisions=[intent(0)]).decision_gap_bars == 4
    assert health(decisions=[intent(0)], since=RELEASED).decision_gap_bars == 2
    assert health(since=RELEASED).decision_gap_bars == 2


def test_valuation_status_labels_stale_and_missing_marks() -> None:
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal as Dec

    from app.monitoring.health import MAX_VALUATION_AGE, valuation_status

    now = datetime(2026, 12, 1, tzinfo=UTC)
    held = ("BTC-USD",)
    age = MAX_VALUATION_AGE
    assert valuation_status((), None, None, now, age) == "not_needed"
    assert valuation_status(held, Dec(1), now - age, now, age) == "fresh"
    assert valuation_status(held, Dec(1), now - age - timedelta(seconds=1), now, age) == "stale"
    assert valuation_status(held, None, now, now, age) == "unavailable"  # a mark is missing
    assert valuation_status(held, Dec(1), None, now, age) == "unavailable"  # no account
