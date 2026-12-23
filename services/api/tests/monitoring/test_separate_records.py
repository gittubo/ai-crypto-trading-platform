"""Results of different accounts and venue profiles are never combined, and every report
names both (plan PH-2B: T70, T110)."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core import accounts
from app.core.accounts import Account, Label, MixedRecordsError
from app.execution.accounting import attribute, pnl_by_version
from app.monitoring.evidence import PaperVerdict, as_dict, audit_summary, paper_evidence_all
from app.monitoring.service import version_health
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_accounting import lf
from tests.execution.test_executor import FIRST_BAR, bars, m5
from tests.execution.test_reconcile import FILLED_AT, LATER
from tests.execution.test_two_venues import cycle
from tests.monitoring.test_drift_db import enter_paper
from tests.research.conftest import REnv
from tests.risk.test_checks import check, decide, unguarded, version_of
from tests.risk.test_two_accounts import LEGACY, SECOND, bind, two

__all__ = ["two"]
pytestmark = requires_db

LEGACY_LABEL = Label(LEGACY, "legacy_paper", 2)
ATOMIC = Label(SECOND, "atomic_oco", 1)


# -- pure --------------------------------------------------------------------------------------


def test_only_one_label_makes_a_result() -> None:
    assert accounts.only([]) is None
    assert accounts.only([LEGACY_LABEL, LEGACY_LABEL]) == LEGACY_LABEL
    for other in (
        Label(SECOND, "legacy_paper", 2),
        Label(LEGACY, "conservative", 2),
        Label(LEGACY, "legacy_paper", 1),
    ):
        with pytest.raises(MixedRecordsError, match="not combined"):
            accounts.only([LEGACY_LABEL, other])


def test_only_atomic_oco_carries_a_note() -> None:
    assert "not evidence about the venue" in str(accounts.profile_note("atomic_oco"))
    assert accounts.profile_note("conservative") is accounts.profile_note("legacy_paper") is None


@pytest.mark.parametrize("over", [{"account_id": SECOND}, {"venue_profile": "conservative"}])
def test_pnl_refuses_a_fill_of_another_account_or_profile(over: dict[str, Any]) -> None:
    account, fill = Account(LEGACY, LEGACY), lf("buy", "1", "100")
    (row,) = attribute(account, [fill, fill], {})
    assert (row.account_id, row.venue_profile) == (LEGACY, "legacy_paper")
    with pytest.raises(MixedRecordsError, match="not combined"):
        attribute(account, [fill, replace(fill, **over)], {})


# -- on the database ---------------------------------------------------------------------------


@pytest.fixture
def both(two: REnv) -> REnv:
    """Each account has bought and filled, the second under ``atomic_oco``."""
    bind(two, 2, profile="atomic_oco")
    enter_paper(two)
    for strategy_id in (1, 2):
        result = check(two, decide(two, strategy_id).id)
        assert result.outcome == "approved", result.failures
    cycle(two)
    bars(two, m5(FIRST_BAR))
    cycle(two, FILLED_AT)
    return two


def verdicts(env: REnv) -> tuple[PaperVerdict, PaperVerdict]:
    ids = [version_of(env, 1), version_of(env, 2)]

    async def go(conn: AsyncConnection) -> dict[int, PaperVerdict]:
        return await paper_evidence_all(conn, ids, now=LATER)

    found = _run(go, env.url)
    return found[ids[0]], found[ids[1]]


def test_a_verdict_names_its_account_profile_and_what_it_is_not_evidence_of(both: REnv) -> None:
    legacy, second = verdicts(both)
    named = [
        (v.account_id, v.accounting_model, v.venue_profile, v.profile_version)
        for v in (legacy, second)
    ]
    assert named == [
        (LEGACY, LEGACY, "legacy_paper", 2),
        (SECOND, "protective_halt", "atomic_oco", 1),
    ]
    assert legacy.profile_note is None
    assert "not evidence about the venue" in str(second.profile_note)
    for v in (legacy, second):
        summary = audit_summary(v)
        assert (summary["account_id"], summary["accounting_model"]) == (
            v.account_id,
            v.accounting_model,
        )
        assert (summary["venue_profile"], summary["profile_version"]) == (
            v.venue_profile,
            v.profile_version,
        )
        json.dumps(as_dict(v))


@pytest.mark.parametrize(
    "change",
    [
        "account_id = 'second'",
        "venue_profile = 'conservative'",
    ],
)
def test_evidence_refuses_fills_that_are_not_the_versions_own(both: REnv, change: str) -> None:
    """The database lets no such row in; the service does not rely on it."""
    before, second = verdicts(both)
    assert before.net is not None and before.closed_trades is not None
    unguarded(
        both,
        "fills",
        f"UPDATE fills SET {change} WHERE order_id IN (SELECT id FROM orders "  # noqa: S608
        "WHERE account_id = 'legacy')",
    )
    after, same = verdicts(both)
    assert not after.met and after.account_id == LEGACY
    (scope,) = [c for c in after.criteria if c["name"] == "scope"]
    assert scope["status"] == "not_met" and "not combined" in scope["detail"]
    figures = (after.net, after.closed_trades, after.drawdown, after.modelled_costs)
    assert figures == (None, None, None, None)
    assert same == second  # the other version's verdict is untouched


def test_evidence_refuses_two_versions_of_a_profile(both: REnv) -> None:
    unguarded(
        both,
        "fills",
        "INSERT INTO fills (order_id, venue_fill_id, account_id, quantity, price, fee, "
        "fee_currency, liquidity, filled_at, venue_profile, profile_version) SELECT order_id, "
        "'later', account_id, quantity, price, fee, fee_currency, liquidity, filled_at, "
        "venue_profile, 3 FROM fills WHERE account_id = 'legacy'",
    )
    after, _ = verdicts(both)
    assert not after.met and after.closed_trades is None
    assert "legacy_paper version 2; account legacy, legacy_paper version 3" in str(after.reasons)


def test_every_report_names_the_account_and_the_profile(both: REnv) -> None:
    expected = {(LEGACY, "legacy_paper"), (SECOND, "atomic_oco")}
    models = {(LEGACY, LEGACY), (SECOND, "protective_halt")}

    health = _run(lambda c: version_health(c, now=LATER), both.url)
    mine = [h for h in health if h.version_id in (version_of(both, 1), version_of(both, 2))]
    assert {(h.account_id, h.venue_profile) for h in mine} == expected
    assert {(h.account_id, h.accounting_model) for h in mine} == models
    pnl = _run(pnl_by_version, both.url)
    assert {(p.account_id, p.venue_profile) for p in pnl} == expected
    assert {(p.account_id, p.accounting_model) for p in pnl} == models

    both.as_owner()
    for path, key in (
        ("/execution/orders", "orders"),
        ("/execution/fills", "fills"),
        ("/execution/pnl", "rows"),
        ("/monitoring/health", "versions"),
    ):
        response = both.get(path)
        assert response.status_code == 200, response.text
        rows: list[Any] = response.json()[key]
        assert {(r["account_id"], r["venue_profile"]) for r in rows} >= expected, path
    view = both.get("/risk/account").json()
    assert (view["account_id"], view["accounting_model"]) == (LEGACY, LEGACY)
    report = both.get("/strategies/2/report.md").text
    assert "account second (protective_halt accounting, atomic_oco venue)" in report
    assert "not evidence about the venue live trading will use" in report
