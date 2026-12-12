"""Paper evidence policy v2 (ADR 0011 §9a), as a pure judgement of a paper record."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.monitoring.evidence import (
    DEFAULT_PAPER_POLICY,
    OUT_OF_SCOPE,
    Inputs,
    PaperEvidencePolicy,
    Promotion,
    as_dict,
    assess,
)
from app.monitoring.health import BASIS, VersionHealth
from app.monitoring.paper_nav import NavDrawdown, Shortfall

NOW = datetime(2026, 6, 1, tzinfo=UTC)
SINCE = NOW - timedelta(days=60)
D = Decimal


def health(**over: object) -> VersionHealth:
    base = VersionHealth(
        version_id=7,
        strategy_id=1,
        version_number=1,
        state="paper_trading",
        timeframe="4h",
        held=False,
        closed_trades=30,
        wins=18,
        losses=12,
        consecutive_losses=1,
        realised=D("150"),
        fees=D("30"),
        unrealised=D("0"),
        net=D("120"),
        peak_net=D("140"),
        drawdown=D("20"),
        open_instruments=(),
        decisions=400,
        last_decided_bar=NOW,
        decision_gap_bars=0,
        consecutive_data_no_trades=0,
        measured_since=None,
        as_of=NOW,
    )
    return replace(base, **over)  # type: ignore[arg-type]


def dd(pct: str | None, problem: str | None = None) -> NavDrawdown:
    value = None if pct is None else D(pct)
    return NavDrawdown(value, problem, D("1.2"), SINCE, D("1.08"), NOW, D("1.1"), 4000)


def sf(bps: str | None, problem: str | None = None) -> Shortfall:
    value = None if bps is None else D(bps)
    return Shortfall(70, value, D("40"), D("10"), D("10"), 2, D("30"), D("12.5"), problem)


RECORDED = Promotion(3, "recorded", D("10"))


def inputs(**over: Any) -> Inputs:
    base = Inputs(
        health=health(),
        halting_alert=False,
        since=SINCE,
        closed_trades=30,
        declared_pct=D("20"),
        ceiling_pct=D("30"),
        ceiling_problem=None,
        drawdown=dd("10"),
        shortfall=sf("10"),
        promotion=RECORDED,
    )
    return replace(base, **over)


def test_a_record_meeting_every_condition_is_evidence() -> None:
    v = assess(inputs(), now=NOW)
    assert v.met and v.reasons == ()
    assert v.policy_version == DEFAULT_PAPER_POLICY.version == "2"
    assert (v.days, v.closed_trades, v.net) == (60, 30, "120")
    assert (v.declared_max_drawdown_pct, v.platform_ceiling_pct) == ("20", "30")
    assert v.drawdown is not None and v.drawdown["max_drawdown_pct"] == "10"
    assert v.shortfall is not None and v.shortfall["limit_bps"] == "15.0"
    assert v.promotion == {"run_id": 3, "source": "recorded", "modelled_per_side_bps": "10"}
    assert v.basis == BASIS and v.scope == "spot, long only"


def test_every_unmet_condition_is_listed() -> None:
    v = assess(
        inputs(
            health=health(net=D("-1"), held=True),
            since=NOW - timedelta(days=55),
            closed_trades=29,
            drawdown=dd("20.0001"),
            shortfall=sf("15.0001"),
            halting_alert=True,
        ),
        now=NOW,
    )
    assert not v.met
    expected = [
        ("55 days", "56 are needed"),
        ("29 closed paper trades", "30 are needed"),
        ("not positive after fees", ""),
        ("20.0001%", "above the declared maximum of 20%"),
        ("15.0001 bps", "at most 15.0 bps"),
        ("holds the version", ""),
        ("halts trading", ""),
    ]
    assert len(v.reasons) == len(expected), v.reasons
    for reason, (a, b) in zip(v.reasons, expected, strict=True):
        assert a in reason and b in reason, reason


def test_the_floors_and_limits_are_inclusive() -> None:
    edge = inputs(
        since=NOW - timedelta(days=56), closed_trades=30, drawdown=dd("20"), shortfall=sf("15")
    )
    assert assess(edge, now=NOW).met


def test_a_missing_declared_limit_refuses_eligibility() -> None:
    # No substitute is taken: not the 35% backtest validation threshold, nor the ceiling.
    v = assess(inputs(declared_pct=None, drawdown=dd("1")), now=NOW)
    assert not v.met and len(v.reasons) == 1
    assert "declares no maximum drawdown" in v.reasons[0]


def test_a_limit_above_the_platform_ceiling_is_refused_not_clamped() -> None:
    v = assess(inputs(declared_pct=D("31"), drawdown=dd("1")), now=NOW)
    assert v.reasons == (
        "the declared maximum drawdown of 31% is above the platform ceiling of 30%; it is "
        "refused, not clamped",
    )
    missing = assess(inputs(ceiling_pct=None, ceiling_problem="publish contract 3"), now=NOW)
    assert missing.reasons == ("publish contract 3",)


def test_unmeasurable_figures_fail_closed() -> None:
    v = assess(
        inputs(
            drawdown=dd(None, "no 5m candle for BTC-USD at 2026-05-20 10:05 UTC"),
            shortfall=sf(None, "no reference price for the market fill"),
            promotion=Promotion(None, None, None, "no successful backtest had finished"),
        ),
        now=NOW,
    )
    assert not v.met
    assert [r.split(":")[0] for r in v.reasons] == [
        "the paper drawdown could not be measured",
        "no successful backtest had finished",
        "execution shortfall could not be measured",
    ]
    unvalued = assess(inputs(health=health(net=None)), now=NOW)
    assert "could not be valued" in unvalued.reasons[0]


def test_no_paper_entry_is_not_evidence() -> None:
    never = assess(inputs(since=None, closed_trades=None, drawdown=None, shortfall=None), now=NOW)
    assert never.reasons == ("the version never entered paper trading",)
    absent = assess(inputs(health=None, since=None, closed_trades=None), now=NOW)
    assert "never entered paper trading" in absent.reasons[0]


def test_the_source_of_the_promotion_run_is_named() -> None:
    v = assess(inputs(promotion=Promotion(2, "reconstructed", D("8"))), now=NOW)
    assert v.met  # 10 bps is within 1.5 x 8
    assert v.promotion["source"] == "reconstructed"
    assert v.shortfall is not None and v.shortfall["limit_bps"] == "12.0"


def test_spot_long_only() -> None:
    assert assess(inputs(scope_problem=OUT_OF_SCOPE), now=NOW).reasons == (OUT_OF_SCOPE,)


def test_a_stricter_policy_version_judges_by_its_own_floors() -> None:
    strict = PaperEvidencePolicy(version="test", min_days=90, min_closed_trades=50)
    v = assess(inputs(), now=NOW, policy=strict)
    assert not v.met and v.policy_version == "test" and len(v.reasons) == 2


def test_the_verdict_serialises_for_an_error_detail() -> None:
    out = as_dict(assess(inputs(), now=NOW))
    assert out["since"] == SINCE.isoformat() and out["reasons"] == []
    json.dumps(out)  # every figure is JSON-ready
