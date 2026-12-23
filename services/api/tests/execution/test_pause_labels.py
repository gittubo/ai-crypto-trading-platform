"""The owner's two steps of the entry pause over the API, and what every report says of a
paused account and of a legacy position (plan PH-2A; D-A5, D-A10, A17-c): T105 (1), T108 and
the labels of T110.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import pytest

from app.auth.service import Scope
from app.monitoring import evidence
from app.risk import entry_pause, holds
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_accounting import apply, filled
from tests.execution.test_entry_pause import engage, state
from tests.execution.test_executor import (
    FIRST_BAR,
    Clock,
    approved,
    bars,
    execute,
    m5,
    match_and_sync,
)
from tests.execution.test_paper_accounts import derive
from tests.execution.test_protection import protect
from tests.execution.test_protective_halt import raise_alert
from tests.execution.test_reconcile import FILLED_AT
from tests.monitoring.test_paper_evidence_db import force_state, fresh
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT, owner_of, unguarded, version_of

pytestmark = requires_db

PAUSE = "/risk/entry-pause"
ENGAGE, DECLARE = f"{PAUSE}/engage", f"{PAUSE}/declare"


def step(env: REnv, path: str, **over: Any) -> Any:
    """One step, signed in. A sign-in and two steps use every code the server will take. After
    a sign-in just before a code changes, the last one is taken only once it has changed."""
    creds = fresh(env)
    while env.totp.timecode(datetime.now(UTC)) < env._used - 1:
        time.sleep(0.1)
    return env.post(path, {"reason": "A17"} | creds | over)


def since(env: REnv) -> str:
    day = env.sql("SELECT created_at FROM paper_account_events WHERE to_state = 'engaged'").scalar()
    return f"entries paused (A17) since {day:%Y-%m-%d}"


# -- the owner's two steps ---------------------------------------------------------------------


def test_the_owner_engages_and_declares_over_the_api(ready: REnv) -> None:
    before = ready.as_owner().get(PAUSE).json()
    assert (before["entries_state"], before["label"], before["since"]) == ("open", None, None)

    body = step(ready, ENGAGE).json()
    assert body["changed"] is True and body["entries_state"] == "draining"
    assert body["label"] == since(ready) and (body["buys_working"], body["fills_unbooked"]) == (
        0,
        0,
    )

    body = step(ready, DECLARE).json()
    assert body["entries_state"] == "in_force" and body["in_force_since"] is not None
    assert ready.get(PAUSE).json()["entries_state"] == "in_force"
    actions = ready.audit_actions()
    for action in ("risk.entry_pause_engaged", "risk.entry_pause_in_force"):
        assert actions.count(action) == 1


def test_engaging_twice_over_the_api_changes_nothing(ready: REnv) -> None:
    engage(ready)
    ready.as_owner()
    body = step(ready, ENGAGE).json()
    assert body["changed"] is False and body["entries_state"] == "draining"
    assert ready.audit_actions().count("risk.entry_pause_engaged") == 1


@pytest.mark.parametrize("path", [ENGAGE, DECLARE])
def test_each_step_needs_the_password_and_a_fresh_code(ready: REnv, path: str) -> None:
    if path == DECLARE:
        engage(ready)
    before = state(ready)
    ready.as_owner()
    for wrong in ({"password": "wrong"}, {"totp_code": "000000"}):
        response = step(ready, path, **wrong)
        assert response.status_code == 403 and "wrong" not in response.text
    assert state(ready) == before


@pytest.mark.parametrize("path", [ENGAGE, DECLARE])
def test_a_malformed_step_is_refused_without_echoing_it(ready: REnv, path: str) -> None:
    ready.as_owner()
    creds = fresh(ready)
    for over in ({"reason": " "}, {"extra": 1}):
        response = ready.post(path, {"reason": "A17"} | creds | over)
        assert response.status_code == 422 and creds["password"] not in response.text
    assert state(ready) == "open"


def test_only_the_owner_reads_or_takes_a_step(ready: REnv) -> None:
    body = {"reason": "A17", "password": "x", "totp_code": "000000"}
    assert ready.client.get(PAUSE).status_code == 401
    ready.as_agent(*Scope)
    assert ready.get(PAUSE).status_code == 403
    for path in (ENGAGE, DECLARE):
        assert ready.post(path, body).status_code == 403
    assert state(ready) == "open"


def test_declaring_too_early_is_refused_and_spends_no_code(ready: REnv) -> None:
    ready.as_owner()
    body = {"reason": "A17"} | fresh(ready)
    response = ready.post(DECLARE, body)
    assert response.status_code == 409 and "the pause is open" in response.text

    execute(ready, approved(ready))
    engage(ready)
    response = ready.post(DECLARE, body)
    assert response.status_code == 409 and "1 buy(s) open" in response.text
    assert ready.get(PAUSE).json()["buys_working"] == 1
    assert state(ready) == "draining"

    # It ended, in our book and in the venue's.
    unguarded(ready, "orders", "UPDATE orders SET state = 'cancelled' WHERE side = 'buy'")
    unguarded(
        ready,
        "paper_venue_orders",
        "UPDATE paper_venue_orders SET status = 'cancelled' WHERE side = 'buy'",
    )
    assert ready.post(DECLARE, body).json()["entries_state"] == "in_force"  # the same code


def test_a_refused_release_spends_no_code(ready: REnv) -> None:
    engage(ready)
    ready.as_owner()
    creds = fresh(ready)
    body = {"version_id": version_of(ready, 1), "reason": "t"} | creds
    response = ready.post("/risk/holds/release", body)
    assert response.status_code == 409 and "its holds stay" in response.text
    assert ready.post(DECLARE, {"reason": "A17"} | creds).status_code == 200


# -- T105 (1): the pre-pause commitment ----------------------------------------------------------


@pytest.mark.parametrize("paused", ["before the fill", "after the fill", "never"])
def test_a_buy_that_fills_after_the_pause_is_labelled(ready: REnv, paused: str) -> None:
    order = execute(ready, approved(ready))
    if paused == "before the fill":
        engage(ready)
    bars(ready, m5(FIRST_BAR))
    match_and_sync(ready, order.client_order_id, Clock(FILLED_AT))
    if paused == "after the fill":
        engage(ready)
    rows = ready.as_owner().get("/execution/fills").json()["fills"]
    expected = "pre-pause commitment" if paused == "before the fill" else None
    assert rows and {(r["account_id"], r["label"]) for r in rows} == {("legacy", expected)}


# -- T108: a legacy position is never called protected ---------------------------------------


@pytest.mark.parametrize("stops", ["none", "working", "rejected", "in doubt"])
def test_a_legacy_position_is_legacy_managed_in_every_state(ready: REnv, stops: str) -> None:
    entry = filled(ready)
    apply(ready)
    if stops != "none":
        protect(ready, entry.client_order_id)
    if stops == "rejected":
        unguarded(ready, "orders", "UPDATE orders SET state = 'rejected' WHERE purpose = 'stop'")
    if stops == "in doubt":
        raise_alert(ready, "order_mismatch")
    (row,) = ready.as_owner().get("/execution/protection").json()["positions"]
    assert (row["account_id"], row["status"]) == ("legacy", "legacy_managed")
    # What the stops do is still shown beside it (M11).
    working = stops in {"working", "in doubt"}
    assert (row["covered"] == row["held"]) is working and (row["covered"] == "0") is not working
    assert (row["doubt"] is not None) is (stops == "in doubt")


# -- T110: every verdict and report names the account and its pause ----------------------------


def test_every_verdict_and_report_names_the_account_and_the_pause(ready: REnv) -> None:
    path = "/strategies/1/versions/1/paper-evidence"
    before = ready.as_owner().get(path).json()
    assert (before["account_id"], before["accounting_model"]) == ("legacy", "legacy")
    assert before["entries_paused"] is None

    engage(ready)
    label = since(ready)
    after = ready.get(path).json()
    assert after["entries_paused"] == label
    (criterion,) = [c for c in after["criteria"] if c["name"] == "monitoring_hold"]
    assert criterion["status"] == "not_met"
    assert "held by the owner (" in criterion["detail"]
    assert entry_pause.HOLD_REASON in criterion["detail"]

    (version,) = ready.get("/strategies/1/report").json()["versions"]
    assert version["entries_paused"] == version["paper_evidence"]["entries_paused"] == label
    markdown = ready.get("/strategies/1/report.md").text
    lines = [x for x in markdown.splitlines() if label in x]
    assert any(x.startswith("- Paper account: legacy") for x in lines)
    assert any(x.startswith("- Paper evidence, policy") for x in lines)


def test_a_version_of_the_new_account_carries_no_pause(ready: REnv) -> None:
    version = derive(ready, 1)
    engage(ready)
    verdict = _run(lambda c: evidence.paper_evidence(c, version.id, now=CHECK_AT), ready.url)
    assert verdict.account_id == "protective_halt" and verdict.entries_paused is None


def test_the_hold_text_names_who_placed_it_and_why_and_changes_no_status(ready: REnv) -> None:
    vid = version_of(ready, 1)

    def judged() -> tuple[dict[str, str], str]:
        v = _run(lambda c: evidence.paper_evidence(c, vid, now=CHECK_AT), ready.url)
        by_name = {c["name"]: c for c in v.criteria}
        return {n: c["status"] for n, c in by_name.items()}, by_name["monitoring_hold"]["detail"]

    clear, text = judged()
    assert clear["monitoring_hold"] == "met" and text == "no monitoring hold"
    _run(lambda c: holds.hold(c, owner_of(ready), vid, reason="looks wrong"), ready.url)
    held, text = judged()
    assert "held by the owner (" in text and text.endswith(": looks wrong")
    assert held == clear | {"monitoring_hold": "not_met"}  # nothing else moved


def test_the_report_offers_no_move_the_pause_refuses(ready: REnv) -> None:
    force_state(ready, "paper_trading")

    def steps() -> dict[str, Any]:
        (version,) = ready.as_owner().get("/strategies/1/report").json()["versions"]
        return {s["to_state"]: s for s in version["next_steps"]}

    engage(ready)
    force_state(ready, "walk_forward")
    blocked = steps()["paper_trading"]
    assert not blocked["allowed"] and not blocked["reauthenticate"]
    assert "account_entries" in {u["requirement"] for u in blocked["unmet"]}
    assert "account_entries" not in {
        u["requirement"] for n, s in steps().items() if n != "paper_trading" for u in s["unmet"]
    }
