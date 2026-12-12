"""The paper evidence policy (ADR 0011 §9), as a pure judgement of a paper record."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.monitoring.drift import Drift
from app.monitoring.evidence import DEFAULT_PAPER_POLICY, PaperEvidencePolicy, as_dict, assess
from app.monitoring.health import BASIS, VersionHealth

NOW = datetime(2026, 6, 1, tzinfo=UTC)
SINCE = NOW - timedelta(days=40)


def drift(since: datetime | None = SINCE, trades: int = 20) -> Drift:
    return Drift(
        baseline=None,
        no_baseline="not needed here",
        since=since,
        paper_bars=240,
        paper_trades=trades,
        expected_trades=None,
        trades_per_100_bars=Decimal(0),
        expected_per_100_bars=None,
        expectancy_pct=None,
        expected_expectancy_pct=None,
        cost_bps=None,
        modelled_cost_bps=None,
    )


def health(**over: object) -> VersionHealth:
    base = VersionHealth(
        version_id=7,
        strategy_id=1,
        version_number=1,
        state="paper_trading",
        timeframe="4h",
        held=False,
        closed_trades=20,
        wins=12,
        losses=8,
        consecutive_losses=1,
        realised=Decimal("150"),
        fees=Decimal("30"),
        unrealised=Decimal("0"),
        net=Decimal("120"),
        peak_net=Decimal("140"),
        drawdown=Decimal("20"),
        open_instruments=(),
        decisions=240,
        last_decided_bar=NOW,
        decision_gap_bars=0,
        consecutive_data_no_trades=0,
        measured_since=None,
        as_of=NOW,
        drift=drift(),
    )
    return replace(base, **over)  # type: ignore[arg-type]


def test_a_long_enough_profitable_unheld_record_is_evidence() -> None:
    v = assess(health(), halting_alert=False, now=NOW)
    assert v.met and v.reasons == ()
    assert (v.days, v.closed_trades, v.net) == (40, 20, "120")
    assert v.policy_version == DEFAULT_PAPER_POLICY.version and v.basis == BASIS


def test_every_unmet_condition_is_listed() -> None:
    record = health(
        drift=drift(since=NOW - timedelta(days=29), trades=14), net=Decimal("-1"), held=True
    )
    v = assess(record, halting_alert=True, now=NOW)
    assert not v.met
    assert len(v.reasons) == 5, v.reasons
    assert "29 days" in v.reasons[0] and "30 are needed" in v.reasons[0]
    assert "14 closed paper trades" in v.reasons[1] and "15 are needed" in v.reasons[1]
    assert "not positive after fees" in v.reasons[2]
    assert "holds the version" in v.reasons[3]
    assert "halts trading" in v.reasons[4]


def test_the_floors_are_inclusive() -> None:
    edge = health(drift=drift(since=NOW - timedelta(days=30), trades=15))
    assert assess(edge, halting_alert=False, now=NOW).met


def test_a_flat_or_unvalued_result_is_not_evidence() -> None:
    flat = assess(health(net=Decimal(0)), halting_alert=False, now=NOW)
    assert flat.reasons == ("the paper result is not positive after fees",)
    unvalued = assess(health(net=None), halting_alert=False, now=NOW)
    assert not unvalued.met and "could not be valued" in unvalued.reasons[0]


def test_no_record_or_no_paper_entry_is_not_evidence() -> None:
    none = assess(None, halting_alert=False, now=NOW)
    assert not none.met and none.reasons == ("the version has no paper-trading record",)
    never = assess(health(drift=drift(since=None)), halting_alert=False, now=NOW)
    assert never.reasons == ("the version never entered paper trading",)
    no_drift = assess(health(drift=None), halting_alert=False, now=NOW)
    assert no_drift.reasons == ("the version never entered paper trading",)


def test_a_stricter_policy_version_judges_by_its_own_floors() -> None:
    strict = PaperEvidencePolicy(version="test", min_days=60, min_closed_trades=50)
    v = assess(health(), halting_alert=False, now=NOW, policy=strict)
    assert not v.met and v.policy_version == "test" and len(v.reasons) == 2


def test_the_verdict_serialises_for_an_error_detail() -> None:
    out = as_dict(assess(health(), halting_alert=False, now=NOW))
    assert out["since"] == SINCE.isoformat() and out["reasons"] == []
