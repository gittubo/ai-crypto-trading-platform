"""Pre-trade checks and circuit breakers (ADR 0009 §6).

``evaluate`` gives one stored paper trade intent its verdict: approved with a quantity the
risk engine computed, or rejected with every check that failed. The verdict is stored
once, append-only, and asking again returns it.

Everything it reads comes from trusted state, inside one transaction held under an
advisory lock, so two checks never spend the same capacity:
- the kill switch, the active policy and the newest account snapshot;
- the venue rules, the strategy version's lifecycle state and any hold on it;
- the version's capital allocation and its own fills (ADR 0009 §5a);
- approvals still pending.

The same lock serialises every change to what is reserved: the executor records an
approval's order under it, and only before the approval expires, so an approval is never
released by expiry while its order is being recorded (ADR 0009 §8).

It reads nothing an intent says about size, risk or safety. From the intent it takes only
the instrument, the action, the worst entry price, the stop distance and the assumed costs.
Outages fail closed, as rejections:
- an engaged kill switch;
- no policy, or an invalid one;
- no account, or an invalid or stale one;
- for an entry, no allocation for the strategy version, or capital that cannot be counted.

A database that cannot be reached at all raises ``RiskUnavailableError``: nothing is
approved and nothing can be recorded.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Final, Literal

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import Principal, PrincipalKind, audit
from app.contracts.intents import TradeIntent, parse_decision
from app.core import accounts
from app.market_data.types import InstrumentRules
from app.risk import allocations, holds, kill_switch
from app.risk.account import (
    AccountState,
    Position,
    account_state,
    daily_baseline,
    instrument_rules,
)
from app.risk.policy import RiskPolicy
from app.risk.service import RiskUnavailableError, StoredPolicy, active_policy
from app.risk.sizing import Reserved, Sized, SizingInput, VersionBook, size_long

# The lifecycle states a paper intent may be acted on in. app.research.lifecycle is out of
# reach (risk imports no research code), so a test keeps this equal to the decision
# engine's PAPER_STATES.
PAPER_STATES: Final = frozenset({"paper_trading", "eligible_for_review", "approved_for_live"})
LIST_LIMIT: Final = 200

Check = Literal[
    "kill_switch",
    "policy",
    "account",
    "decision_integrity",
    "mode",
    "timing",
    "strategy_state",
    "strategy_hold",
    "instrument_allowed",
    "instrument_rules",
    "duplicate",
    "conflict",
    "concurrent_positions",
    "daily_loss",
    "drawdown",
    "no_position",
    "allocation",
    "sizing",
]


class NotATradeIntentError(Exception):
    """The decision is a no-trade: there is nothing to check."""


@dataclass(frozen=True)
class RiskCheck:
    id: int
    decision_id: int
    instrument: str
    action: str
    outcome: Literal["approved", "rejected"]
    quantity: Decimal | None
    notional: Decimal | None
    risk_amount: Decimal | None
    cash_required: Decimal | None
    binding_limit: str | None
    failures: list[dict[str, str]]
    inputs: dict[str, Any]
    expires_at: datetime | None
    evaluated_at: datetime
    by: str
    created: bool  # False when the intent already had its verdict

    @property
    def approved(self) -> bool:
        return self.outcome == "approved"


_SELECT = """
    SELECT c.*, p.name AS by FROM risk_checks c JOIN principals p ON p.id = c.principal_id
"""


def _check(row: Any, *, created: bool) -> RiskCheck:
    return RiskCheck(
        id=row.id,
        decision_id=row.decision_id,
        instrument=row.instrument,
        action=row.action,
        outcome=row.outcome,
        quantity=row.quantity,
        notional=row.notional,
        risk_amount=row.risk_amount,
        cash_required=row.cash_required,
        binding_limit=row.binding_limit,
        failures=row.failures,
        inputs=row.inputs,
        expires_at=row.expires_at,
        evaluated_at=row.evaluated_at,
        by=row.by,
        created=created,
    )


async def get_check(conn: AsyncConnection, check_id: int) -> RiskCheck | None:
    row = (await conn.execute(text(_SELECT + " WHERE c.id = :id"), {"id": check_id})).one_or_none()
    return None if row is None else _check(row, created=False)


async def list_checks(conn: AsyncConnection, limit: int = LIST_LIMIT) -> list[RiskCheck]:
    rows = await conn.execute(text(_SELECT + " ORDER BY c.id DESC LIMIT :n"), {"n": limit})
    return [_check(r, created=False) for r in rows]


@dataclass(frozen=True)
class _Pending:
    """An approved check that can still spend: capacity it will use. See `_pending`."""

    instrument: str
    action: str
    notional: Decimal
    risk_amount: Decimal
    cash_required: Decimal
    version_id: int


async def _pending(conn: AsyncConnection, account_id: str, now: datetime) -> list[_Pending]:
    rows = await conn.execute(
        text(
            "SELECT rc.instrument, rc.action, rc.notional, rc.risk_amount, rc.cash_required, "
            "d.version_id FROM risk_checks rc JOIN trade_decisions d ON d.id = rc.decision_id "
            "WHERE rc.account_id = :account AND outcome = 'approved' AND ("
            # No order yet: it reserves until it expires, because the executor records an
            # order only under this same lock and only before expiry (ADR 0009 §8).
            "(expires_at > :now AND NOT EXISTS ("
            "SELECT 1 FROM orders o WHERE o.risk_check_id = rc.id)) "
            # An order exists: it reserves whatever the approval's expiry says, until the
            # order is terminal and every fill is in the account, which then holds whatever
            # it did. A working, unknown or late-filled order never frees its capital early.
            "OR EXISTS (SELECT 1 FROM orders o WHERE o.risk_check_id = rc.id AND NOT ("
            "o.state IN ('filled', 'cancelled', 'rejected', 'expired') AND NOT EXISTS ("
            "SELECT 1 FROM fills f WHERE f.order_id = o.id AND NOT EXISTS ("
            "SELECT 1 FROM paper_account_snapshots s WHERE s.fill_id = f.id))))) ORDER BY rc.id"
        ),
        {"account": account_id, "now": now},
    )
    return [
        _Pending(r.instrument, r.action, r.notional, r.risk_amount, r.cash_required, r.version_id)
        for r in rows
    ]


def _reserved(pending: list[_Pending]) -> Reserved:
    opens = [p for p in pending if p.action == "open_long"]
    return Reserved(
        open_risk=sum((p.risk_amount for p in opens), Decimal(0)),
        cash=sum((p.cash_required for p in opens), Decimal(0)),
        exposure=tuple((p.instrument.split("-")[0], p.notional) for p in opens),
    )


def _dec(value: Decimal) -> str:
    return format(value, "f")


class _Verdict:
    def __init__(self, now: datetime) -> None:
        self.failures: list[dict[str, str]] = []
        self.inputs: dict[str, Any] = {"evaluated_at": now.isoformat()}

    def fail(self, check: Check, detail: str) -> None:
        self.failures.append({"check": check, "detail": detail})


def _breakers(v: _Verdict, policy: RiskPolicy, account: AccountState, baseline: Decimal) -> None:
    """Daily loss (since 00:00 UTC, net of deposits) and drawdown from the high-water mark.
    Both are computed from the account each time, so they reset only when the day turns or
    equity recovers. At the limit counts as tripped."""
    equity = account.equity
    loss = baseline - equity
    v.inputs["daily_baseline"] = _dec(baseline)
    if baseline > 0 and loss * 100 >= baseline * policy.max_daily_loss_pct:
        v.fail(
            "daily_loss",
            f"down {_dec(loss)} today from {_dec(baseline)}, "
            f"limit {_dec(policy.max_daily_loss_pct)}%",
        )
    hwm = account.high_water_mark
    if (hwm - equity) * 100 >= hwm * policy.max_drawdown_pct:
        v.fail(
            "drawdown",
            f"equity {_dec(equity)} is at least {_dec(policy.max_drawdown_pct)}% below the "
            f"high-water mark {_dec(hwm)}",
        )


def _allocation_room(
    v: _Verdict, capital: allocations.VersionCapital, pending: list[_Pending]
) -> Decimal | None:
    """The version's cash less the cash its pending approved entries will spend. Both
    come from this version alone, so no other version's capital is counted, and none is
    counted twice: an entry reserves until its fills are booked, then its fills count."""
    reserved = sum(
        (
            p.cash_required
            for p in pending
            if p.action == "open_long" and p.version_id == capital.version_id
        ),
        Decimal(0),
    )
    cash = capital.cash
    v.inputs["allocation"] = {
        "allocation_id": None if capital.allocation is None else capital.allocation.id,
        "amount": None if capital.allocation is None else _dec(capital.allocation.amount),
        "bought": _dec(capital.bought),
        "sold": _dec(capital.sold),
        "fees": _dec(capital.fees),
        "cash": None if cash is None else _dec(cash),
        "reserved_cash": _dec(reserved),
    }
    return None if cash is None else cash - reserved


def _version_book(
    v: _Verdict,
    capital: allocations.VersionCapital,
    account: AccountState,
    pending: list[_Pending],
) -> VersionBook | None:
    """The version's own book (ADR 0009 §5b, §5c).

    - base: the smaller of its allocation and its equity, its cash plus what it holds at
      the account's marks. Raising the allocation never lifts the base above what the
      version is worth.
    - open risk: for each holding, quantity * (mark - stop), nothing once the stop is at or
      above the mark: the rule the account uses for its positions. One version at a time
      holds an instrument (the duplicate check is account-wide), so the account position's
      stop is that version's stop.
    - exposure: each holding's value at the mark, by base asset.
    - reserved: the risk, cash and notional of its own approved entries still pending.

    A holding without a mark, or a negative one, cannot be valued: nothing is sized (fail
    closed)."""
    cash = capital.cash
    if capital.allocation is None or cash is None:
        return None
    held = {p.instrument: p for p in account.positions}
    equity = cash
    open_risk = Decimal(0)
    exposure: list[tuple[str, Decimal]] = []
    for instrument, quantity in capital.holdings:
        position = held.get(instrument)
        if quantity < 0 or position is None:
            v.fail(
                "allocation",
                f"version_valuation: the version holds {quantity:f} {instrument}, "
                "which the account cannot value",
            )
            return None
        value = quantity * position.mark_price
        equity += value
        open_risk += quantity * position.unit_risk
        exposure.append((instrument.split("-")[0], value))
    base = min(capital.allocation.amount, equity)
    reserved = _reserved([p for p in pending if p.version_id == capital.version_id])
    v.inputs["allocation"] |= {
        "equity": _dec(equity),
        "base": _dec(base),
        "open_risk": _dec(open_risk),
        "exposure": {asset: _dec(value) for asset, value in exposure},
        "reserved_open_risk": _dec(reserved.open_risk),
        "reserved_exposure": {asset: _dec(n) for asset, n in reserved.exposure},
    }
    return VersionBook(base, open_risk, tuple(exposure), reserved)


def _size(
    v: _Verdict,
    policy: RiskPolicy,
    account: AccountState,
    rules: InstrumentRules,
    intent: TradeIntent,
    reserved: Reserved,
    allocation_room: Decimal | None,
    version: VersionBook | None,
    *,
    legacy: bool,
) -> Sized | None:
    if intent.exit_policy is None:  # the contract requires one for open_long
        v.fail("decision_integrity", "an entry without a stop cannot be sized")
        return None
    if not legacy:
        # A distance under one tick may leave no price between the stop and the entry
        # (design §6). Judged at the reference, the lower of the prices expected.
        tick, distance = rules.price_increment, intent.exit_policy.stop_loss.distance_pct
        v.inputs["rules"]["price_increment"] = _dec(tick)
        if intent.entry.reference_price * distance < tick * 100:
            v.fail(
                "sizing",
                f"stop_unrepresentable: {_dec(distance)}% of "
                f"{_dec(intent.entry.reference_price)} is less than one tick of {_dec(tick)}",
            )
            return None
    request = SizingInput(
        instrument=intent.instrument,
        entry_price=intent.entry.worst_price,
        stop_distance_pct=intent.exit_policy.stop_loss.distance_pct,
        round_trip_bps=intent.expected_costs.round_trip_bps,
    )
    result = size_long(
        policy,
        account,
        rules,
        request,
        reserved,
        allocation_room=allocation_room,
        version=version,
    )
    v.inputs["sizing"] = {
        "entry_price": _dec(request.entry_price),
        "stop_distance_pct": _dec(request.stop_distance_pct),
        "round_trip_bps": _dec(request.round_trip_bps),
        "reserved_open_risk": _dec(reserved.open_risk),
        "reserved_cash": _dec(reserved.cash),
        "caps": {k: _dec(c) for k, c in result.caps.items()},
    }
    if isinstance(result, Sized):
        return result
    if result.reason == "no_allocation":
        v.fail("allocation", f"{result.reason}: {result.detail}")
        return None
    v.fail("sizing", f"{result.reason}: {result.detail}")
    return None


def _whole_increments(quantity: Decimal, rules: InstrumentRules) -> Decimal:
    inc = rules.size_increment
    return (quantity / inc).to_integral_value(rounding=ROUND_FLOOR) * inc


async def evaluate(
    conn: AsyncConnection, principal: Principal, decision_id: int, *, now: datetime
) -> RiskCheck:
    """The verdict on ``decision_id``, computed and stored on first request. Raises
    ``LookupError`` for an unknown decision and ``NotATradeIntentError`` for a no-trade."""
    if principal.kind not in (PrincipalKind.OWNER, PrincipalKind.SYSTEM):
        raise PermissionError("only the owner or the system may run risk checks")
    paper_account = await conn.scalar(
        text(
            "SELECT v.account_id FROM trade_decisions d "
            "JOIN strategy_versions v ON v.id = d.version_id WHERE d.id = :d"
        ),
        {"d": decision_id},
    )
    if paper_account is None:
        raise LookupError(f"decision {decision_id} not found")
    # The account's reservation lock: held by every check, allocation change and order
    # recording for an approval of this account, and taken before its balance lock.
    await accounts.lock(conn, "risk_checks", paper_account)
    existing = (
        await conn.execute(text(_SELECT + " WHERE c.decision_id = :d"), {"d": decision_id})
    ).one_or_none()
    if existing is not None:
        return _check(existing, created=False)
    row = (
        await conn.execute(
            text(
                "SELECT d.*, v.state AS version_state FROM trade_decisions d "
                "JOIN strategy_versions v ON v.id = d.version_id WHERE d.id = :id"
            ),
            {"id": decision_id},
        )
    ).one()
    if row.kind != "trade_intent":
        raise NotATradeIntentError(f"decision {decision_id} is a no-trade")

    v = _Verdict(now)
    instrument, action = row.instrument, row.action

    # The intent: re-verified against its hash, never trusted as stored.
    intent: TradeIntent | None = None
    try:
        parsed = parse_decision(row.body)
        if isinstance(parsed, TradeIntent) and parsed.content_hash() == row.content_sha256:
            intent = parsed
        else:
            v.fail("decision_integrity", "the stored intent does not match its hash")
    except ValidationError:
        v.fail("decision_integrity", "the stored intent no longer validates")
    if row.mode != "paper":
        v.fail("mode", f"a {row.mode} decision is not for trading")
    if intent is not None and not intent.decided_at <= now < intent.expires_at:
        v.fail(
            "timing",
            f"the intent is valid from {intent.decided_at.isoformat()} "
            f"until {intent.expires_at.isoformat()}",
        )
    if row.version_state not in PAPER_STATES:
        v.fail("strategy_state", f"the strategy version is now {row.version_state}")

    # Outages fail closed.
    switch = await kill_switch.current_state(conn)
    if switch.engaged:
        by = switch.last.by if switch.last else "?"
        reason = switch.last.reason if switch.last else "?"
        v.fail("kill_switch", f"engaged by {by}: {reason}")
    stored_policy: StoredPolicy | None = None
    policy: RiskPolicy | None = None
    account: AccountState | None = None
    # The policy, the balance, the reservations and the day's baseline are all the version's
    # own account's (D-A12): no limit counts across accounts.
    try:
        stored_policy = await active_policy(conn, paper_account, "paper")
        policy = stored_policy.policy
        if policy is None:  # active_policy only returns verified policies; fail closed
            raise RiskUnavailableError("invalid_policy", "the active policy did not verify")
        v.inputs["policy"] = {"id": stored_policy.id, "version": stored_policy.version}
    except RiskUnavailableError as exc:
        stored_policy, policy = None, None
        v.fail("policy", f"{exc.reason}: {exc.detail}")
    try:
        max_age = policy.max_state_age_seconds if policy is not None else None
        account = await account_state(conn, paper_account, now=now, max_age_seconds=max_age)
        v.inputs["account_snapshot_id"] = account.snapshot_id
    except RiskUnavailableError as exc:
        v.fail("account", f"{exc.reason}: {exc.detail}")

    if policy is not None and instrument not in policy.allowed_instruments:
        v.fail("instrument_allowed", f"{instrument} is not in the policy")
    rules = await instrument_rules(conn, instrument, now)
    if rules is None:
        v.fail("instrument_rules", f"no venue rules for {instrument}")
    elif not rules.trading_enabled:
        v.fail("instrument_rules", f"the venue has disabled {instrument}")
    else:
        v.inputs["rules"] = {
            "size_increment": _dec(rules.size_increment),
            "min_notional": None if rules.min_notional is None else _dec(rules.min_notional),
        }

    pending = await _pending(conn, paper_account, now)
    same = [p for p in pending if p.instrument == instrument]
    held: Position | None = None
    if account is not None:
        held = next((p for p in account.positions if p.instrument == instrument), None)

    quantity = notional = risk_amount = cash_required = None
    binding: str | None = None
    if action == "open_long":
        # A hold stops new exposure only; an exit from a held version is still checked.
        strategy_hold = await holds.is_held(conn, row.version_id)
        if strategy_hold is not None:
            v.fail(
                "strategy_hold",
                f"the strategy version is held by {strategy_hold.by}: {strategy_hold.reason}",
            )
        if held is not None:
            v.fail("duplicate", f"a position in {instrument} is already open")
        if any(p.action == "open_long" for p in same):
            v.fail("duplicate", f"an approved entry in {instrument} is still pending")
        if any(p.action == "close_long" for p in same):
            v.fail("conflict", f"an approved exit from {instrument} is still pending")
        if policy is not None and account is not None:
            opens = len(account.positions) + sum(p.action == "open_long" for p in pending)
            if opens >= policy.max_concurrent_positions:
                v.fail(
                    "concurrent_positions",
                    f"{opens} open or pending, limit {policy.max_concurrent_positions}",
                )
            _breakers(v, policy, account, await daily_baseline(conn, paper_account, now))
            room: Decimal | None = None
            book: VersionBook | None = None
            capital: allocations.VersionCapital | None = None
            try:
                capital = await allocations.capital(conn, row.version_id, account.quote_currency)
                room = _allocation_room(v, capital, pending)
                book = _version_book(v, capital, account, pending)
            except RiskUnavailableError as exc:
                v.fail("allocation", f"{exc.reason}: {exc.detail}")
            if (
                capital is not None
                and (capital.allocation is None or book is not None)
                and intent is not None
                and rules is not None
                and rules.trading_enabled
            ):
                model = await accounts.accounting_model(conn, paper_account)
                sized = _size(
                    v,
                    policy,
                    account,
                    rules,
                    intent,
                    _reserved(pending),
                    room,
                    book,
                    legacy=model == accounts.LEGACY_MODEL,
                )
                if sized is not None:
                    quantity, notional = sized.quantity, sized.notional
                    risk_amount, cash_required = sized.risk_amount, sized.cash_required
                    binding = sized.binding
    else:  # close_long: an exit reduces risk, so the breakers do not block it
        if any(p.action == "close_long" for p in same):
            v.fail("duplicate", f"an approved exit from {instrument} is still pending")
        if any(p.action == "open_long" for p in same):
            v.fail("conflict", f"an approved entry in {instrument} is still pending")
        if account is not None and held is None:
            v.fail("no_position", f"no open position in {instrument}")
        if held is not None and rules is not None and intent is not None:
            quantity = _whole_increments(held.quantity, rules)
            if quantity <= 0:
                v.fail("sizing", "the position is smaller than one size increment")
            notional = quantity * intent.entry.worst_price
            risk_amount = cash_required = Decimal(0)

    approved = not v.failures and quantity is not None and quantity > 0
    if not approved and not v.failures:  # cannot happen; fail closed all the same
        v.fail("sizing", "no quantity could be computed")
    stored_id = (
        await conn.execute(
            text(
                """
                INSERT INTO risk_checks (decision_id, account_id, instrument, action, expires_at,
                  outcome, quantity, notional, risk_amount, cash_required, binding_limit, failures,
                  inputs, policy_id, account_snapshot_id, evaluated_at, principal_id)
                VALUES (:d, :account, :i, :a, :x, :o, :q, :n, :r, :c, :b,
                  CAST(:f AS jsonb), CAST(:inputs AS jsonb), :pol, :acct, :t, :p)
                RETURNING id
                """
            ),
            {
                "d": decision_id,
                "account": paper_account,
                "i": instrument,
                "a": action,
                "x": None if intent is None else intent.expires_at,
                "o": "approved" if approved else "rejected",
                "q": quantity if approved else None,
                "n": notional if approved else None,
                "r": risk_amount if approved else None,
                "c": cash_required if approved else None,
                "b": binding if approved else None,
                "f": json.dumps(v.failures),
                "inputs": json.dumps(v.inputs, sort_keys=True),
                "pol": None if stored_policy is None else stored_policy.id,
                "acct": None if account is None else account.snapshot_id,
                "t": now,
                "p": principal.id,
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor=principal.name,
        action="risk.check_approved" if approved else "risk.check_rejected",
        payload={
            "check_id": stored_id,
            "decision_id": decision_id,
            "instrument": instrument,
            "action": action,
            "quantity": _dec(quantity) if approved and quantity is not None else None,
            "failed": sorted({f["check"] for f in v.failures}),
        },
    )
    created = (await conn.execute(text(_SELECT + " WHERE c.id = :id"), {"id": stored_id})).one()
    return _check(created, created=True)


async def evaluate_with_engine(
    engine: AsyncEngine, principal: Principal, decision_id: int, *, now: datetime
) -> RiskCheck:
    """``evaluate`` in its own transaction. An unreachable database is a
    ``RiskUnavailableError``: no verdict, so nothing is approved."""
    try:
        async with engine.begin() as conn:
            return await evaluate(conn, principal, decision_id, now=now)
    except (DBAPIError, OSError) as exc:
        raise RiskUnavailableError("database_unavailable", type(exc).__name__) from exc
