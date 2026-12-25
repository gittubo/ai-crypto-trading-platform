# ADR 0010: Milestone 7: paper execution and reconciliation

- Status: Accepted (slices A-F implemented)
- Date: 2026-12-11
- Context: M6 approves or rejects each paper trade intent and sizes the approvals. M7
  turns approvals into simulated orders and fills, keeps the paper account from those
  fills, and reconciles local order state against the venue's. Rules that apply:
  - CLAUDE.md §2: live trading stays disabled, and the system fails closed.
  - CLAUDE.md §8 and blueprint §4.8:
    - idempotent client order ids;
    - a durable order state machine;
    - partial fills;
    - reconciliation before any retry after a timeout;
    - the venue is authoritative for fills and balances.
  - Plan amendments:
    - A3: execution runs in its own worker process;
    - A9: a conservative paper fill model;
    - A12: alerts are durable records first.
  - D11: alerts are Postgres records, then Telegram.

  M7 acceptance (blueprint §12):
  - no real order can be sent;
  - timeouts and duplicate events are handled safely;
  - fees and slippage are represented;
  - paper results are visibly labelled as simulated.

## 1. What M7 does not do

- **No live adapter is written.** The only `ExecutionAdapter` is the paper venue.
- **No exchange keys are read, stored or configured.**
- `require_paper(adapter)` runs before every order. It refuses an adapter that reports
  itself live, and it calls `require_live_trading_permitted`, which always raises in this
  build (ADR 0002). So even a future live adapter could not be used by accident.
- **D1b, the trading venue, stays the owner's decision.** The paper venue fills against
  the stored public candles (D1a, Coinbase Exchange). It makes no assumption about where
  live orders would go.
- **D4 says "one VPS from M7".** Its region is chosen with D1b, so the deployment is
  deferred until the owner decides D1b. Everything in M7 runs locally and in CI.

## 2. The adapter interface (slice A)

`app.execution.adapter.ExecutionAdapter` is venue-neutral. Everything specific to a venue
stays behind it.

| Call | Contract |
|---|---|
| `place(request)` | Idempotent on `client_order_id`: placing an id twice returns the first order and never creates a second. |
| `lookup(client_order_id)` | The venue's view of the order, or `None` if the venue never received it. |
| `cancel(client_order_id)` | Cancels what is left. Fills already made stay. |
| `fills(client_order_id)` | Every fill, each with a venue fill id that is unique and stable. |

Balances and health join the interface with reconciliation in slice D.

A send whose outcome is not known (a timeout, a dropped connection) raises
`OrderOutcomeUnknownError`. The order then becomes `unknown`, and nothing is sent again for
it until `lookup` has answered (§4).

## 3. Client order ids (slice A)

A client order id is a UUID derived from what the order is for:
`uuid5(namespace, "<purpose>:<key>")`. There are three purposes:
- `decision`: keyed by the intent's `decision_key`;
- `stop` and `take_profit`: keyed by the position they protect.

So one decision can only ever become one order. A retry, a duplicate job or a restarted
worker produces the same id, and the venue's idempotency turns a repeat into a lookup.

A UUID suits every venue we may meet. It fits the common 36-character limit, and
Coinbase requires one.

## 4. The order state machine (slice A)

```
pending_submit ──► unknown ──► (lookup: not at the venue) ──► pending_submit
      │               │
      ▼               ▼
open ─► partially_filled ─► filled
  │            │
  └────────────┴─► cancelled | expired
pending_submit/unknown ─► rejected
```

- **Written ahead.** An order is recorded as `pending_submit` before it is sent. A crash
  between the record and the send leaves a known order to reconcile, never an unknown one.
- **Terminal states:** `filled`, `cancelled`, `rejected` and `expired`. Nothing leaves
  them. A cancelled or expired order may carry partial fills.
- **A timeout makes an order `unknown`.** The next step is always `lookup`:
  - If the venue has the order, its state is adopted.
  - If the venue has never seen it, the order may be sent again with the same client order
    id, at most `MAX_SUBMIT_ATTEMPTS` (3) times in all. After that it is `rejected` as
    `not_placed`. Nothing is retried blind.
- **The venue's snapshot decides the state.** The filled quantity never decreases.
  - A snapshot older than the last one applied is ignored, which handles out-of-order
    delivery.
  - An identical one is a no-op, which handles duplicates.
  - A snapshot that contradicts a terminal state raises `ReconciliationMismatchError`, and
    so does one that is impossible: filled above the quantity, `open` yet fully filled, or
    `rejected` with fills. Slice D turns that error into an alert and stops new orders.
- **Fills are matched by venue fill id.** A repeated fill is ignored. The same id with
  different content is a mismatch.

## 5. The paper fill model (slice A, A9)

The paper venue fills against stored candles. Each fill uses only a candle that has closed
at or after the order's `not_before`.

**Costs.** For each component, the model uses the larger of the intent's expected costs and
a fixed floor:

| Floor | Value |
|---|---|
| Fee, every fill, taker or maker | 60 bps |
| Half spread | 5 bps |
| Slippage | 10 bps |

These floors are a modelling choice, not a risk limit. The fee is set high on purpose
while D1b is open, and is revisited when a venue is chosen. Paper can therefore only be
as optimistic as the research that proposed the trade, never more.

**Order types.**
- **Market** (the intent's `market_next_open`). It fills at the open of the first bar that
  starts at or after `not_before`:
  - buy at `open × (1 + half spread + slippage)`, rounded up to the price increment;
  - sell at `open × (1 − …)`, rounded down.

  If that price is beyond the intent's `worst_price`, nothing fills
  (`price_protection`). The order may not fill on a bar that closes after `expires_at`.
- **Stop (sell)**, the protective stop. It triggers when a bar's low reaches the stop, and
  fills at `min(open, stop)` less spread and slippage. A gap through the stop fills at the
  open, not at the stop.
- **Limit (sell)**, the take profit. It fills only if the bar's high trades *through* the
  limit (strictly above), and then at the limit. It never fills at the touch, and no price
  improvement is assumed.

**Volume.** One bar fills at most 10% of its volume (`MAX_PARTICIPATION`), rounded down to
the size increment. That cap is what produces partial fills:
- a market order fills on one bar only, and its remainder expires;
- stops and take profits keep working bar after bar until they are filled.

A fill below one size increment or below the venue's minimum notional does not happen.

All arithmetic is exact `Decimal`. Prices round against the trader, and fees round up to
1e-8 of the quote currency.

## 6. Slices

| Slice | Delivers |
|---|---|
| **A** ✅ | This ADR; venue-neutral order types; the adapter protocol and `require_paper`; client order ids; the state machine; the paper fill model. Pure code, property tests. |
| **B** ✅ | Migration: the local `orders`, `order_events` and `fills` tables, append-only, and the paper venue's own book. The paper adapter. The executor: it acts only on an unexpired approval, checks the kill switch before recording and again before sending, writes ahead, then sends. |
| **C** ✅ | Portfolio accounting. Fills, marks, stops and take profits become paper account snapshots (new sources, by migration). Fees and realised and unrealised PnL are kept per strategy version. |
| **D** ✅ | Reconciliation and alerts (A12, D11). Unknown and open orders are looked up by client order id, and fills and balances are compared with the venue. A mismatch records an alert and stops new orders. Owner acknowledgement. Telegram delivery is designed but needs an owner-provided bot token. |
| **E** ✅ | The execution worker process (A3): its own CLI command and compose service, running only the execution job kinds. A test checks that its import closure holds no model client. PnL attribution reports. |
| **F** ✅ | Web views: orders, fills, positions, PnL and alerts, each labelled "Simulated (paper)". |

## 7. The executor and the paper venue (slice B)

**Tables** (migration 0023). The executor writes `orders`, `order_events` and `fills`; the
venue writes its own book, `paper_venue_orders` and `paper_venue_fills`. The database
enforces the following with checks and triggers, not just the code:

- `orders.venue` must be `paper`; a live venue needs a reviewed migration.
- Each risk check, and so each decision, has at most one order.
- What was asked (instrument, side, type, quantity, prices, times, costs) never changes.
- A terminal order never changes, and fills and send attempts never go down.
- Orders cannot be deleted or truncated.
- Events and fills, on both sides, are append-only. A venue order changes only while open.

**Executing an approval.** `Executor.execute(risk_check_id)` does the following in order:
1. `require_paper`, before anything else;
2. refuses a rejected or expired approval, and an intent that no longer matches its hash
   or the approval's action and instrument;
3. checks the kill switch;
4. records the order (`pending_submit`), with an event and an audit event. It does this
   under the risk gateway's reservation lock, after looking again for an order already
   recorded and rechecking expiry against the clock at that moment, so an approval a check
   has released as expired never gains an order (ADR 0009 §8);
5. checks the kill switch again: an order caught here is withdrawn (`cancelled`,
   `kill_switch`) and never sent;
6. counts the send, then sends.

The order is a market order for the approved quantity, protected at the intent's
`worst_price`, and valid until the intent's `expires_at`. Asking again for the same
approval returns the same order.

**Keeping an order in step.** `Executor.sync(client_order_id)` reads the venue's fills,
then its order. An order the venue does not have is sent again, under the same id, only
while attempts remain. One the venue had accepted and no longer has is a mismatch. New
fills are recorded once. Every local change is a conditional update on the state it was
read in, so a second writer fails (`ConcurrentOrderUpdateError`) instead of overwriting.

**An order recorded but never sent** (plan revision 1.46). A process can end between
recording an approval's order and sending it. A later pass then sends it, or withdraws it
(`cancelled`):
- while its approval is valid it is sent. A buy goes only after a completed monitor pass,
  and only if its strategy version is not held. An exit goes after the pass has reconciled
  and before it places stops, and only while the venue holds what our fills do; otherwise
  it waits;
- once the approval has expired it is withdrawn (`approval_expired`), and so is a buy whose
  version is held (`strategy_held`) or whose account is paused (`entries_paused`), or one the
  trading gate stops (`kill_switch`);
- if the hold state cannot be read, a buy waits for the next pass. It also waits, with its
  reservation, while a halt already stopped the pass before its turn came;
- a buy whose send had started and that the venue's lookup does not find is checked for the
  same two things before it is sent again. If its approval has expired or its version is
  held, it is closed as `rejected`, `not_placed`, with the cause as the event. If the hold
  state cannot be read, it waits. This happens during reconciliation, before the monitor
  pass, so a hold the monitor places in that same pass comes too late for it.

Withdrawing a buy frees its reservation. Withdrawing an exit, whose recording had already
cancelled the position's stop, lets the same pass place a new stop, if stops are allowed.

**Refinements to §5 made in this slice.**
- The venue matches on M5 bars (`MATCH_INTERVAL`).
- An order cannot fill on a bar that opened before it reached the venue: the venue moves
  `not_before` up to the next M5 boundary after placement. An order that would then expire
  before it could trade is refused.
- The venue's costs are those the executor recorded with the order (`orders.costs`, the
  intent's costs raised to the floor). Without a local order, it uses the floor.
- A market order fills at its bar's open; a stop or a limit is known to have filled when
  its bar closes.

The stop and take-profit orders that protect a filled entry are placed in slice C, with
the accounting that knows the position.

## 8. Paper accounting (slice C)

Slice C lands in two parts: accounting first (this section), then the protective stop and
take-profit orders.

**Sources** (migration 0024). `paper_account_snapshots` gains two sources beside the owner's
`deposit`:
- `fill`: one snapshot per recorded fill. `fill_id` references `fills` and is unique, so a
  fill is applied at most once.
- `mark`: the open positions revalued at stored prices.

Both are written by the system principal `paper-execution`, seeded by the migration.
Risk still reads only the newest snapshot (ADR 0009 §5), so the account it checks against
is the one the fills produced.

**What the database checks.** The trigger re-checks every snapshot, whoever writes it:
- deposits come only from the owner, and fills and marks only from a system principal;
- equity is cash plus each position's quantity times its mark (the deposit rules of
  migration 0021 are kept and checked first);
- the high-water mark is the greater of the previous one and the new equity;
- a mark changes prices only: cash and every position's quantity, entry and stop stay;
- a fill moves cash by its notional and fee (out for a buy, in for a sell), moves its own
  instrument's quantity by the fill's quantity, and leaves every other position as it was.

**Applying fills** (`apply_fills`). Fills are applied in the order they were recorded,
under the same advisory lock the trigger takes. A buy:
- needs the stop distance of the intent that led to it; without one it is refused;
- may not spend more cash than the account holds;
- sets the average entry, rounded up to 1e-12, and re-measures the stop from that entry,
  rounded down to the instrument's tick. The stop protects what was actually paid, not
  the price the intent expected;
- marks its instrument at the fill price.

A sell reduces the position and may never sell more than is held. Quantities, prices and
fees come from the venue's fills; nothing from the intent but its stop distance is used.

**`as_of`** is the time of the oldest mark in the snapshot. A fill sets it to the fill's
time only when no other position is open; otherwise it stays where it was, so a fill never
makes an older mark look fresh. It never goes backwards.

**Marks** (`mark`). Each open position is marked at the close of the newest closed M5 bar
of its instrument within the last day. If any position has no such bar, or the oldest of
the new prices is no newer than the current `as_of`, nothing is written: a missing price is
never filled in or carried forward.

**Attribution** (`attribute`, `pnl_by_version`). Fills are grouped by strategy version and
instrument and costed at average cost. Realised PnL is the sale price less the average
cost; fees are reported on their own, and `net` is realised plus unrealised less fees. An
open quantity without a mark has no unrealised figure, rather than a guessed one. Every
row carries the basis `simulated (paper)`.

**Reservations.** An approval used to reserve cash and risk until its intent expired, even
after its fill had been applied, which also blocked an exit until then. From C2 an approval
stops reserving once its order is terminal and every fill of that order is in the account
(§9). Until both hold it still reserves, so exposure is never missing from both the
reservations and the account.

The execution worker (slice E, §13) calls `apply_fills` and `mark` once a minute.

## 9. Protective orders (slice C)

**Placing them** (`Executor.protect(entry)`). An entry is protected once its order is
terminal and its fill is in the account. Until then `protect` returns nothing and can be
asked again. It records, then sends:
- a **stop**: a stop sell for the quantity held, at the position's stop (re-measured from
  the fill, §8);
- a **take profit**, when the intent has a target: a limit sell for the same quantity, at
  the target distance from the average entry, rounded up to the tick.

Both are `good till cancelled` and name their entry (`parent_order_id`). Their client order
ids are derived from the entry's, so asking again returns the same orders and sends what is
still unsent. An entry has at most one take profit. Since §10a it can have more than one
stop: a stop that was rejected, withdrawn unsent or partly filled is followed by another for
the quantity no working stop covers, its id derived from the entry and the number of stops
before it. Like every order, they are not
recorded while the kill switch is engaged. `protect` refuses then, and works once the
switch is released. The kill switch's `leave_open` policy leaves working protection in
place.

**One cancels the other.** The take profit names its stop (`one_cancels_other`), and is
sent only once the stop is open at the venue. If the stop is gone or has traded, the take
profit is withdrawn unsent. The paper venue matches the pair together, bar by bar:
- the first leg to fill, even in part, cancels the other;
- on a bar that reaches both levels, the stop wins. This is the pessimistic reading, since
  a bar does not say which came first;
- the venue refuses a take profit unless its stop is open, untouched, and for the same
  instrument and quantity.

**Never selling twice.** A trigger on every new sell (migration 0025) enforces, whoever
writes the row:
- working sells still offered, plus the new one, may not exceed the bought fills less the
  sold fills in that instrument;
- a take profit may only sit beside its entry's untouched working stop, for the same
  quantity.

So an exit (`close_long`) cannot be recorded while protection works. The executor cancels
the take profit, then the stop, and records whatever they filled. It fails closed
(`NotExecutableError`) if either cannot be confirmed cancelled. The exit then sells the
smaller of the approved quantity and what is still held, since a stop may have sold part
of the position.

**Not yet handled.** A position's `max_holding_bars` and its spec's `exit_when` rule are
exits a strategy decides, through a `close_long` intent. They are not venue orders, so
nothing here places them.

**Superseded in part by §10a.** Protection is now measured against the confirmed position,
not placed once per entry. A stop the venue rejects, or one a halt withdrew between
recording and sending, is followed by a new stop for what it no longer covers. A partly
filled entry is protected for what has filled.

## 10. Alerts (slice D1)

Alerts are durable records first (A12, D11). Migration 0026 adds an `alerts` table, and
`app/risk/alerts.py` raises, lists and acknowledges them.

- **Raised by a system service only.** The trigger refuses any other principal, and so does
  the code. The reconciler (D2) is the first caller.
- **Each kind has one severity, and whether it halts is part of the kind.** A check
  constraint holds the mapping, so no caller can raise an order mismatch that lets trading
  go on.

  | Kind | Severity | Halts |
  |---|---|---|
  | `order_mismatch` | critical | yes |
  | `unknown_venue_order` | critical | yes |
  | `holdings_mismatch` | critical | yes |
  | `reconciliation_failed` | critical | yes |
  | `unprotected_position` | warning | no |

  ADR 0011 §5 adds two warnings raised by the strategy monitor, neither halting:
  `strategy_held` and `monitoring_unconfigured`.
  ADR 0011 §5a adds `stale_valuation` (critical, halting). §10a adds `protection_failed`
  (critical, halting) and `stop_gapped` (warning). §13 adds `pass_stuck` (critical, not
  halting).

- **Halting.** `ensure_trading_allowed`, the gate the executor runs, reads every open
  halting alert beside the kill switch. While one is open, no new exposure is recorded or
  sent. If the gate cannot read either, it halts. Open positions and their working
  protective orders are left alone, as with the kill switch. When the only open halting
  alerts are `stale_valuation` or `protection_failed`, deterministic protective actions
  still go through (§10a).
- **One open alert per problem.** Each alert carries a `dedupe_key`, unique among open
  alerts. Raising the same problem again counts another occurrence and moves
  `last_seen_at` forward. It never moves it back, and it writes no new audit event.
- **Owner acknowledgement.** The API asks for the owner's password and a fresh TOTP code,
  as releasing the kill switch does, and a note is required. An acknowledgement is final:
  the trigger refuses any later change to that alert, and any delete or truncate of the
  table. Acknowledging records that the owner has looked. It does not clear the problem:
  if the next pass still finds it, a new alert is raised and trading stops again.
- **Audit.** `alerts.raised` (once per alert) and `alerts.acknowledged`.
- **API.**
  - `GET /risk/alerts` returns whether trading is halted, the open count, and the newest
    alerts first.
  - `POST /risk/alerts/{id}/acknowledge` takes `{note, password, totp_code}`.

  Both are owner only.

Telegram delivery (D3) sends what this table holds. A lost notification never loses an
alert.

## 10a. Protective actions during a stale-price halt

The owner decided that a stale-price halt (`stale_valuation`, ADR 0011 §5a) must not stop
the platform protecting a position it already holds, and that this must not become a way
round the risk engine. This section records what the execution layer had to change to
allow that, the policy, and how each failure is handled. Live trading stays disabled
(`LIVE_TRADING_SUPPORTED = False`); everything here runs on the paper venue only.

### Architecture check

Before the change, four things in the execution layer stood in the way. Each is now
changed or kept on purpose:

1. **One gate for everything.** `ensure_trading_allowed` was all or nothing. The executor
   called it before recording an entry, an exit or protection, and before every send. So
   any halting alert, `stale_valuation` included, also stopped stops. Unchanged callers
   still get the old behaviour (the default action is `entry`). The executor now passes an
   *action class* that it derives from the stored order itself (purpose and side), never
   from a caller's argument, a model's output or an intent's claim:
   - `entry`: a buy, and a take profit;
   - `protect`: a stop sell;
   - `reduce`: an exit (`close_long`) sell.
2. **Protection was placed once per entry.** A stop withdrawn by a halt between recording
   and sending, or rejected by the venue, was never placed again. The position stayed
   unprotected, with only a warning. Protection is now measured against the confirmed
   position: what is held and not already offered for sale gets a stop.
3. **Exits cancel protection first.** On spot, a working stop reserves the asset it would
   sell. The trigger of migration 0025 counts it against holdings, and so does an
   exchange's balance lock. So the normal exit path cancels the take profit and the stop,
   then sells. During a halt the exit path never cancels a working stop (below).
4. **No stop-move operation exists.** On spot, a second full-size stop beside a working
   one would offer more than is held, and both the trigger and the exchange refuse it. So
   "place the new stop, confirm it, then cancel the old one" is not possible for overlapping
   quantities. Replacement here means covering what the old stop no longer covers: one that
   was rejected, cancelled, expired, withdrawn unsent, or partly filled. The protection path
   never cancels a working stop at all. That is stricter than "only after the replacement is
   confirmed", and it needs no new stop price: every stop takes the price of the approved
   instruction (below).

Kept unchanged, on purpose:
- The risk gateway still refuses an account valued at stale marks (`stale_account`, ADR
  0009 §6), for exits too. So while prices are stale no *new* exit can be approved. Only an
  exit approved before the prices went stale, and not yet expired, can run during the halt.
  The stop is the position's protection during a stale-price halt. Letting the gateway
  approve exits on a stale account would weaken ADR 0009's fail-closed rule, and that is
  the owner's decision, not this change's.
- The kill switch, and every other halting alert, still stops protective actions too. They
  mean the platform's own state or the operator's instruction is in doubt, and placing a
  stop then could duplicate one or contradict the operator.

### The policy

`trading_gate` reads the kill switch and every open halting alert. `ensure_trading_allowed(
engine, action)` lets an action through like this:

| Halt in force | `entry` | `protect` (stop) | `reduce` (exit) |
|---|---|---|---|
| none | yes | yes | yes |
| only `stale_valuation` and/or `protection_failed` alerts | **no** | yes | yes, as limited below |
| kill switch engaged, any other halting alert, or state unreadable | no | no | no |

`protection_failed` (new, critical, halting) is in the exempt set, so that a failed stop on
one instrument does not stop the platform protecting another. While it is open no new
exposure can be taken.

**Blocked during the halt:**
- every entry, and anything that adds exposure (a buy is always `entry`);
- take profits. A take profit not yet sent is withdrawn, as before. The position keeps its
  stop;
- an exit whose intent records a model's contribution (`ai_contribution`). It is refused at
  recording and withdrawn at sending. The v1 decision engine never sets that field;
- anything not made by the executor. There is no API that places an order, and nothing a
  model writes reaches the action class.

**Permitted during the halt, and only these:**
- **A protective stop for a confirmed position**, including the confirmed part of a
  partly filled entry (`Executor.protect`).
- **A replacement**, in the sense of point 4: a stop for what is held and not covered by a
  working order.
- **A controlled exit** (`Executor.execute` of an approved `close_long`), which:
  - sells at most what is held and *not* already offered by a working order. It never
    cancels the stop: if the stop covers the position, the exit waits and is retried until
    its approval expires;
  - needs the venue's holdings to agree with ours before anything is recorded;
  - is audited with `under_halt: true`.

### Protective stop requirements

| Requirement | How it is met |
|---|---|
| Stop price from the approved instruction | The position's stop (§8): the approved intent's `stop_distance_pct` below the confirmed average fill, rounded down to the tick. No market price is read, stale or fresh. |
| Never exceed the confirmed quantity | Quantity = fills bought less sold, less every working sell's remaining quantity. The account must agree with the fills, or nothing is placed. The trigger of migration 0025 refuses any excess whoever writes the row. |
| No duplicate stops | Before recording, every open sell order at the venue for the instrument must be one we recorded and still treat as working, and the venue's offered quantity and holdings must equal ours. Recording runs under the trigger's advisory lock and recomputes coverage inside it. The client order id is derived from the entry and how many stops it already has, so two workers derive the same id and only one row is written. Our own orders still in flight (`pending_submit`, `unknown`) count as offered, so a pass never places a second stop beside one whose send has not been answered; they are left out of the comparison with the venue, which may not show them yet. |
| Exchange acknowledgement verified | A stop counts as placed only when the venue answers the send with an open order **and** a separate lookup returns it open: `execution.protection_confirmed`. |
| Every action audited | `execution.protection_recorded` (with `reason` `initial` or `replacement` and `stop_price_source`), `execution.protection_confirmed`, `execution.protection_failed`, and `execution.order_recorded` (`under_halt`) for exits. |
| Immediate critical alert on failure | A refusal, a rejection, an unknown outcome, or a lookup that does not show the stop open raises `protection_failed` (critical, halting) in the same pass. |
| Never cancel a working stop before its replacement is active | The protection path never cancels. During a halt the exit path never cancels either. |
| Idempotent | Asking again recomputes coverage. A covered position gets nothing. An order recorded but unsent is sent, never recorded twice. |

### Emergency handling

The platform never reports a position as protected unless the venue's last answer shows
working stops covering all of it (`GET /execution/protection`):
- `protected`: working, venue-acknowledged stops cover the full confirmed quantity;
- `pending`: a covering stop is recorded or sent but not yet acknowledged;
- `unprotected`: some confirmed quantity has no stop;
- `unverified`: an open `protection_failed` alert for the instrument, or any open alert
  that means our records may be wrong (order or holdings mismatch, unknown venue order,
  failed reconciliation).

| Case | What the platform does |
|---|---|
| **A position has no protective stop** | The cycle's protection step places one for the uncovered quantity on its next pass, during a stale-price halt too. If it cannot, `protection_failed`. The reconciler's `unprotected_position` warning stays as an independent detector. |
| **The exchange is disconnected** | A venue read that fails before recording places nothing and raises `protection_failed`; the status is `unverified`. A send whose outcome is unknown is never repeated blindly: the order is `unknown` until a lookup answers (§4), and `protection_failed` is raised. |
| **The exchange rejects the stop** | The order ends `rejected`, `protection_failed` is raised, and the status stays `unprotected`. No automatic retry while that alert is open: a rejection repeated every minute would only flood the venue. The owner's acknowledgement is the authorisation to try again; the next pass then places a new stop. |
| **Whether a stop is active cannot be reconciled** | If the venue's open orders or holdings disagree with ours, nothing is placed, `protection_failed` is raised, and the status is `unverified`. A reconciliation alert (mismatch, unknown order) halts protective actions as well: a stop placed on state we cannot trust could be a duplicate. The owner decides ([reconciliation runbook](../runbooks/reconciliation.md)). |
| **A partial fill occurs** | Only confirmed quantity is protected: fills recorded from the venue and applied to the account. A partly filled entry gets a stop for what has filled; later fills get another stop for the rest. An earlier stop keeps its price and is never moved. A stop that partly fills leaves the rest working; the take profit is cancelled by the venue. An exit sells at most what is not offered. |
| **The market gaps through the stop** | The stop is a stop-market sell. It fills at the next price available: the paper venue fills it at the bar's open when the bar opens below the stop. The recorded fill is the venue's price, never the stop price. A stop fill below its stop price raises `stop_gapped` (warning), once per order. Realised PnL shows the loss beyond the planned risk. The platform does not re-enter or "repair" the loss. |

### Consequences and limits

- A stale-price halt no longer leaves new or partly protected positions without stops.
  Every other halt behaves as before.
- During the halt a position's exit can only sell what its stop does not cover. Usually
  that is nothing, so the stop is the exit. This is deliberate: cancelling the stop to sell
  at a price nobody can currently see would leave the position unprotected if the sell
  failed.
- Take profits are not placed during a halt. A position protected during one has no take
  profit until a later entry: the platform does not add one afterwards.
- A stop for a partial fill and a later top-up can carry different prices. Each is the
  approved distance from the confirmed average at the time it was placed.
- The paper venue matches stops against closed bars. With a stalled feed nothing fills,
  stops included. On a live venue a stop would trigger on the exchange's own prices, which
  is the point of placing it.
- Migration 0037 adds `protection_failed` (critical, halting) and `stop_gapped` (warning),
  and replaces 0025's unique key on (`parent_order_id`, `purpose`) with one take profit per
  entry, so replacement stops can be recorded. What bounds stops is unchanged: 0025's sell
  guard. The downgrade restores the old key when no entry has more than one stop; otherwise
  it deletes nothing, restores the take-profit rule under the old name, and logs a warning.

## 11. Reconciliation (slice D2)

The venue is authoritative (CLAUDE.md §8). `Reconciler.run()` in `app/execution/reconcile.py`
compares local state with the venue's in one pass and raises each finding as an alert.

The adapter protocol gains two reads, which the paper venue implements from its own book:
- `open_orders()`: every order the venue is still working, ours or not;
- `holdings()`: the base quantity its fills hold per instrument.

A pass runs these steps:

1. **Sync every working order** by its client order id through `Executor.sync`, which looks
   the order up before sending anything again. Of the orders recorded but never sent, only
   those that may no longer go out are settled here, by withdrawing them (§7); the rest are
   left to later steps of the cycle (§13). A report that does not add up (`ReconciliationMismatchError`) is adopted
   nowhere and becomes an `order_mismatch`. A concurrent update is skipped until the next
   pass. A re-send that the trading gate stops waits for trading to resume.
2. **Unknown venue orders.** An order the venue works that we never recorded is an
   `unknown_venue_order`. The executor records every order before sending it, so this
   cannot be a race. Finished venue orders are not listed: if one traded, step 3 finds it.
3. **Holdings.** For each instrument, our fills (bought less sold) are compared with the
   venue's holdings, across the union of both sides' instruments. A difference is re-synced
   once and compared again, because the venue may have filled something between the two
   reads. Only a difference that remains becomes a `holdings_mismatch`.
4. **Unprotected positions.** An instrument held for longer than a 10-minute grace after
   its last buy fill, with no working stop, is an `unprotected_position` (a warning).
5. **A pass that cannot finish** raises `reconciliation_failed`, and the error still
   propagates. The alert records only the exception's type, because an exchange's message
   may carry account details.

Repeated findings count occurrences on the open alert. Reconciliation never cancels,
sends or sells anything for a finding: it reports, and the owner decides (CLAUDE.md §9).
The execution worker (§13) runs it once a minute. What to do about each finding is in [the reconciliation runbook](../runbooks/reconciliation.md).

## 12. Telegram delivery (slice D3)

Notifications come second (D11): `app/execution/notify.py` tells the owner that an alert
exists, and the alert row stays the record.

- **Off unless configured.** It needs both `TELEGRAM_BOT_TOKEN` (a `SecretStr`) and
  `TELEGRAM_CHAT_ID` from the environment. Settings refuse one without the other. No token
  is in the code or the repository. The owner creates the bot and provides it.
- **`deliver_pending`** sends each open alert once, oldest first, and records it in
  `alert_deliveries` (migration 0027) only after Telegram confirms it (HTTP 200 and
  `ok: true`). That table is append-only and holds one row per alert and channel.
  - A failure stops the run, and the rest wait for the next run, so delivery is at least
    once.
  - An alert seen again is not re-sent.
  - An alert the owner already acknowledged is not sent.
- **What is sent:** the severity, the subject, the alert id and kind, "paper trading", and
  whether new orders are stopped. The detail stays in the app, behind login.
- **The token never leaks.** It is part of the Bot API URL, so errors carry only an HTTP
  status or an exception type, and are raised `from None` so no chained exception repeats
  the URL.
- The execution worker (§13) calls it at the end of each cycle.

## 13. The execution worker (slice E)

**Its own process (A3).** `python -m app.execution.worker` is the only process that places
orders, and the compose service `execution` runs it. Its environment is its own: the
database, the trading mode, logging and the optional Telegram settings. It has no model
keys, and any future exchange keys go here, never to the API or the general worker.
- `run` enqueues one `execution.cycle` job a minute, keyed by the minute and never
  retried, since the next cycle redoes it. It runs only that job kind; the general worker
  has no handler for it.
- `once` runs one cycle now; `pnl` prints the attribution report (below).
- It refuses to start in any mode but `paper`, before it opens a connection.
- Nothing that calls a model is in its import closure. `tests/execution/test_worker.py`
  imports the worker in a fresh interpreter and finds no model client, no knowledge,
  research, decision or explanation module, and no other entry point. An import-linter
  contract forbids `app.cli` from importing `app.execution`.

**One cycle** (`app/execution/cycle.py`), in order:
1. the paper venue matches open orders against closed bars;
2. reconciliation (§11);
3. recorded fills are applied to the account, in batches until none are left;
4. exits recorded by an earlier pass and never sent are sent (§7), then protection (§9) for the newest filled entry in each instrument, while it has none or has
   some still unsent. Only the newest, since an older entry's position closed before it;
5. buys recorded by an earlier pass and never sent are sent or withdrawn (§7), then every
   approved, unexpired risk check that has no order is executed (§7);
6. the account is marked (§8);
7. open alerts are delivered (§12), when Telegram is configured.

ADR 0011 §5 runs the strategy monitor between steps 4 and 5, so a version that reaches a
condition of the monitoring policy is held before its approvals are executed.

Steps 4 and 5 place orders. A halt, whether the kill switch or an alert awaiting the owner,
skips both for that cycle and is not an error. A protection or approval that is not
executable is skipped and logged, and the rest go on. Any other failure stops the cycle
where it is, so nothing is executed after a failed reconciliation. Alerts are still
delivered, and the error goes to the job record. Every step is idempotent, so the next
cycle continues from where this one stopped.

Who approves: risk checks are created only by the owner (`POST /risk/checks`), and the risk
gateway sizes and approves them (ADR 0009). The worker executes what is approved, on paper,
until it expires.

**PnL attribution reports.** `python -m app.execution.worker pnl` prints `pnl_by_version`
(§8) per strategy version and instrument: open quantity, fees, realised, unrealised and
net. The report is headed "Basis: simulated (paper). Not live results." An open lot without
a mark shows `n/a`, not a guessed figure. `--json` gives one object per row, each with its
`basis`. The web views are §14.

**One pass at a time per account** (plan revision 1.46, `app/execution/pass_lock.py`). A pass
holds a PostgreSQL session lock per account, `execution_cycle:{account}`, from its first step
for that account to its last. A pass that finds the lock taken skips that account, logs
`account_pass_overlapped` and is not an error. Without it, a second process could close an
order as `not_placed` while the first was placing it: the venue then worked an order our
records said was over. The database frees the lock when the process dies, and within about a minute and
a half when its host vanishes (server keepalives). The pass checks that it still has the lock
before each placing step, before each send and before it gives an order up, and stops with
`PassLockLostError` if not.

**Limits.**
- One execution worker is expected. A second one is safe, and adds nothing.
- Losing the lock's connection is noticed at the next check, not during a request already on
  its way. In that window another pass could still overlap.
- A pass that hangs keeps its lock, so no other pass runs for that account until someone
  ends it ([runbook](../runbooks/reconciliation.md#passes-that-overlap)). The watchdog below
  only reports it.

**The watchdog for a pass that hangs** (plan revision 1.47, `app/execution/watchdog.py`). The
worker runs one pass at a time, so a pass that hangs can neither report itself nor be found by
the next one. A task beside the worker's loop therefore checks once a minute. Each pass writes
its start time, by the database's clock, in the name of the session that holds its locks. A
pass that has held an account's lock for 5 minutes or more, in any process, raises
`pass_stuck` (critical, **not** halting; migration 0044), one alert per account held, and the
watchdog delivers it itself. It places nothing, ends no pass and takes no account's lock.
It cannot see a worker that has stopped, one whose event loop is blocked, or a pass that hangs
without holding an account's lock, and it cannot record an alert while the database is away.

## 14. Paper reports and the web views (slice F)

**The API** (`app/api/execution.py`). It is read only and owner only, so agents get 403.
- `GET /execution/orders` and `GET /execution/fills`: the newest first, `limit` 1 to 500,
  default 100. Each fill carries its order's purpose, side, instrument and version.
- `GET /execution/pnl`: the attribution of §8 and §13.
- Every response carries `basis: "simulated (paper)"`. Nothing here places, changes or
  cancels an order.

**The page** (`/paper`, `apps/web/app/paper/page.tsx`).
- It shows the alerts, the positions (from `/risk/account`), PnL per strategy version, the
  orders and the fills.
- The title and every section carry the label "Simulated (paper)". The page says that
  nothing on it is a real order or a live result.
- A report whose `basis` is anything but `simulated (paper)` is refused, and none of its
  figures are shown (`requirePaper`).
- A missing figure, such as an unmarked lot, shows as n/a, never as zero.
- The only thing it can send is an alert acknowledgement. That needs a note, the owner's
  password and a fresh code, as in §10.
- The proxy allows `/execution` as a new API root.

## Consequences

- One decision can only ever be one order, so idempotency starts from the decision log.
- Paper fills are deliberately pessimistic. A strategy that only works at the touch, or
  with zero costs, will look worse in paper than in research, which is the point.
- The fee floor will be wrong for whichever venue the owner chooses, and is revisited then.
