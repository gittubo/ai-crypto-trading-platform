# ADR 0009: Milestone 6: risk gateway

- Status: Accepted (slices A–E implemented)
- Date: 2026-12-11
- Context: M5 produces trade intents that carry no size. M6 is the independent,
  deterministic gate every intent must pass before M7's paper executor may act on it.
  CLAUDE.md §2 and blueprint §4.7 set the rules:
  - risk limits are external to agents and immutable to them;
  - changes need explicit owner action and re-authentication;
  - quantity is computed from trusted account state, never from an intent;
  - an unavailable risk service blocks new orders.

  Blueprint §15.6 makes the initial limits and capital budget the owner's to set, not
  something to infer. The plan's amendments A4 (a kill switch stored in the database) and
  A5 (outage semantics inside a monolith) are delivered here.

## 1. Risk policy v1 (implemented in slice A)

A risk policy is a typed, versioned document (`app.risk.policy.RiskPolicy`, contract
version 1). Every number is a `Decimal`; unknown fields are refused. It states:

| Field | Meaning |
|---|---|
| `environment` | `paper` only. A live policy cannot be expressed in v1; enabling live needs a new contract version and a migration, both reviewed. |
| `quote_currency` | The currency equity, notional and losses are measured in. |
| `allowed_instruments` | Instruments that may be traded. Each must be quoted in `quote_currency`. |
| `max_leverage` | Fixed at 1: spot only, no leverage. |
| `max_risk_per_trade_pct` | Equity lost if a position's stop is hit. |
| `max_open_risk_pct` | The sum of that loss across open positions. |
| `max_position_notional_pct` | One position's notional, as a share of equity. |
| `max_position_notional` | The same, as an absolute amount. |
| `max_asset_exposure_pct` | All positions in one base asset, as a share of equity. |
| `max_concurrent_positions` | How many positions may be open at once. |
| `max_daily_loss_pct` | Loss since 00:00 UTC that stops new orders for the rest of the day. |
| `max_drawdown_pct` | Fall from the equity high-water mark that stops new orders. |
| `max_state_age_seconds` | Account state older than this counts as an outage. |

The schema has **validation bounds**, not recommendations. They refuse values no
plausible policy needs and so catch typos:
- per-trade risk at most 5%;
- open risk at most 20%;
- daily loss at most 20%;
- drawdown at most 50%;
- notional at most 100% of equity, so there is no leverage.

Two consistency rules also apply:
- per-trade risk may not exceed open risk;
- the daily loss limit may not exceed the drawdown limit.

**No policy ships with the code.** The values are the owner's (blueprint §15.6): until the
owner publishes one, the risk gateway has nothing to approve against and approves nothing.

## 2. Publishing a policy: owner only, re-authenticated, append-only

- **Owner only.** `POST /risk/policies` takes an owner session; agent tokens can never be
  the owner, and there is no risk scope to grant. Each publish re-authenticates with the
  owner's password and a fresh TOTP code. That step uses the login's checks: a reused code
  step is refused, failed attempts count towards the lock-out, and both outcomes are audited
  as `auth.reauth_*`. Credentials are plain strings in the request model, so no validation
  error can echo them back.
- **Versioned.** Each publish names the version it replaces (`expected_version`, `null` for
  the first). A stale value is refused with 409, so two edits cannot silently overwrite
  each other. A policy identical to the active one is refused as unchanged.
- **Append-only.** `risk_policies` refuses UPDATE, DELETE and TRUNCATE (trigger). It only
  accepts an owner as publisher, and only the next version number. Each row stores the
  SHA-256 of the policy's canonical JSON and a required rationale. The publish is audited
  as `risk.policy_published`.
- **Fail closed on load.** The active policy is the newest version. Loading re-parses it
  under the contract and recomputes its hash. `RiskUnavailableError` is raised, with a reason,
  when:
  - there is no policy (`no_policy`);
  - the policy does not parse or its hash differs (`invalid_policy`);
  - the database cannot be reached (`database_unavailable`).

  Callers treat every one of these as "approve nothing" (A5).

## 3. Agents have no path to risk

An import-linter contract forbids the model layer from importing `app.risk`. The model
layer is `app.knowledge`, `app.research`, `app.decisions` and `app.explanations`, the same
sources as the execution contract. A second contract keeps `app.risk` from importing model
clients or the code that calls them. `tests/test_architecture.py` checks both against the
real import graph, so the model layer cannot reach risk by moving code.

## 4. Kill switch (implemented in slice B)

The switch's state is the newest row of `kill_switch_events`, an append-only PostgreSQL
table (A4), so it works without the API. Each row records:

- the action (`engage` or `release`) and a reason;
- the open-position policy, `leave_open`, the only one that exists, so engaging never
  closes positions;
- the route it came through (`api`, `cli` or `sql`) and the principal.

- **Who may change it.** The owner may engage it without re-authentication, because
  speed matters more than friction there. The `kill-switch-cli` system principal, which
  the migration creates, may also engage it. Only the owner may release it, and only with
  the password and a fresh TOTP code. Agents can neither read nor change it. The API, the
  service and a database trigger each enforce this, so a raw-SQL insert is held to the same
  rules.
- **Append-only.** The trigger refuses UPDATE, DELETE, TRUNCATE and an insert that repeats
  the last action. It serialises inserts with an advisory lock. Engaging an engaged switch
  through the service is a no-op that reports `changed: false`.
- **Fail closed.** `ensure_trading_allowed(engine)` raises `TradingHaltedError` while the
  switch is engaged, and also when its state cannot be read (a database error). Slice D's
  risk checks call it first, and M7's executor before every order.
- **Routes.** These are `GET /risk/kill-switch`, `POST /risk/kill-switch/engage` and
  `POST /risk/kill-switch/release`, plus `python -m app.cli kill-switch status|engage`. The
  CLI and SQL routes and the exchange-side backstop (revoke the key, stop the worker) are in
  [the runbook](../runbooks/kill-switch.md).

## 5. Account state and sizing (implemented in slice C)

**The paper account.** It is an append-only list of snapshots (`paper_account_snapshots`).
Each snapshot holds cash, equity, the high-water mark and the open positions, valued at
marks taken at `as_of`. Risk reads only the newest snapshot, and never an account figure
from an intent or a model.
- Until M7 the only writer is the owner's deposit (`POST /risk/account/deposits`). The
  amount is capital, which is the owner's to choose (blueprint §15.6), so the API
  re-authenticates first.
- A deposit adds its amount to cash, equity and the high-water mark alike. New money is
  not a gain, so it cannot hide a drawdown.
- A trigger allows only the owner to write, fixes the account currency, and keeps `as_of`
  from going backwards. It checks each deposit's sums, and refuses a deposit while
  positions are open. The table is append-only.
- M7 adds fills, marks and reconciliation as further snapshot sources, by migration.

**Loading fails closed** with `RiskUnavailableError`:
- `no_account`: the owner has not funded it;
- `invalid_account`: the snapshot does not parse, or equity is not cash plus the positions
  at their marks, or the high-water mark is below equity;
- `stale_account`: positions are valued at marks older than the policy's
  `max_state_age_seconds`. A cash-only account needs no prices and does not go stale.

**Instrument rules** are the venue's point-in-time rules (migration 0002): price and size
increments, minimum notional, and whether trading is enabled. An unknown instrument, or a
time before the first observation, gives no rules, and nothing is sized.

**Sizing** (`app/risk/sizing.py`) is pure. Each limit gives a cap on quantity:
- risk per trade and the open risk left, using the loss per unit if the stop is hit, with
  round-trip costs;
- position notional as a share of equity, and as an absolute amount;
- the exposure left in the base asset;
- cash, including the entry-side cost, because there is no leverage;
- what is left of the strategy version's own allocation (§5a), at the same cash cost per
  unit. Without an allocation nothing is sized (`no_allocation`).

The quantity is the smallest cap rounded down to the size increment. The result is refused
below one increment or below the venue minimum notional.

Prices are adverse on purpose:
- the entry is the intent's worst acceptable price;
- the stop is re-measured from that price;
- open risk is measured from each position's mark to its stop.

Every step but division is exact, and division rounds toward zero. Property tests check
with exact fractions that no limit is ever exceeded, and that one more increment would
exceed one.

## 5a. Virtual capital allocations per strategy version (paper evidence v2, part 1)

Each strategy version trades only the paper capital the owner allocates to it. This gives
every version its own capital base, so its drawdown can be measured on its own (ADR 0011
§9) rather than inferred from an account shared with other versions.

**Owner only, no default.** `POST /strategies/{id}/versions/{n}/allocation` sets the
version's allocation to an absolute amount, and needs the owner's password and a fresh TOTP
code. Agents cannot read or set allocations. A version without an allocation opens nothing;
zero is an allocation that opens nothing either. Allocations are for paper only.

**An event log.** `strategy_allocations` (migration 0032) is append-only: each row sets one
version's allocation, and the newest row per version is in force. Every change is kept and
audited (`risk.allocation_set`). A trigger checks again that the writer is the owner, the
version is neither retired nor live, the account is funded and in the same currency, and
that the allocations of all versions not retired, this one at its new amount, do not exceed
the account's equity. The service checks the same, under the risk-check and account locks.

**How the cap counts capital.** Over the version's whole life, from its own fills:

    version cash = allocation + sale proceeds − purchase cost − fees

| Item | How it counts |
|---|---|
| Allocated capital | The newest allocation, an absolute amount. Raising or lowering it adds or removes capital; earlier fills still count. |
| Open position exposure | Its purchase cost has left the version's cash. It returns only as sale proceeds. |
| Realised P&L | Included, as proceeds less cost. |
| Unrealised P&L | Never spendable. A position's value at the mark counts in equity and drawdown (ADR 0011 §9), not in the cap. |
| Fees | Deducted when charged, on both sides. A fill in another currency fails closed (`allocation_currency`). |
| Reserved funds | Approved entries of this version still pending reserve their `cash_required`, which includes the entry-side cost. |
| Available capital | Version cash less those reservations. Each entry is sized so its `cash_required` fits in it. |
| Several orders | Checks run one at a time under the `risk_checks` advisory lock, and each sees the approvals before it. An approval reserves until its order is terminal and every fill is booked (§8), whatever its expiry once it has an order, and its fills count from when they are recorded. Between those two moments a fill is counted twice: conservative, never missing. |

Exits, stops and take-profits need no room and are never blocked by an allocation. The
account-wide cash limit still applies on top, so no version can spend cash the account does
not have. Lowering an allocation below what the version has committed is allowed: the room
goes negative, new entries are refused (`no_capacity`, binding `allocation`), and nothing is
sold.

**An allocation change never resets the evidence.** The version's paper drawdown is measured
on a unitised NAV (ADR 0011 §9a, paper evidence v2 part 3): an allocation change buys or redeems units at the current
NAV, so losses and the high-water mark carry through it. The only fresh baseline is a new
strategy version.

**Spot and long only.** A buy spends quote currency and a sell returns it; there is no
borrowing, margin or short position. Futures and shorts would need their own valuation,
exposure, leverage, margin and liquidation-risk calculations. None of that is built, and
futures stay research-only (CLAUDE.md §2.8).

## 5b. Sizing on the version's own capital (M8 corrective)

The acceptance review found that position sizing could exceed what a strategy's allocation
supports: risk per trade and position notional were sized on the whole paper account's
equity, and the allocation capped only cash. Sizing now also applies two version limits
(`binding_limit` values, no migration needed):

    version base = min(allocation, version cash + Σ open holdings × account marks)

- `version_risk_per_trade`: the entry's risk at its stop is at most
  `max_risk_per_trade_pct` of the version base;
- `version_position_notional_pct`: its notional is at most `max_position_notional_pct` of
  the version base.

The account-wide limits still apply on top. A loss lowers the base; a larger allocation
never lifts it above what the version is actually worth. A holding without a mark, or a
negative holding, fails the check (`allocation`, "version_valuation") rather than guess.
Open-risk and asset-exposure caps were then still account-wide only; §5c adds them per
version.

## 5c. Per-version open risk and asset exposure (pre-M9 fix 1)

Every entry is now held to the owner's policy at two levels at once: the whole paper
account, and the strategy version that proposed it. No new policy fields: the version
level applies the same owner-set percentages to the version base of §5b. Sizing takes the
smallest room of all limits; `binding_limit` names the one that bound.

**What counts as exposure and open risk.** Both levels count the same three things:

1. *Open positions.* For each instrument with a quantity `q > 0`, at the account's mark
   `m` and the position's stop `s`:
   - exposure in the base asset (BTC for BTC-USD) = `q × m`;
   - open risk = `q × max(m − s, 0)`, the loss from the mark to the stop. A position whose
     stop is at or above its mark has locked in a gain and carries no open risk.
   At account level these are the account's positions. At version level they are the
   version's own net holdings from its fills (bought − sold per instrument), valued at the
   account's mark for that instrument and its stop. The duplicate-position check is
   account-wide, so one version holds any instrument; the account position's stop is
   that version's stop.
2. *Pending approvals.* An approved entry with no order yet that has not expired.
3. *Outstanding orders.* An approved entry whose order is not terminal, or is terminal but
   has a fill not yet in the account (§8).

For 2 and 3 the approved figures are reserved: `risk_amount` (risk at the stop) as open
risk, `notional` as exposure in the instrument's base asset, and `cash_required` as cash.
The account level reserves every such approval; the version level reserves those whose
decision came from that version. A reservation is released only as §8 says, never by an
allocation change.

**The caps.** With `B` the version base, `E` the account's equity and `P` the policy:

| limit | room |
|---|---|
| `open_risk` | `E × P.max_open_risk_pct − account open risk − all reserved risk` |
| `asset_exposure` | `E × P.max_asset_exposure_pct − account exposure(asset) − all reserved exposure(asset)` |
| `version_open_risk` | `B × P.max_open_risk_pct − version open risk − version reserved risk` |
| `version_asset_exposure` | `B × P.max_asset_exposure_pct − version exposure(asset) − version reserved exposure(asset)` |

(percentages divided by 100). A negative room sizes to zero and the check is rejected
(`sizing`). Because every version's reservations and holdings are also in the account's
figures, several versions together can never exceed the account's caps, whatever each
version's own room.

**Valuation.** A version holding with no account mark, or a negative holding, fails the
check (`allocation`, "version_valuation") rather than guess. The account itself is refused
when its state is older than `max_state_age_seconds` (§6), so marks are never stale here.

**Serialisation.** Every check, allocation change and order recording for an approval holds
`RESERVATION_LOCK`, then the account lock. A check therefore sees every earlier approval
and the allocation as it stands; an allocation lowered while a check waits is the one that
check uses.

**Database backstop.** Migration 0035 adds a `BEFORE INSERT` trigger on `risk_checks`: an
approved `open_long` must belong to a version with an allocation above zero, and its
`cash_required` may not exceed that allocation, nor its `risk_amount` the allocation ×
`max_risk_per_trade_pct`, nor its `notional` the allocation × `max_position_notional_pct`
or × `max_asset_exposure_pct`, under the policy the check names. The allocation is an
upper bound of the base, so the trigger is a coarse backstop; the mark-dependent caps above
live in the application, under the lock. Allocations and policies are writable only by the
owner (application role checks and database guards, §2, §5a); an agent principal can change
neither, nor write `risk_checks`.

## 6. Pre-trade checks and circuit breakers (implemented in slice D)

**A check is a verdict on one stored paper intent** (`POST /risk/checks`, owner only, or
the system principal that M7's worker will run as). The service:
- takes an advisory lock, so checks run one at a time and each one sees the approvals
  before it;
- returns the existing verdict if the intent already has one. The first verdict is final,
  so asking again cannot turn a rejection into an approval;
- runs every check and records every failure, not only the first;
- appends the verdict to `risk_checks` with the inputs it used: the policy id and version,
  the account snapshot, the venue rules, the daily baseline, and the sizing caps. It then
  audits `risk.check_approved` or `risk.check_rejected`.

Nothing here places an order. An approval is good until the intent's `expires_at`, the
next bar's close. M7's executor will act only on an approval that is still valid.

**The checks.** Each failure is recorded under its name:
- `decision_integrity`: the stored intent is parsed again and its hash compared. A stored
  body is never trusted as is.
- `mode`: only paper intents. Research decisions are not for trading.
- `timing`: `decided_at ≤ now < expires_at`.
- `strategy_state`: the version is still in a paper state when checked. Pausing a strategy
  after it decided blocks the intent.
- `kill_switch`: engaged blocks everything, exits included. How open positions are handled
  stays the operator's call (§4).
- `policy` and `account`: each outage case (A5) is a named failure. These are no policy,
  an invalid policy, and no, invalid or stale account. An unreachable database gives no
  verdict at all (`RiskUnavailableError`, 503).
- `instrument_allowed` and `instrument_rules`: the instrument is in the policy, and the
  venue's rules at that moment exist and allow trading.
- For an entry (`open_long`):
  - `duplicate`: a position is open, or an approved entry is pending, in the instrument;
  - `conflict`: an approved exit is pending;
  - `concurrent_positions`: open positions plus pending entries reach the limit;
  - the breakers;
  - `allocation`: the version has an allocation, and its capital can be counted (§5a);
  - `sizing` (§5).

  Pending approvals reserve their risk, cash and exposure, so two entries checked one after
  the other cannot together exceed a limit. A pending entry also reserves its cash in its
  own version's allocation, and only there.
- For an exit (`close_long`): `duplicate`, `conflict` and `no_position`. The quantity is
  the whole position, rounded down to the size increment. The breakers do not apply:
  an exit reduces risk.

**Circuit breakers.** Both are computed from the account each time, so they reset only when
the day turns (UTC) or equity recovers. Reaching the limit counts as tripped.
- `daily_loss`: the loss from the day's baseline reaches `max_daily_loss_pct`. The
  baseline is equity at 00:00 UTC plus deposits since, so new money neither hides a loss
  nor counts as a gain.
- `drawdown`: equity is `max_drawdown_pct` or more below the high-water mark.

**The table** is append-only, under a trigger, and only the owner or a system principal may
write to it. A constraint ties each outcome to its shape:
- an approval has no failures, a positive quantity and notional, non-null risk and cash,
  and its policy, account snapshot and expiry;
- a rejection has at least one failure and no quantities.

The constraint is wrapped in `coalesce(…, false)`, because a CHECK whose expression is NULL
passes.

## 7. Web views (implemented in slice E)

The `/risk` page shows the owner the kill switch, the paper policy, the paper account and
pre-trade checks. It sends the owner's requests. The API enforces every rule; the page
only reports what the API says.
- The browser reaches the risk endpoints through the same-origin proxy. Its allowlist now
  includes `risk`. As before, it passes only the session cookie and the CSRF header, never
  an Authorization header.
- An outage is stated in plain words: no policy, an invalid policy, no account, or a stale
  account. Nothing on the page suggests a trade can pass while one holds.
- **No default limits.** The first policy form is blank, and an empty field is refused with
  "there is no default". A later version starts from the active policy. The page checks
  the API's bounds and cross-field rules before sending, so a typo does not spend a TOTP
  code. Decimals are compared as strings, never as floating point.
- Publishing a policy, releasing the kill switch and depositing paper cash ask for the
  password and a fresh code. These are read from the form when it is sent and kept nowhere.
  After a refusal both fields are cleared, because a code is single-use. Engaging the kill
  switch asks only for a reason.
- Checks are run by decision number, and the page lists each verdict with every failed
  check and its detail. An approval is shown as valid until its intent expires, then as
  expired.
- Pure helpers in `apps/web/lib/risk.ts` have unit tests. A browser smoke run against a
  live API covered sign-in, the outage messages, a refused re-authentication, publishing,
  a deposit, engaging and releasing the kill switch, and an unknown decision.

## 8. Reservation lifecycle and concurrency (M6 corrective)

**The gap it closes.** Until this change an approval stopped reserving as soon as its
intent expired, even when its order was still working or had filled at the venue without
the fill being synced or booked yet. A second entry checked in that window could be sized
against capital the first order could still spend. The executor also checked expiry
without the lock, so a check could release an approval as expired while that approval's
order was being recorded.

**The lifecycle.** An approved check reserves its `cash_required`, its risk and its
exposure from the moment it is recorded until one of these holds:

| State of the approval | Reserves? |
|---|---|
| No order, `expires_at > now` | Yes |
| No order, `expires_at <= now` | No: the executor will not record an order for it |
| Order `pending_submit`, `open`, `partially_filled` or `unknown` | Yes, whatever the approval's expiry |
| Order terminal (`filled`, `cancelled`, `rejected`, `expired`), a fill not yet booked into the paper account | Yes |
| Order terminal, every fill booked | No: the account now holds what it did |

- Expiry releases an approval only while it has no order.
- An order releases its approval only once the account holds everything it did. That
  covers a delayed fill: one filled at the venue before the approval expired but synced
  or booked after.
- An order of unknown outcome keeps reserving until reconciliation settles it.
- A partly filled order reserves its whole `cash_required` until its fills are booked,
  while those fills also count in the account. That overstates usage and is conservative.

**One lock.** `RESERVATION_LOCK` (`pg_advisory_xact_lock(hashtext('risk_checks'))`) is held
by:
- `evaluate`;
- `set_allocation`, which then takes the account lock;
- the executor's order-recording transaction.

Under the lock, the executor first looks again for an order already recorded for the
approval. It then rechecks expiry against the clock as it is at that moment, and records
the order only if the approval is still valid. A check that saw an approval as expired,
and its capital as free, can therefore never see an order for that approval appear later.
The executor takes no account lock, so the lock order (risk checks, then account) holds
everywhere.

**Tests.**
- `tests/execution/test_reservation.py` covers the lifecycle above:
  - a delayed fill;
  - an unfilled expiry;
  - a partial fill;
  - the executor's expiry recheck;
  - the executor waiting on the lock.
- `tests/risk/test_concurrency.py` runs checks and allocation changes at the same time.
  Each runs on its own connection and transaction, under the real lock, queued behind a
  gate connection and seen waiting in `pg_locks`. It verifies that:
  - two or three strategies never commit the same cash;
  - each check sees the approvals granted before it as pending;
  - one version's two entries stay within its allocation;
  - concurrent allocations never exceed equity;
  - an allocation lowered during a check is seen whole, before or after the check, never
    half-applied.

  With the lock removed from `evaluate`, the check races fail. The allocation race still
  holds without it because the database trigger rechecks the total.

## Consequences

- Nothing can be approved until the owner publishes a policy. That is deliberate.
- A live policy needs a contract change, so it cannot be enabled by data alone.
- Re-authentication consumes a TOTP step. A publish that then fails (for example on a
  version conflict) needs a new code.
- After migration 0032, no version has an allocation, so no paper entry is approved until
  the owner allocates. Exits and protective orders are unaffected. This is deliberate: there
  is no default capital (§5a).
- The strategy page lists each version from walk-forward on with its allocation, its
  capital and every change, and sets it with the password and a fresh code. Helpers in
  `apps/web/lib/strategies.ts` have unit tests.
