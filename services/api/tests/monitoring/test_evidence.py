"""Paper evidence policy v3 (ADR 0011 §9a, §9b), as a pure judgement of a paper record.

Every criterion has a status; only met counts. Execution shortfall cannot be measured in
paper, so a paper record never meets v3 on its own. The met path is tested with an
``ObservedShortfall``, which nothing in paper trading produces."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.monitoring.evidence import (
    DEFAULT_PAPER_POLICY,
    OUT_OF_SCOPE,
    SHORTFALL_UNMEASURED,
    Inputs,
    ObservedShortfall,
    PaperEvidencePolicy,
    Promotion,
    as_dict,
    assess,
    audit_summary,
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
OBSERVED = ObservedShortfall(40, D("12"), "prices captured at submission")
HELD = {"open_instruments": ("BTC-USD",), "unrealised": D("5"), "net": D("125")}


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


def statuses(v: Any) -> dict[str, str]:
    return {c["name"]: c["status"] for c in v.criteria}


def test_a_paper_record_never_meets_v3_while_shortfall_is_unmeasured() -> None:
    v = assess(inputs(), now=NOW)
    assert not v.met and v.policy_version == DEFAULT_PAPER_POLICY.version == "3"
    assert v.reasons == (SHORTFALL_UNMEASURED,)
    found = statuses(v)
    assert found.pop("execution_shortfall") == "unmeasured"
    assert set(found.values()) == {"met"}  # everything else about the record passes


def test_a_record_meeting_every_criterion_with_observed_execution() -> None:
    v = assess(inputs(observed=OBSERVED), now=NOW)
    assert v.met and v.reasons == ()
    assert list(statuses(v)) == [
        "window_days",
        "closed_trades",
        "net_after_fees",
        "declared_drawdown_limit",
        "platform_ceiling",
        "drawdown",
        "promotion_backtest",
        "paper_cost_model",
        "execution_shortfall",
        "monitoring_hold",
        "halting_alert",
        "scope",
    ]
    assert (v.days, v.closed_trades, v.net) == (60, 30, "120")
    assert (v.declared_max_drawdown_pct, v.platform_ceiling_pct) == ("20", "30")
    assert v.drawdown is not None and v.drawdown["max_drawdown_pct"] == "10"
    assert "allocated-capital NAV drawdown" in v.drawdown["method"]
    assert v.modelled_costs is not None and v.modelled_costs["limit_bps"] == "15.0"
    assert v.modelled_costs["kind"].startswith("modelled")
    assert v.promotion == {"run_id": 3, "source": "recorded", "modelled_per_side_bps": "10"}
    assert v.basis == BASIS and v.scope == "spot, long only"
    assert "Coinbase 5-minute candles" in v.market_data and "not proof" in v.market_data
    assert "does not establish live readiness" in v.live_readiness


def test_every_unmet_criterion_is_listed_with_its_status() -> None:
    v = assess(
        inputs(
            health=health(net=D("-1"), held=True),
            since=NOW - timedelta(days=55),
            closed_trades=29,
            drawdown=dd("20.0001"),
            shortfall=sf("15.0001"),
            halting_alert=True,
            observed=replace(OBSERVED, weighted_adverse_bps=D("15.0001")),
        ),
        now=NOW,
    )
    assert not v.met
    assert {k for k, s in statuses(v).items() if s == "not_met"} == {
        "window_days",
        "closed_trades",
        "net_after_fees",
        "drawdown",
        "paper_cost_model",
        "execution_shortfall",
        "monitoring_hold",
        "halting_alert",
    }
    assert len(v.reasons) == 8
    assert any("15.0001 bps" in r and "Modelled, not observed" in r for r in v.reasons)


def test_the_floors_and_limits_are_inclusive() -> None:
    edge = inputs(
        since=NOW - timedelta(days=56),
        closed_trades=30,
        drawdown=dd("20"),
        shortfall=sf("15"),
        observed=replace(OBSERVED, weighted_adverse_bps=D("15")),
    )
    assert assess(edge, now=NOW).met


def test_a_missing_declared_limit_refuses_eligibility() -> None:
    # No substitute is taken: not the 35% backtest validation threshold, nor the ceiling.
    v = assess(inputs(declared_pct=None, drawdown=dd("1"), observed=OBSERVED), now=NOW)
    assert not v.met
    assert statuses(v)["declared_drawdown_limit"] == "not_met"
    assert "declares no maximum drawdown" in v.reasons[0]


def test_a_limit_above_the_platform_ceiling_is_refused_not_clamped() -> None:
    v = assess(inputs(declared_pct=D("31"), drawdown=dd("1"), observed=OBSERVED), now=NOW)
    assert v.reasons == (
        "the declared maximum drawdown of 31% is above the platform ceiling of 30%; it is "
        "refused, not clamped",
    )
    missing = assess(
        inputs(ceiling_pct=None, ceiling_problem="publish contract 3", observed=OBSERVED),
        now=NOW,
    )
    assert missing.reasons == ("publish contract 3",) and not missing.met
    assert statuses(missing)["platform_ceiling"] == "unmeasured"


def test_unmeasurable_figures_are_unmeasured_and_never_qualify() -> None:
    v = assess(
        inputs(
            drawdown=dd(None, "no 5m candle for BTC-USD at 2026-05-20 10:05 UTC"),
            shortfall=sf(None, "no reference price for the market fill"),
            promotion=Promotion(None, None, None, "no successful backtest had finished"),
            observed=OBSERVED,
        ),
        now=NOW,
    )
    assert not v.met
    unmeasured = {k for k, s in statuses(v).items() if s == "unmeasured"}
    assert unmeasured == {
        "drawdown",
        "promotion_backtest",
        "paper_cost_model",
        "execution_shortfall",  # observed, but with no cost model to compare it with
    }
    assert "not_met" not in statuses(v).values()  # unmeasured alone is enough to fail


# -- valuation of open positions --------------------------------------------------------------


def test_open_positions_valued_from_fresh_marks_count() -> None:
    fresh = health(**HELD, valued_at=NOW - timedelta(minutes=20))
    v = assess(inputs(health=fresh, observed=OBSERVED), now=NOW)
    assert v.met and v.net == "125"
    assert v.valuation is not None
    assert (v.valuation["status"], v.valuation["age_seconds"]) == ("fresh", 1200)
    assert v.valuation["max_age_seconds"] == 1200


def test_a_stale_valuation_is_not_used_as_current() -> None:
    stale = health(**HELD, valued_at=NOW - timedelta(minutes=20, seconds=1))
    v = assess(inputs(health=stale, observed=OBSERVED), now=NOW)
    assert not v.met and v.net is None
    assert statuses(v)["net_after_fees"] == "unmeasured"
    assert v.valuation is not None and v.valuation["status"] == "stale"
    assert "1201s old" in v.reasons[0]


def test_a_missing_mark_leaves_the_result_unmeasured() -> None:
    missing = health(open_instruments=("BTC-USD",), unrealised=None, net=None, valued_at=NOW)
    v = assess(inputs(health=missing, observed=OBSERVED), now=NOW)
    assert not v.met and statuses(v)["net_after_fees"] == "unmeasured"
    assert v.valuation is not None and v.valuation["status"] == "unavailable"


def test_delayed_ingestion_leaves_the_result_unmeasured() -> None:
    # The account was last marked an hour ago: candles stopped arriving.
    delayed = health(**HELD, valued_at=NOW - timedelta(hours=1))
    v = assess(inputs(health=delayed, observed=OBSERVED), now=NOW)
    assert not v.met and v.valuation is not None and v.valuation["status"] == "stale"


def test_a_flat_version_needs_no_marks() -> None:
    v = assess(inputs(health=health(valued_at=None), observed=OBSERVED), now=NOW)
    assert v.met and v.valuation is not None and v.valuation["status"] == "not_needed"


def test_the_valuation_age_is_set_by_the_policy_version() -> None:
    marked = health(**HELD, valued_at=NOW - timedelta(minutes=10))
    tight = PaperEvidencePolicy(version="test", max_valuation_age=timedelta(minutes=5))
    v = assess(inputs(health=marked, observed=OBSERVED), now=NOW, policy=tight)
    assert v.valuation is not None and v.valuation["status"] == "stale"


# -- scope, sources and versions ---------------------------------------------------------------


def test_no_paper_entry_is_not_evidence() -> None:
    never = assess(inputs(since=None, closed_trades=None, drawdown=None, shortfall=None), now=NOW)
    assert not never.met and "the version never entered paper trading" in never.reasons
    absent = assess(inputs(health=None, since=None, closed_trades=None), now=NOW)
    assert not absent.met and "never entered paper trading" in absent.reasons[0]


def test_the_source_of_the_promotion_run_is_named() -> None:
    v = assess(inputs(promotion=Promotion(2, "reconstructed", D("8")), observed=OBSERVED), now=NOW)
    assert v.met  # 10 bps modelled and 12 observed are within 1.5 x 8
    assert v.promotion["source"] == "reconstructed"
    assert v.modelled_costs is not None and v.modelled_costs["limit_bps"] == "12.0"


def test_spot_long_only() -> None:
    v = assess(inputs(scope_problem=OUT_OF_SCOPE, observed=OBSERVED), now=NOW)
    assert v.reasons == (OUT_OF_SCOPE,)


def test_a_stricter_policy_version_judges_by_its_own_floors() -> None:
    strict = PaperEvidencePolicy(version="test", min_days=90, min_closed_trades=50)
    v = assess(inputs(observed=OBSERVED), now=NOW, policy=strict)
    assert not v.met and v.policy_version == "test" and len(v.reasons) == 2


def test_the_verdict_serialises_for_an_error_detail_and_the_audit() -> None:
    v = assess(inputs(), now=NOW)
    out = as_dict(v)
    assert out["since"] == SINCE.isoformat() and out["reasons"] == [SHORTFALL_UNMEASURED]
    assert out["criteria"][-4] == {
        "name": "execution_shortfall",
        "status": "unmeasured",
        "detail": SHORTFALL_UNMEASURED,
    }
    json.dumps(out)  # every figure is JSON-ready
    summary = audit_summary(v)
    assert summary["policy_version"] == "3" and summary["met"] is False
    assert summary["criteria"]["execution_shortfall"] == "unmeasured"
    json.dumps(summary)
