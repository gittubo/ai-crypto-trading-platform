# Protective-halt design review, revision 3.4

**Status: approved by the owner on 2026-12-23 as the design basis. Nothing in it is implemented.** Each milestone in `PROTECTIVE_HALT_IMPLEMENTATION_MILESTONE_PLAN.md` needs its own authorisation; PH-1 is not authorised by this approval.

In preparing this revision (PH-0):
- no application code, migration or repository test was changed;
- the baseline gates were run at `9bcdbe4`, all green, and N1–N8 were reproduced with uncommitted scratch tests (U12);
- ADR 0012 was drafted, status Proposed;
- M9 and Option B were not touched;
- `LIVE_TRADING_SUPPORTED = False` stays.

The baseline reviewed is commit `9bcdbe4` on `claude/pensive-gates-py4ivf`. Statements about existing behaviour come from reading that code (file references are given). Findings N1–N8 were also run in PH-0 (U12); other statements were not confirmed by running anything.

## Revision log

| Rev | Change |
|---|---|
| 3.4 | **PH-0; drafted 2026-12-21, approved by the owner 2026-12-23.** This pass applied the corrections K1–K14 (plan revisions 1.28–1.29) and the ledger renaming (plan revision 1.33): the ledger layers are now the "asset ledger", "instrument attribution" and "strategy lots"; the lock codes L0–L5 and L1k are unchanged. Sections affected: §0, §2.4, §3, §5, §6, §7.4, §9.5, §11, §13 (T1, T3a, T3b, T5–T8, T10, T46, T62, T75, T79) and §14. pass B: A17 section (A17.1–A17.7, D-A1–D-A14), A17-a to A17-g decided (plan rev 1.1–1.6, 1.29, 1.31); sections affected: §0, §2A (new), §2.3, §3.4, §3.5. pass C1: A1–A8 and pass freshness recorded (plan rev 1.8–1.11, 1.14, 1.16–1.20); §2.3 Freeze Execution engagement per rev 1.29; Halt Trading engagement without re-authentication (plan rev 1.37); sections affected: §0, §2.3, §2.4, §3.6, §4.1–§4.3, §4.5, §5, §7.1, §7.4, §8.4, §13 (T29, T30, T35, T46, T51, T53, T76; new §13.14) and §15. pass C2: A9–A16, A18–A20 recorded (plan rev 1.7, 1.12, 1.13, 1.15, 1.21–1.27); participation cap, watchdog, restore gaps and PH-7 limits (rev 1.32, 1.34–1.36); sections affected: §0, §2A.6, §3.2, §3.6, §4.6 (new), §5, §6, §7.2, §7.4, §8.4, §8.5, §9.2, §9.5, §11, §13 (T26, T27, T28, T33, T48, T60, T78; §13.14), §14 and §15. |
| 1 | The findings F1.1–F3.5, scenarios S1–S14, and recommendations D1–D12. |
| 2 | Applied D1–D12. Added the exchange-truth layer, the three quantities, the halt/freeze matrix, the protection state machine, escalation, the emergency policy and the paper profiles. Listed R1–R12. |
| 3.3 | The owner confirmed interpretations I1–I3 (§15.2) on 2026-12-18. No other change. |
| 3.2 | **The owner's decisions on R1a–R19** replace Claude's 3.1 decisions where they differ. Changed: R1a and R11 (migration frozen until an approved transition plan), R3 (acknowledgement after every restored episode), R4 (hourly after acknowledgement), R8 (no delivery-failure halt adopted), R9 (emergency policy disabled), R12 (legacy alert kept without trading authority), R13 (forbidden initially), R16 (third-asset fee freezes the affected scope) and R18 (capped exemption withdrawn, replaced by explicit owner-controlled dust resolution, §7.4). Three interpretations are flagged in §15.2. Sections affected: §0, §3.6, §5, §7.4, §9.2, §10, §13 (T10, T45, T75–T81), §15 and §16. |
| 3.1 | Open decisions settled (§15). The owner decided R5 (end-of-pass alert for new fills), R9 (email as the second channel), R15 (dedicated account) and R18 (capped dust exemption). Claude decided the technical items R1a, R2, R3, R4, R6, R8, R11, R12, R13, R14, R16 and R19, under the owner's standing preference, with reasons in §15; the owner may override any of them. R7a and R17 are deferred to venue onboarding. One item stays open: R18a, the dust cap value. Sections affected: §3.5, §3.6, §5 row 4, §7.2, §7.4, §13 (T10, T43, T45, T75–T79) and §16 (U4). |
| 3 | The owner's corrections 1–11. Added an account/instrument/strategy accounting model and exact asset accounting. **Removed action F** (pre-approved exits), and added the future requirement FX-1. Added transactional and locking boundaries for the entry gate. Applied R1 (a conservative default paper profile) and R7 (an adapter-validated clock-skew threshold). Defined protective stop rounding (rev 2 contained an error here). Specified unprotectable positions, and persistence and recovery of unknown outcomes across restarts and database restores. Updated the matrix and tests. Added a rule register (existing / proposed / DB invariant / test). Updated the decisions and listed residual risks. |

## Summary of changes in revision 3

1. **Accounting model (§3).** There are now three layers: the account asset ledger, instrument attribution, and strategy attribution.
   - Exchange balances are compared **only per asset at the account level**, through an exact identity. They are never compared per instrument.
   - Deposits, withdrawals, fees (base, quote or third asset), manual exchange activity, shared assets and multiple strategies on one asset each have explicit handling.
   - An asset whose ownership cannot be attributed freezes every instrument that uses it. If it is a quote asset, the whole account freezes.
2. **Action F removed** from the matrix and the state machine. A fully protected position has `free = 0`. Safe exits are deferred to a separate requirement, FX-1 (§12).
3. **Concurrency (§4).** The entry gate is evaluated inside the transaction that writes the entry, and again inside the write-ahead transaction before sending. It reads one row, `protection_state`, which every coverage-changing transaction updates under one global lock order. A database trigger enforces the gate. A per-account cycle lock serialises workers.
4. **R1 applied.** `conservative` is the default for new paper trading. `legacy_paper` is for replay only. `atomic_oco` can be selected explicitly as a research profile, with separately identified evidence. Evidence from different profiles is never pooled automatically.
5. **R7 applied.** Three clean passes spanning at least 2 minutes. The clock-skew threshold is an adapter-validated, owner-approved parameter, with no universal default.
6. **Exact asset accounting (§3.5–3.8).** No tolerances. Every difference is either explained by a recorded movement or freezes. Dust is reported, never discarded.
7. **Stop rounding (§6).** Sell stops round **up** to the tick (towards the entry), which is never less protective. The existing code rounds **down**, and revision 2 also said "down" in §5.2; both are corrected here. Examples and property tests are included.
8. **Unprotectable positions (§7.4).** They block entries globally, stay visibly unprotected, raise critical notifications, and never trigger liquidation or a stop change.
9. **Unknown outcomes (§8).** A write-ahead state survives process, worker and database restarts. An automatic re-send happens only when the venue guarantees permanent client-order-id deduplication. A database restore bumps a client-order-id epoch and freezes the account until reconciliation.
10. **Matrix and tests** were updated. There are new concurrency, accounting, rounding, restart and restore tests.
11. **Decisions.** R1, R7 and R10 are resolved by the owner. The others are updated. New unresolved decisions R13–R19 cover multiple strategies on one instrument, the normal exit window, external balances, third-asset fees, dust, lookup settle windows and restore procedure.

---

## 0. Owner decisions in force

| # | Decision | Where |
|---|---|---|
| D1 | Adapter capabilities, plus actual free/locked balances and venue order state; reconcile against exchange truth | §2.1 |
| D2 (mod.) | Instrument freeze only when other instruments verify independently; account-level causes freeze the account | §5, §2.3 |
| D3 | Halt Trading versus Freeze Execution. *Revision 3:* with F removed, neither runs exits through the protective path | §5 |
| D4 | Automatic recovery after 3 clean passes; the alert stays visible | §2.4 |
| D5 | Take profits deferred: stop only, except the explicitly selected `atomic_oco` research profile | §11 |
| D6 (mod.) | No grace period. Partial or total loss of protection blocks entries globally at once, protective actions continue, and a critical alert is raised at once (new fills: R5; effective uncovered: A2, owner decision 2026-12-20) | §7 |
| D7 | Our own take profit may be cancelled (confirmed) to make room for a stop | §2.2 rule 6 |
| D8 | Status reflects venue truth; recovered protection is not left `unverified` | §9.4 |
| D9 (mod.) | Reminders at once, +5, +15 and +60 minutes, then hourly. Retries at 1, 2, 5, 10 and 30 minutes, then every 30 minutes, with a strict limit and a fresh venue check. Reminders and retries are independent | §8.3, §9 |
| D10 | Live execution needs a verified notification channel | §9.5 |
| D11 (mod.) | A versioned emergency policy, notification only. No liquidation. No AI | §10 |
| D12 | No automated order writes during a genuine freeze: no venue call and no new order; unsent stops are left as recorded, unsent entries are withdrawn locally (A14, owner decision 2026-12-20) | §5 |
| Rev 3 R1 | `conservative` by default; `legacy_paper` for replay only; `atomic_oco` an explicit research profile; no automatic pooling of evidence | §11 |
| Rev 3 R7 | 3 passes over at least 2 minutes; skew threshold validated per adapter | §2.4 |
| Rev 3 R10 | Exact asset accounting; no tolerance may conceal a difference | §3 |
| Rev 3.1 R5 | New fill: entries blocked at once; critical alert only if its stop is not confirmed by the end of the pass that adopted it. Loss of existing coverage still alerts at once. | §7.2 |
| Rev 3.2 R9 | Emergency policy stays disabled until separately configured and approved; email is recorded as the intended second channel | §10 |
| Rev 3.1 R15 | Dedicated trading account or sub-account; any non-platform balance freezes until classified | §3.5 |
| Rev 3.2 R18 | Exact accounting; dust blocks until an explicit owner resolution (no cap, no automatic exemption) | §7.4 |
| Rev 3.2 others | R1a–R17 and R19 as listed in §15.1 | §15 |
| A17 (2026-12-19) | A separate new-model (`protective_halt`) paper account; the legacy account's new entries paused; legacy positions not certified; A17-a to A17-g decided 2026-12-20 | §2A |
| A1–A8, A3-PF (2026-12-20) | A1 one audited exit unit and its acknowledgement waiver; A2 effective uncovered; A3 one database gate function `entry_gate`; A3-PF pass identity, liveness and a 60-second `max_clean_read_age`; A4 take L2 first (`ph_lock_l2`, slot L1k); A5 no buy after a gate-input change in the same transaction; A6 keep the freeze (relaxation deferred to VO-1); A7 staged recovery for row 18; A8 confirmation of restoration | §4, §5, §7, §8.4, §15 |
| A9–A16, A18–A20 (2026-12-20) | A9 one reminder rule for every alert; A10 a fresh catch-up after notifier downtime; A11 exact-quantity acceptance of non-dust unprotectable holdings (`accepted_unprotectable`); A12 a random `cid_epoch` generated by the database, mixed into the id hash; A13 a 5-minute paper confirmation window; A14 unsent stops left untouched during a freeze; A15 an exact snapshot for paper (VO-4 for real venues); A16 dust provenance from the episode's recorded causes; A18 the legacy account excluded from N4 and N6; A19 fail closed on a fee that is not final (VO-3 deferred); A20 honest coverage reporting for unfillable triggered stops (VO-2 deferred) | §2A.6, §3.2, §3.6, §5, §6, §7.2, §7.4, §8.4, §8.5, §9 |
| Plan rev 1.32, 1.34–1.36 (2026-12-20) | Participation cap per venue account; external watchdog, required for new-account enablement; paper evidence after a database restore; PH-7 performance limits (technical acceptance) | §4.6, §8.5, §9.5, §11 |

---

## 1. Findings (existing behaviour at `9bcdbe4`)

These were carried forward from revisions 1 and 2:
- **F1.1–F1.7.** Take profits count as protection. A stop and take-profit pair is double counted. An orphaned take profit blocks any new stop. The paper venue lets two sells reserve the same asset. Adapters declare no semantics. Partial coverage goes unflagged. An unsent take profit after an unknown stop delays the replacement by a pass.
- **F2.1–F2.3.** One switch means freeze everything. Non-exempt alerts freeze globally. `reconciliation_failed` never recovers by itself.
- **F3.1–F3.5.** Rejections are unclassified. The owner is notified once, by Telegram only. Recovered protection stays `unverified`. A breached stop cannot be detected.

**New in revision 3** (code reading):

| # | Finding | Evidence |
|---|---|---|
| N1 | Holdings are compared **per instrument symbol, not per asset.** `ExecutionAdapter.holdings()` returns `dict[instrument, quantity]`. The paper venue builds it from its own fills, grouped by instrument. The reconciler compares that with local net fills per instrument. A real venue reports balances per **asset**, so two instruments sharing an asset, or non-platform holdings, cannot be represented. | `app/execution/adapter.py:55`, `paper.py:257`, `reconcile.py:180` |
| N2 | **Fees are always taken from quote cash** (`cash = prev.cash − notional − fee`), whatever `fills.fee_currency` says. Held quantity is the **gross** fill quantity. A base-asset fee would make `held` exceed the venue's real balance, so a stop sized from `held` could exceed it too. Per-version allocation accounting does fail closed on non-quote fees. | `accounting.py:101,120`, `executor.py:299 (_HELD)`, `risk/allocations.py:124–137` |
| N3 | **Positions are account-level, one per instrument.** Fills from different strategy versions on the same instrument merge into one position. Its average is recomputed, and its stop price is **re-measured with the latest buy's** `stop_distance_pct`. Earlier stops keep their prices. So with two versions on one instrument, "the approved instruction's stop" is ambiguous. | `accounting.py:94–114, 310` |
| N4 | **Sell stops are rounded down** (`floor_to(entry × (1 − d), tick)`). That is the *less* protective side, by less than one tick. Revision 2 §5.2 repeated "round down". | `accounting.py:107` |
| N5 | **The entry gate is not atomic with the writes it protects.** `ensure_trading_allowed` runs in its own transaction before recording (`executor.py:379`) and again before sending (`_send`). The record and the `begin_submit` write-ahead happen in later transactions. No coverage condition is part of the gate. The risk gateway checks the kill switch but not halting alerts. | `executor.py:379, 442, 999–1015`, `risk/checks.py:419` |
| N6 | **Unknown outcomes and "not found".** The send is write-ahead (`begin_submit` is committed before `adapter.place`), which is good. But after a timeout or restart, a lookup that returns "not found" moves the order back to `pending_submit` and **re-sends at once with the same client order id** (`not_at_venue`). That is safe only if the venue's lookup is immediately consistent and the client order id is deduplicated permanently. Neither is declared or checked. | `executor.py:906–925, 1013–1027` |
| N7 | **Concurrent cycles are possible.** Cycles are queued jobs keyed by minute (`minute_key`), claimed with `SKIP LOCKED`. A cycle that runs longer than a minute can overlap the next. The existing per-transaction advisory locks (`risk_checks`, `paper_account`, `orders_sell`) protect individual writes, not a whole pass. | `cycle.py`, `jobs/queue.py:112` |
| N8 | **Revision 2's action F was unsound.** With a stop covering the position, `free = 0`, so a "pre-approved exit for `min(held − stop_covered, free)`" could never sell anything without touching the stop's reservation. | rev 2 §3 |

---

## 2. Revised architecture

### 2.1 Exchange-truth layer (D1)

**Adapter reads.** Each is timestamped with venue time and receipt time, stored separately:
- `balances()`: per **asset**, `free` and `locked`;
- `open_orders()`: client id, venue id, symbol, side, type, quantity, filled, remaining, state, prices, order-list membership, and reserved amount if reported;
- `lookup(cid)`: including closed orders;
- `order_history(since)`: closed orders and their fills;
- `fills(cid)`: each fill with its **fee amount and fee asset**;
- `transfers(since)`: deposits and withdrawals, where the venue exposes them;
- `server_time()`;
- `venue_status()`.

**Declared capabilities.** Versioned and recorded with every protective action:

| Capability | Values | Conservative value |
|---|---|---|
| `sell_reservation` | `independent` | `independent` |
| `native_oco` | `none` / `atomic_pair` | `none` |
| `oco_on_partial_fill` | `cancels_other` / `reduces_other` / `unknown` | `unknown` |
| `amend` | `none` / `quantity` / `price_and_quantity` | `none` |
| `breached_stop` | `reject` / `trigger_immediately` / `unknown` | `unknown` |
| `cid_dedupe` | `permanent` / `open_orders_only` / `none` / `unknown` | `unknown` |
| `lookup_settle` | duration after which "not found" is reliable, or `unknown` | `unknown` |
| `transfers_readable` | yes / no | no |
| `reject_categories` | the venue-code mapping (§8.2) | required; unmapped means `unknown` |
| `clock_skew_max` | owner-approved, adapter-validated parameter (§2.4) | none: the adapter cannot run without it |

**Principle.** Capabilities choose the *method*. Observed truth decides *whether* to write. A difference between the declared model and observed truth is never explained away. It is classified under §5 and fails closed.

### 2.2 Quantities

Per instrument *i* with base asset *b* and quote asset *q*. All quantities are exact decimals at venue precision (§3.6).

| Quantity | Definition |
|---|---|
| `attributable(i)` | The platform's net holding of *b* via *i*, from the instrument ledger (§3.3), **net of base-asset fees** |
| `reserved(i)` | The remaining quantity of every *sell* of *i* that is working, sending, outcome-unknown, or cancel-requested-unconfirmed. An atomic OCO list counts once, at the larger of its legs. |
| `stop_covered(i)` | Σ remaining of stop legs of *i* that are **confirmed working**: acknowledged, and seen open by lookup or open orders in this pass |
| `free(i)` | `attributable(i) − reserved(i)` |
| `uncovered(i)` | `attributable(i) − stop_covered(i)` |

At account level, per asset *a*:

| Quantity | Definition |
|---|---|
| `expected_locked(a)` | Σ reservation of all our non-terminal orders that lock *a* (sells lock the base; buys lock the quote as the venue computes it) |
| `observed_locked(a)` | The venue's `locked` for *a* |
| `expected_total(a)` | Defined in §3.2 |
| `observed_total(a)` | The venue's `free + locked` for *a* |

Placement needs `observed_locked(a) = expected_locked(a)` and `observed_total(a) = expected_total(a)` for both *b* and *q*. **It never compares `attributable(i)` with a venue balance** (that comparison was N1).

**Coverage rules:**
1. Anything that *might* sell counts in `reserved`. Only *confirmed* stops count in `stop_covered`. An unknown outcome therefore never allows a duplicate sell and never appears as protection.
2. A new stop's quantity is `min(uncovered, free)`, rounded **down** to the quantity step. The price is the approved stop, rounded per §6.
3. A working stop is never cancelled by the protection path.
4. Take profits exist only under the `atomic_oco` profile, as an atomic list at initial protection, for the whole quantity. Never during a halt or freeze, and never beside an existing stop.
5. When a take profit's leg partly fills: the other leg is looked up in the same pass (never inferred), and coverage is re-measured. If the stop leg is gone, the instrument is uncovered at once (§7), and the take-profit remainder is cleared per rule 6.
6. **Making room (D7):** if `uncovered > free` and the shortfall is reserved by our own take profit:
   - mark it `cancel_requested` (write-ahead), cancel it, and confirm by lookup that it is terminal;
   - adopt its fills;
   - re-measure; only then place the stop.
   - While the cancel is unconfirmed, the take profit stays in `reserved`, so no stop can be placed against it.
   - If the shortfall is reserved by anything else, the account freezes (§5 row 15).

### 2.3 Control plane

**Modes:**
- **Halt**: entries (A) are blocked; protective actions C, D and E are permitted.
- **Freeze**: no automated order writes; reads (R) continue.

The effective mode for an instrument is the strictest of: the account mode, the mode of each asset it uses, and its own mode. **Asset scope is new in revision 3**: a problem with asset *a* applies to every instrument that uses *a*.

**Manual controls (D3).** Both are owner only (an authenticated owner session or the host CLI), audited and append-only. Engaging either needs no re-authentication; releasing either needs it (owner decision 2026-12-21, plan rev 1.37; for Freeze Execution, plan revision 1.29):
- **Halt Trading**: account halt.
- **Freeze Execution**: the global kill switch (§2A.5 item 3). Engaging needs no re-authentication (API and CLI); releasing needs it. While engaged it blocks entries **and** protective actions in both paper accounts, leaving positions open. On the `protective_halt` account it is matrix row 20; on the legacy account its behaviour is unchanged. Releasing it releases only the global switch: an account-scope Halt or Freeze on the new account (PH-9 control events) stays until released separately.
- **Account-scope controls on the `protective_halt` account (PH-9 control events).** Halt Trading is the account halt (row 7). The account Freeze applies row 20's `acct freeze` to the new account alone; the global switch above applies the same row to the new account. Both account-scope controls follow the rule in the first line of this paragraph: owner only, engaged without re-authentication, released with it (owner decision 2026-12-23, plan rev 1.39). Releasing the global switch does not release the account Freeze, and releasing the account Freeze does not release the global switch.

**Independence test (D2).** An instrument-attributable problem on X freezes only X (and halts everything else, for entries) when, in the same reconciliation pass:
1. the problem is attributable to X: an order of X, or X's attribution;
2. X shares neither base nor quote asset with any other instrument that has attribution or working orders;
3. every other active instrument passes its checks: identities hold for its assets, its orders match, and none of its outcomes is unresolved;
4. no second instrument is in trouble in that pass;
5. the account identity holds for every asset.

Otherwise the account freezes. In practice, criterion 2 means instruments sharing a quote asset, for example all `*-USDT` pairs, **cannot** be frozen independently. This is the intended fail-closed consequence, and it makes the instrument-only freeze rare: see risk U7.

### 2.4 Clean pass and clock skew (D4, R7)

A pass is **clean** when it completes without error and all of the following hold:
1. For every asset the platform has touched, `observed_total(a) = expected_total(a)` (§3.2).
2. For every asset, `observed_locked(a) = expected_locked(a)`.
3. The venue's open orders equal our non-terminal sent orders, field by field.
4. No order is `sending`, `unknown`, cancel-requested-unconfirmed, or past its confirmation window. No venue fill is unadopted. No transfer is unmatched.
5. The venue status is normal.
6. Measured clock skew is ≤ `clock_skew_max`.

Automatic recovery of row 17 of §5, and the return of entries under row 18 (staged, A7, owner decision 2026-12-20), needs **3 consecutive clean passes, the first and third at least 2 minutes apart**.

**Clock skew:**
- `skew = |venue_server_time − (local_send_time + RTT/2)|`, measured once per pass.
- `clock_skew_max` is a per-adapter parameter, approved by the owner (§15 R7a).
- At adapter onboarding the value is **validated**: it must be at least the measured p99 of RTT/2 plus the venue's timestamp resolution, over a sample of at least 100 calls in the venue's test environment, and no larger than the venue's documented request-validity window. Outside those bounds, the adapter refuses to start.
- There is no universal default. A paper adapter uses the local clock (skew 0) and records that.

---

## 2A. Paper accounts (A17)

This section records the owner's A17 decision and the rules derived from it, as set out in the implementation plan, §1.4 (plan revisions 1.1–1.6, 1.29 and 1.31). The plan is authoritative; this section adds nothing to it. Milestone names (PH-1 to PH-13) and test numbers (T103 onwards) are the plan's.

### 2A.1 The decision (owner, 2026-12-19)

The owner decided A17 on 2026-12-19: a separate, new-model paper account for the protective-halt architecture, with the legacy account's new entries paused (plan revision 1.1). Decision register (authoritative):

| # | Rule |
|---|---|
| A17.1 | A separate, **independently accounted** new-model paper account is created for the protective-halt architecture. |
| A17.2 | **New entries are paused** in the existing legacy paper account. Its existing positions and working orders are preserved under **legacy management**. |
| A17.3 | Nothing migrates automatically between the two accounts: no capital, positions, orders, fills, reservations or historical evidence. |
| A17.4 | The legacy account may **not increase its exposure** while the transition remains unresolved. |
| A17.5 | The new account has its **own** opening balance, accounting ledger, allocations, reservations, order tracking, fills, reconciliation and protection state. |
| A17.6 | Existing legacy positions are **not represented as protected** by the new protective-halt system. |
| A17.7 | Any future migration of a legacy strategy version or position needs a **separately documented transition plan (TP)** and your explicit approval. |

**This decision certifies nothing about the legacy account.** Legacy positions stay under the pre-existing management, with its known defects (N1–N8 where they apply; A18 excludes the legacy account from the N4 and N6 fixes). The plan never describes them as protected, covered, reconciled or safe under the protective-halt architecture. Every report, status and alert about them carries the label **"legacy-managed: not covered by protective halt"**.

**Legacy positions are not certified** (A17.6): nothing in this document, its tests or its acceptance shows that they are safe.

### 2A.2 The two paper accounts

The account registry (D-A1) gives every paper account an immutable `accounting_model`:

| Account | `accounting_model` | May | May not |
|---|---|---|---|
| The existing paper account, backfilled as the single legacy account | `legacy` | Keep its existing positions and working orders under legacy management: sells that reduce exposure (stops, exits, take profits) and cancels keep working (D-A4). Its legacy accounting (`_HELD`, quote-cash fees), legacy executor quantities, the 0025 sell guard and the legacy reconciler stay unchanged (D-A9); its risk policy version is unchanged and evaluated on its own equity (A17-d). | Open a position or increase its exposure once the pause is in force (A17.4, D-A4, D-A5); accept new version bindings after PH-2 (A17-e); be described as protected, covered, reconciled or safe under this architecture (A17.6, D-A10); hold any new-model row (D-A9). |
| The new-model account | `protective_halt` | Everything this document specifies (§2.1–§13), with its own opening balance, asset ledger, allocations, reservations, order tracking, fills, reconciliation and protection state (A17.5) and its own risk policy version (A17-d). Quote currency USD (A17-f). | Trade before enablement: it is created inert (D-A13) and enabled only after PH-13's paper-only acceptance (A17-g); receive anything from the legacy account by transfer or migration (A17.3, D-A6). |

### 2A.3 Derived rules D-A1 to D-A14

Each rule is enforced by the milestone named (plan §1.4.2, unchanged).

| # | Derived rule | Derived from | Enforced in |
|---|---|---|---|
| D-A1 | A **paper-account registry** has one row per account: `account_id`, `accounting_model` ∈ {`legacy`, `protective_halt`} (immutable), `entries_state`, quote currency, and the venue account it maps to. The existing account is backfilled as the single `legacy` account. | A17.1, A17.5 | PH-2 |
| D-A2 | Every account-scoped row carries `account_id NOT NULL`, **immutable** (a trigger refuses UPDATE). This covers orders, order events, fills, account snapshots, allocations, reservations, and later ledger, protection-state, episode and dust rows. Cross-account references are refused by the database: a fill's account must equal its order's account, and an order's account must equal the account its strategy version is bound to. | A17.3, A17.5 | PH-2 (existing tables); PH-4 to PH-11 (each new table) |
| D-A3 | A strategy version is **bound to exactly one account**, permanently. Rebinding is refused unless an approved TP record exists; with no TP, every rebinding is refused (as T81 refuses profile switches). Legacy versions stay bound to the legacy account. **The binding is frozen by the database:** migration 0012's `strategy_versions_guard_update` trigger freezes only the columns it lists, so the binding column (and A17-e's provenance column) must be added to that list. | A17.3, A17.7 | PH-2 |
| D-A4 | The legacy account's **entry pause is enforced by the database**. A buy insert, a submit 0→1 transition of a buy, and any re-send of a buy for the legacy account are refused, whatever the application does, including the `sync` and "not found" paths. Sells that reduce exposure (stops, exits, take profits) and cancels keep working under legacy management. | A17.2, A17.4 | PH-2 |
| D-A5 | **The legacy account cannot increase its exposure once the pause is in force.** Beyond the buy refusal (D-A4): allocation increases on the legacy account are refused, and no legacy code path can open a position. The pause comes into force by **drain, then declare** (A17-a, decided): (1) *engaged*: from this instant every new legacy buy is refused (D-A4); (2) *draining*: buys the venue had already accepted finish or expire (at most about one 5-minute bar), and their fills are booked, protected as usual and labelled "pre-pause commitment"; (3) *in force*: recorded, re-authenticated and audited, only once no legacy buy remains open or of unknown outcome. **No buy is cancelled**, and no buy-cancel path is added to legacy code. | A17.4, A17-a | PH-2 |
| D-A6 | **No transfer path exists between accounts.** No API, CLI, job or database function moves cash, positions, orders, fills, reservations, allocations or evidence between accounts, and `account_id` can never be updated (D-A2). The new account's opening balance is a fresh paper enrolment, not a transfer. | A17.3, A17.5 | PH-2 (architecture test), PH-4 (enrolment) |
| D-A7 | **The paper venue keeps one venue account per platform account.** Balances, open orders, fills and order history are partitioned by venue account. `balances()`, `fills()` and `order_history()` for one account never contain the other account's activity. The pooled `holdings()` comparison stays for the legacy account only. | A17.5 | PH-1 (interface takes an account), PH-2 (partitioned book) |
| D-A8 | Locks, cycles and reconciliation are **per account**. The `paper_account` advisory lock key gains the account id; the L0 cycle lock (N7) is per account; each account runs its own reconciliation pass. The global kill switch stays global and freezes both accounts (unchanged semantics). | A17.5 | PH-2 (locks), PH-7 (L0), PH-9 (scopes) |
| D-A9 | **The new-model components exist only for `protective_halt` accounts.** Ledger, attribution, coverage, `protection_state`, episodes, dust records and matrix scopes carry a database CHECK or foreign key requiring `accounting_model = 'protective_halt'`. The legacy account keeps the legacy accounting (`_HELD`, quote-cash fees), the legacy executor quantities, the 0025 sell guard and the legacy reconciler. | A17.2, A17.6 | PH-4 to PH-11 |
| D-A10 | **The status function, API and web never report a legacy position as protected.** For legacy-account positions they return `legacy_managed` (not `covered`, `uncovered`, `protected` or `unprotectable`). No `protection_state` or episode row can reference the legacy account (D-A9). | A17.6 | PH-2 (label), PH-8 and PH-12 (status function) |
| D-A11 | **Evidence, PnL and performance are segregated by account**, as well as by profile. The evidence service refuses any query combining accounts. Every report names the account and its accounting model. | A17.3, policy v3 labelling | PH-2 |
| D-A12 | Account-level risk checks (allocation total against equity, daily loss, drawdown) are computed from **each account's own** state, under **that account's own risk policy**. No limit aggregates across paper accounts (A17-d, decided). | A17.5, A17-d | PH-2 |
| D-A13 | **The new account is created inert.** Its entries are refused by the database until a re-authenticated owner enablement record exists. Enablement happens only after PH-13's paper-only acceptance, by a separate re-authenticated owner action (**A17-g**, decided). | A17.1, plan principle 1 | PH-2 (inert state); enablement after PH-13 (A17-g) |
| D-A14 | Client order ids are **namespaced by account** (and later by `cid_epoch` per account, PH-10). The existing global uniqueness on the venue book is kept as a second layer. | A17.5 | PH-2, PH-10 |

### 2A.4 Sub-decisions A17-a to A17-g (all decided)

| # | Item | Status | Decision |
|---|---|---|---|
| A17-a | Legacy buys in flight when the pause starts | **Decided, 2026-12-20** (plan rev 1.2) | **Drain, then declare** (D-A5). New legacy buys are refused from the moment the pause is engaged. Buys already accepted finish or expire, and their fills are labelled "pre-pause commitment". The pause is recorded **in force** only once no legacy buy remains open or of unknown outcome; from then on legacy exposure cannot increase. No buy is cancelled. A17.4 runs from the in-force instant; the extra exposure is limited to quantities risk-approved before the pause. |
| A17-b | When the pause takes effect | **Decided, 2026-12-20** (plan rev 1.2) | **Interim holds, applied by the owner** through the owner API (`POST /risk/holds`) on every version in `paper_trading`, `eligible_for_review` or `approved_for_live`; no version is promoted into those states until PH-2's pause is in force; open approvals are left to expire, or one cycle is waited. This is the owner's operational action, not the plan's. Known limits: §2A.6. |
| A17-c | Legacy evidence during the pause | **Decided, 2026-12-20** (plan rev 1.3) | Paper evidence policy v3 unchanged. (a) The interim holds stay until TP; in PH-2 the database refuses to release a hold on a legacy-account version while that account's pause is engaged, draining or in force. (b) Labels: every verdict and report for a legacy version shows "entries paused (A17) since <date>"; the hold criterion names who placed the hold and why (reporting only). (c) No ageing while inert: the database refuses a transition into `paper_trading`, `eligible_for_review` or `approved_for_live` for a version bound to an inert account. (d) How paused days count after a pause ends is a required part of TP. |
| A17-d | Risk limits across two accounts | **Decided, 2026-12-20** (plan rev 1.4) | (a) One risk policy per account: `risk_policies` gains `account_id` in PH-2; the legacy account keeps today's policy version unchanged. (b) The new account gets its own policy version, approved by the owner with re-authentication, before enablement; its quote currency equals the account's and `max_position_notional` is set together with the opening balance. All its values are the owner's to set. (c) No aggregate limit across the paper accounts; the global kill switch is the single control covering both (D-A12). |
| A17-e | A new version of a legacy strategy on the new account | **Decided, 2026-12-20** (plan revs 1.5, 1.6) | Not a migration, provided it starts at DRAFT, passes the full lifecycle again and inherits no evidence, positions or allocation. PH-2 enforces two database rules: the legacy account accepts no new version bindings; a new-account version cannot reference the legacy version's allocations, positions, orders or paper evidence (T117). An unchanged specification reaches the new account only as a **new strategy record** with an immutable `derived_from_version_id` provenance link (display and audit only; no evidence, backtest, allocation or risk query follows it), added to the immutability trigger's column list (D-A3); its backtests are reported with the legacy strategy's trial count alongside. A changed specification remains a new version of the same strategy. |
| A17-f | The new account's opening balance and quote currency | **Decided, 2026-12-20** (plan rev 1.31) | (1) **Quote currency USD**, recorded in the account registry. (2) **The opening balance is entered by the owner at enablement** (A17-g), re-authenticated and audited, together with the new account's risk policy version (A17-d) and its absolute `max_position_notional`. PH-4 builds and tests enrolment with fixture amounts labelled as test data; no default or fallback balance exists in code. Enrolment is fresh paper capital (D-A6). Tests: T133; T113 extended. |
| A17-g | When the new account may start paper trading | **Decided, 2026-12-20** (plan rev 1.5) | Enabled only after PH-13's paper-only acceptance, by a separate, re-authenticated owner action, never before PH-8. Preconditions: the owner-approved risk policy version (A17-d), the enrolled opening balance (A17-f) and the enablement record (T113). |

### 2A.5 Readings confirmed by the owner (plan revision 1.29, 2026-12-20)

1. **R13 applies per account.** The R13 trigger works on (account, instrument) and never reads a legacy row; a new-account entry on an instrument the legacy account holds is allowed. The "per paper account" wording in §3.4 rests on this reading. Test: T131.
2. **R15 applies to the new account only.** It rests on the asset ledger, which exists only for `protective_halt` accounts (D-A9); the database refuses an R15 freeze or classification row for the legacy account. Test: T79 extended.
3. **The global kill switch stays global** (D-A8). On the new account it is matrix row 20 (Freeze Execution, §5), with A14 and A9 applying; on the legacy account its behaviour is unchanged. Engaging needs no re-authentication (API and CLI); releasing needs it; while engaged it blocks entries and protective actions in both accounts, leaving positions open. Releasing it does not release an account-scope Halt or Freeze on the new account (PH-9 control events). Test: T109 extended.

### 2A.6 Known limits

- **Interim pause before PH-2 (G13, A17-b).** Until PH-2's database pause (D-A4) is in force, the legacy pause rests on owner-applied interim holds. Holds are checked at risk approval and before an order is recorded, not at send, so three send paths can bypass them: (a) an approval issued before the hold and executed afterwards, then sent by `sync`; (b) an order recorded before the hold whose send was interrupted by a crash, then sent by `sync`; (c) a re-send after the venue reports "not found" (N6). Waiting for open approvals to expire closes (a); D-A4 closes all three.
- **Legacy positions keep their known defects** (N1–N8 where they apply; A18 excludes the legacy account from the N4 and N6 fixes) and are not certified (§2A.1). The legacy account has no unmanaged-balance detection beyond its pooled holdings comparison.
- **A18 (owner decision 2026-12-20): the legacy account is excluded from N4 (stop rounding) and N6 (no automatic re-send).** Neither defect occurs on it once its pause is in force (no legacy stop price is computed again; the paper venue is idempotent by client order id and reads the same database), and applying N6 there would leave legacy stops awaiting manual action. The N4 fix (§6) and the N6 fix (§8.4) apply to `protective_halt` accounts only. The exclusion holds only while the legacy account is on the paper venue; any change reopens A18. Pinned by T118. Legacy positions remain uncertified (A17.6).
- **Legacy stops below the minimum (A20).** A legacy stop whose triggering bar cannot fill below the minimum can stick in the same way; the legacy account is unchanged by A20 (a known limitation, §7.2).
- **No cross-account exposure cap.** Nothing caps combined exposure to one instrument across the two accounts (A17-d: no aggregate limit), and both accounts' stop sells fill against the same candles, so combined paper evidence may be optimistic. On a real venue each account needs its own sub-account (D-A7).
- **Evidence gap.** Until enablement (A17-g) no new entries happen anywhere: the legacy account is paused and the new account is inert. This gap is accepted (plan §7.4 risk 12).

### 2A.7 Scope of the rest of this document

§3 to §13 (asset ledger, instrument attribution, strategy lots, `protection_state`, episodes, coverage, dust records, matrix scopes) apply to the `protective_halt` account only; the database requires `accounting_model = 'protective_halt'` for each of those rows (D-A9). Where a section says "the account", it means one paper account; locks, cycles and reconciliation are per account (D-A8). The legacy account's behaviour is unchanged by this document, and for its positions the status function, API and web return `legacy_managed` (D-A10).

---

## 3. Accounting model

### 3.1 Layers

| Layer | Holds | Compared with exchange truth? |
|---|---|---|
| Asset ledger | Per venue account and per asset: opening balance, every movement, and the expected total and locked amounts | **Yes**: the only layer compared with venue balances |
| Instrument attribution | Per instrument: the platform's attributable base holding (net of base fees), and the instrument's reservations | No. It must *sum* consistently into the asset ledger (§3.2) |
| Strategy lots | Per (strategy version, instrument): attributable quantity, average cost, fees, and the approved stop distance | No. It must sum exactly into instrument attribution |

### 3.2 The asset identity (exact, per asset *a*, per pass)

```
expected_total(a) = opening(a)
                  + Σ buys-of-a-as-base (fill qty)      − Σ sells-of-a-as-base (fill qty)
                  − Σ quote outflow of buys where a is quote + Σ quote inflow of sells where a is quote
                  − Σ fees paid in a
                  + Σ matched deposits(a)               − Σ matched withdrawals(a)
                  + Σ owner-classified adjustments(a)          (re-authenticated, audited, §3.7)

observed_total(a) = venue free(a) + venue locked(a)
```

These two must be **exactly equal**. Any difference, however small, is an unexplained balance change (§3.7).

Consistency with instrument attribution: for each asset *a*,

```
expected_total(a) = Σ_{i: base(i)=a} attributable(i) + unmanaged(a) + cash_attributed(a)
```

- `unmanaged(a)` is the explicitly declared non-platform balance (§3.5).
- `cash_attributed(a)` is the platform's quote cash in *a*.
- A violation is a platform defect. It freezes the account.

**Snapshot consistency (A15, owner decision 2026-12-20).** Adapters declare a `consistent_snapshot` capability. The paper adapter declares it: reconciliation reads the venue's balances, open orders, fills and history together with the platform ledger in one `REPEATABLE READ READ ONLY` transaction, and the identity is evaluated on that exact snapshot. Paper `match()` handles only its own account's orders, under that account's L0. An adapter without the capability must meet venue-onboarding requirement **VO-4** before enablement (bracketed reads: inconclusive means not clean, never a freeze; 10 consecutive inconclusive passes raise a non-critical `snapshot_inconclusive` alert). VO-4 is not designed here. Test: T88.

### 3.3 Instrument attribution

- `attributable(i)` = Σ base quantity bought on *i* − Σ base sold on *i* − Σ base-asset fees on *i*'s fills.
- Every fill belongs to exactly one order, every order to exactly one strategy version, and every order's instrument fixes its assets.
- A fill that cannot be attributed (no order, or an order not ours) is an **unknown fill**: account freeze (row 13).

### 3.4 Strategy lots and multiple strategies on one asset

- **Existing (N3):** one merged position per instrument, with its stop re-measured from the latest buy.
- **Proposed:** a *lot* is (version, instrument). `Σ_lots attributable = attributable(i)` exactly.
- **R13 (forbidden initially, per paper account; revisit by ADR; §2A.5):** an entry on instrument *i* is refused if another strategy version holds a non-zero lot on *i*, or has a non-terminal buy on *i*. This is checked in the entry-recording transaction (§4). The stop of a lot is then unambiguous.
- **Shared base asset across instruments** (e.g. `ETH-USDT` and `ETH-BTC`): each instrument's attribution is separate, and the asset-ledger identity covers their sum. Under the independence test, the two are never independently verifiable.
- **Shared quote asset:** quote cash is tracked in the asset ledger and attributed to versions through allocations (existing ADR 0009 machinery). A quote-asset inconsistency freezes the account.


### 3.5 External holdings, deposits, withdrawals, manual activity

| Event | Handling |
|---|---|
| Opening balances | Recorded once per asset when the account is enrolled, from venue truth, and confirmed by the owner (re-authenticated). On the `protective_halt` paper account the opening balance is the amount the owner enters at enablement (A17-f, A17-g), on a fresh enrolment (D-A6), with no default or fallback. Anything not attributed to the platform is `unmanaged(a)`. On the `protective_halt` account, classifying a balance as `unmanaged` keeps the asset or account frozen until it is transferred out (a classified withdrawal) or reclassified as platform capital (re-authenticated). |
| Unmanaged balance | **Not permitted (R15, decided by the owner).** The platform trades only in a dedicated account or sub-account. A non-zero unmanaged balance freezes the affected asset, or the account (§3.7), until the owner moves it out and classifies the movement. At enrolment, every opening balance must be attributed to the platform. Classification as `unmanaged` exists only as a temporary state awaiting transfer out; it is never sold or used for sizing. |
| Deposit or withdrawal, venue-readable | Matched from `transfers()` and applied to the asset ledger as `unmanaged(a)` until the owner re-classifies it. On the `protective_halt` account, the asset or account stays frozen while it is `unmanaged`, until it is transferred out (a classified withdrawal) or reclassified as platform capital (re-authenticated). |
| Deposit or withdrawal, not readable | Appears as an unexplained balance change: account freeze until the owner records it (§3.7). |
| Manual exchange activity (console trade, another bot, another key) | Shows as `unknown_venue_order` and/or an unknown fill and an unexplained change: account freeze. The owner classifies each fill as unmanaged activity (affecting only `unmanaged`). **It is never auto-adopted into a platform lot**. |
| Platform withdrawals | Never. Keys have no withdrawal permission (CLAUDE.md rule 7). |

The `protective_halt` account and the legacy account are defined in §2A.2. Everything in this table, and the R15 and R16 rules, apply to the `protective_halt` account only; the legacy account's accounting, reconciliation and behaviour are unchanged (D-A9, §2A.5).

### 3.6 Fees, rounding and dust (exact)

**Fees.** Each fill records `fee_amount` and `fee_asset` exactly as reported by the venue. Where a venue gives a fee only in summary form, the adapter must derive it exactly, or the fill is `unknown` and freezes.

| `fee_asset` | Asset-ledger effect | Instrument-attribution and strategy-lot effect |
|---|---|---|
| Quote *q* of the instrument | debit *q* | Lot cost includes the fee; held quantity unchanged |
| Base *b* of the instrument | debit *b* | `attributable(i)` and the lot quantity reduce by the fee; a stop is sized on the net |
| A third asset *c* | debit *c* | **Not permitted initially (R16).** Fees must be in the quote or base asset; the venue's fee-token payment option must be off. A third-asset fee is a fill whose `fee_asset` is neither the instrument's base nor its quote asset. The fee is recorded exactly in the asset ledger (debit *c*), so it is not an identity difference; its **presence is a policy violation** (R16) and a separate freeze cause, reason `third_asset_fee`. It freezes the **affected accounting scope**: asset *c*, and the instrument whose fill it was (§5 row 11). It becomes an account freeze if *c* is a quote or cash asset (§5 row 12). |

**Fee finality (A19, owner decision 2026-12-20).** Every fill records `fee_asset` and `fee_status` (`final` or `pending`). Only fills with a final fee count in `attributable`; a fill with a pending fee is `unknown` (§3.8) and blocks D on its instrument until the fee is final. The paper adapter declares every fee `final` and in the quote asset, so nothing observable changes in paper. The conservative-bound alternative (sizing the stop on the gross quantity less a validated maximum fee) is deferred to venue-onboarding requirement **VO-3**; it is not designed here. Test: T87.

**Rounding.**
- No intermediate rounding. Decimal arithmetic at full venue precision.
- Quantities placed at the venue are rounded **down** to the step, so they never exceed holdings.
- Prices are rounded per §6.
- Cost and PnL figures use the existing documented rounding (`ENTRY_STEP` ceiling for the average entry, which is conservative for stops).

**Dust** is attributable quantity below the step or the minimum quantity or notional, so it cannot be offered.
- It remains in `attributable(i)` and in the lot, is reported, and counts in `uncovered(i)`.
- It makes the instrument **unprotectable** (§7.4), so it blocks entries, unless accepted under §7.4: an exact-quantity `accepted_dust` record, possible only when every recorded cause of the episode is `base_fee` or `fill_rounding` (A16, owner decision 2026-12-20; §7.4); effective uncovered (A2, owner decision 2026-12-20) then excludes it.
- Base-asset fees will routinely create dust. Resolving it is an owner decision (R18). It is **never written off silently**.

### 3.7 Unexplained balance changes

- Any `observed_total(a) ≠ expected_total(a)` is an unexplained change.
- Scope: an **asset freeze** on every instrument using *a*, which becomes an **account freeze** if *a* is the quote asset of any active instrument or holds platform cash.
- Notifications follow §9.
- Resolution happens only through an owner-classified adjustment: a re-authenticated, audited record that states the cause (deposit, withdrawal, external trade, venue correction, fee correction, other), the asset, the amount, and evidence such as a venue reference.
- Adjustments never touch instrument attribution or strategy lots unless the cause is a venue correction to one of our fills, and that needs the venue's fill evidence.
- No tolerance exists. A difference of one unit of precision freezes, as surely as a large one.

### 3.8 Attribution confidence (fail closed)

Attribution of asset *a* is **confident** only if all of the following hold:
- the asset-ledger identity holds exactly;
- every fill touching *a* is ours and attributed;
- every fee touching *a* has a known asset and amount;
- every transfer of *a* is matched or owner-classified;
- no order touching *a* has an unresolved outcome.

Otherwise *a* is **unattributable**, and the asset or account freeze of §3.7 applies. No protective action is sized from an unattributable asset.

---

## 4. Concurrency and transaction boundaries

### 4.1 Lock order

This is one global order, extending today's documented order ("`risk_checks` before `paper_account`").

| # | Lock | Kind | Status |
|---|---|---|---|
| L0 | `execution_cycle:{account}` | session advisory, `pg_try_advisory_lock`, held for a whole cycle pass. A second cycle skips its pass and logs it. | new |
| L1 | `risk_checks` | transaction advisory | existing `RESERVATION_LOCK` |
| L1k | `kill_switch` | transaction advisory; its event writes every account's L2 row (A4) | existing, slot new (A4) |
| L2 | `protection_state` row for the account | `FOR UPDATE` by writers, by entry recording and by entry send where its write fires the coverage trigger (A4); `FOR SHARE` by risk approval and the status display | new |
| L3 | `orders_sell` | transaction advisory, also taken by the sell guard | existing |
| L4 | `paper_account` / ledger | transaction advisory | existing |
| L5 | individual `orders` and `alerts` rows | `FOR UPDATE` | existing |

Every transaction takes the subset it needs, in this order. A test checks the order statically (§13.5: T33, T96, T123) and dynamically, by a deadlock-free stress test.

**L2 first, enforced by the database (A4, owner decision 2026-12-20).**
1. `ph_lock_l2(account)` takes the account's `protection_state` row `FOR UPDATE`, records the account in a transaction-local marker, and raises if this session already holds L3 (`orders_sell`) or L4 (`paper_account`) per `pg_locks`. Every transaction whose writes fire the coverage trigger (§4.2) calls it before any such write.
2. An immediate row trigger on each table in the coverage-trigger list (§4.2) refuses a write unless the marker names the row's account.
3. The deferred trigger re-takes L2 with `NOWAIT` at commit: instant for a transaction holding it, and failing closed, not deadlocking, for one that set the marker without the lock.
4. A transaction touching several accounts takes their L2 rows in ascending account id; the kill switch (L1k) takes every account's.
5. `strategy_hold` is a leaf lock, never held with L0–L5 (holds are read live, A3).
6. Known limitation: raw SQL with database privileges can set the marker without the lock; that loses lock-order discipline only, since `NOWAIT` prevents the deadlock and the deferred trigger keeps `protection_state` exact.

**No buy after a gate-input change in the same transaction (A5, owner decision 2026-12-20).** The A4 marker-checking row trigger, after each write, adds the row's account to the transaction-local list `ph.dirty_accounts`; a kill-switch event adds every account. BEFORE-row triggers on a buy insert and a buy's 0→1 submit refuse if `ph.dirty_accounts` contains the row's account; the buy's own write is checked before it marks its account, so a lone buy passes. Consequently at most one entry write per transaction, with no other gate-input change before it; a write on another account does not block, except the kill switch. Known limitation, as A4: a raw-SQL session with database privileges can clear the list; the deferred trigger still makes `protection_state` exact at commit and the next gate check sees it.

### 4.2 `protection_state` (one row per venue account)

Its columns:
- `coverage_epoch` (bigint, incremented by every coverage-affecting change);
- `uncovered_instruments` (int);
- `unprotectable_instruments` (int);
- `entry_blocked` (bool, derived);
- `block_reasons` (text[]);
- `last_clean_pass_at`;
- `current_pass_id`, `pass_owner_pid`, `last_clean_pass_id` and `clean_read_at` (A3-PF, below);
- `cid_epoch` (§8.5);
- `updated_at`.

**Maintained by the database, not trusted from the application.** A `DEFERRABLE INITIALLY DEFERRED` constraint trigger fires on:
- `fills` insert;
- `orders` insert, or update of a sell's or buy's state, `filled_quantity`, `confirmed_at` or `cancel_requested_at`;
- `alerts` insert or acknowledgement of a kind with entry-halting effect;
- kill-switch and halt-control events;
- ledger adjustments.

At commit it recomputes `attributable`, `stop_covered` and `uncovered` for the affected instruments from committed rows, then updates `protection_state` under L2 (re-taken with `NOWAIT`, A4). So no transaction can commit a coverage change without updating the row in the same transaction.

**Stored gate inputs (A3, owner decision 2026-12-20).** The deferred trigger also stores the account-wide inputs of `entry_gate` (§4.3): effective uncovered (A2) and unprotectable, R3 pending confirmations, unresolved outcomes, halt and freeze controls, halting alerts, and the kill switch (global: its writer updates every account's row). Every writer of any input locks the affected account's `protection_state` row `FOR UPDATE` (lock order per A4, §4.1).

**Pass freshness (A3-PF, owner decision 2026-12-20).** `current_pass_id`, `pass_owner_pid`, `last_clean_pass_id` and `clean_read_at` are written by the cycle under L0 and L2 `FOR UPDATE`, with `clean_read_at = clock_timestamp()` when reconciliation, fill adoption and the protection step have completed cleanly (§4.5 rule 1). `max_clean_read_age` is **60 seconds** (one cycle period), held in an owner-only, audited setting that agents cannot change.

### 4.3 Where the entry gate is evaluated

The gate is one database function, `entry_gate(account, version, instrument)` (A3, owner decision 2026-12-20), returning pass or fail with `block_reasons`. The buy-insert trigger, the submit 0→1 trigger, risk approval and the status display all call it. It passes only if no entry condition holds:
- stored, account-wide inputs (§4.2): effective uncovered (A2) and unprotectable, R3 pending confirmations, unresolved outcomes, halt and freeze controls, halting alerts, the kill switch;
- inputs read live inside the function: holds, the R13 (forbidden initially, per paper account; revisit by ADR) rule, lifecycle state and account binding, the account's inert or enabled state (D-A13, A17-c), and pass freshness.

**Pass freshness (A3-PF, owner decision 2026-12-20).** The gate requires an open pass; the recorded backend (`pass_owner_pid`) holding that account's L0 per `pg_locks` (a dead worker loses its connection and its lock, so the gate fails at once); `last_clean_pass_id = current_pass_id`; and `clock_timestamp() − clean_read_at ≤ max_clean_read_age`. These four inputs bind at entry recording and the 0→1 send, both of which happen only inside a pass; risk approval and the status display evaluate `entry_gate` and list them in `block_reasons` but do not fail on them. The legacy account keeps its PH-2 pause triggers (D-A4) and today's application checks.

| Step | Transaction | Gate |
|---|---|---|
| Risk approval | L1, then L2 `FOR SHARE` | The gateway refuses approval if the gate fails. **New:** today it checks only the kill switch (N5). |
| Entry recording | L1, L2 `FOR UPDATE` (A4), then insert the order | The gate is re-evaluated. The DB trigger refuses a buy-decision insert if `entry_gate` fails. |
| Entry send (write-ahead) | L2 (`FOR UPDATE` where its write fires the coverage trigger, A4; otherwise `FOR SHARE`), then `begin_submit` (submit_attempts 0 → 1), then commit; *then* the network call | The gate is re-evaluated. The DB trigger refuses the `submit_attempts` 0→1 transition of a buy if `entry_gate` fails. |

**Why there can be no stale snapshot.** `FOR SHARE` on the `protection_state` row conflicts with writers' `FOR UPDATE`.
- An entry gate that starts while a coverage-changing transaction is in flight waits for it. In READ COMMITTED mode, the locked read returns the **latest committed** row.
- While the entry transaction holds `FOR SHARE` (or, for entry recording, `FOR UPDATE`, A4; entries on one account then serialise), no coverage change can commit, so the check and the write are atomic.
- Each gate reads the row afresh; no value is cached across transactions. `coverage_epoch` is recorded with the entry for audit.

### 4.4 Each concurrent actor

| Actor | Boundary |
|---|---|
| **Concurrent workers or cycles** | L0 serialises passes per account. The per-transaction locks still apply, as defence in depth: API paths, CLI and a second worker that skipped L0 cannot violate the invariants, because the DB triggers enforce them. |
| **Fill adoption** | One transaction: L2 `FOR UPDATE`, then L3/L4, then insert fills, apply the ledger, update the order. The deferred trigger recomputes coverage. A buy fill makes `uncovered > 0` and `entry_blocked = true` **in the same commit**. |
| **Stop cancellation** (venue-initiated, observed by sync) or expiry | The sync transaction takes L2 `FOR UPDATE` and L3, then moves the order to terminal. The trigger recomputes. Coverage loss and the entry block commit together, and the `position_uncovered` alert is inserted in the same transaction (§7.2). |
| **Take-profit cancel by the platform** | Write-ahead: one transaction (L2 `FOR UPDATE`, L3) sets `cancel_requested_at`. Then the network call. Then a confirming transaction. While unconfirmed, the order counts as reserved (§2.2). |
| **Reservation changes** (any sell record, send, ack, cancel or terminal) | L2 `FOR UPDATE`, then L3 (the sell guard also takes L3). The sell guard checks `reserved ≤ attributable` and Σ stops ≤ attributable at insert time. |
| **Order submission** | Write-ahead `begin_submit` under the gate (§4.3) for buys, and under L2/L3 for sells. The network call happens only after commit. |
| **Owner actions** (acknowledge, release, adjustments, controls) | L2 `FOR UPDATE`, then L5; the trigger recomputes. |

### 4.5 The residual window (cannot be closed in the database)

Exchange-side events, such as a venue cancelling a stop, are visible only after the platform reads them. Rules that bound the window:
1. In a pass, **entries are sent only after**:
   - the pass's reconciliation and fill adoption completed cleanly for every instrument with attribution or working orders;
   - the protection step ran;
   - `last_clean_pass_id = current_pass_id`, the pass's L0 holder is live, and `clean_read_at` is within `max_clean_read_age` (A3-PF, owner decision 2026-12-20; §4.3).
2. Entry sends happen only in that phase of the pass, under L0.
3. An exchange event between the last read and the entry send cannot be prevented. It is detected on the next read, at which point entries are blocked.

This is recorded as risk U1.

### 4.6 Performance limits (technical acceptance, plan rev 1.36)

Accepted by the owner on 2026-12-20 as a technical gate, not a risk limit. The deferred coverage trigger's commit-time overhead per transaction: p95 ≤ 50 ms and p99 ≤ 200 ms. A whole cycle pass per account: p99 ≤ 10 s. `NOWAIT` refusals in the stress run are recorded, each resolved by the next pass. Measured on a fixed, seeded fixture (both accounts, 50 instruments on the new account, 3 open orders per instrument, 10,000 historical fills), recorded with the hardware, PostgreSQL version and seed, by a benchmark script under `scripts/`, not in the default test suite. A missed limit fails PH-7's acceptance and leads to optimisation or a design revisit, never to weakening the trigger or moving coverage into the application. Re-measured in PH-13 and on the production host before enablement. Measurement: T137.

---

## 5. Complete halt/freeze action matrix (action F removed)

**Action classes:**

| Code | Action |
|---|---|
| A | Any buy or risk-increasing order (record or send) |
| B | A take profit, only as an atomic OCO leg at initial protection under the `atomic_oco` profile |
| C | Send a stop already recorded but unsent |
| D | Record and send a new stop for `min(uncovered, free)` at the approved price (§6) |
| E | Cancel our own take profit (write-ahead, confirmed) to make room for D |
| G | The **existing** normal exit path: cancel protection, then sell. Unchanged, outside protective handling; see FX-1 and R14. On `protective_halt` accounts in paper, run as one audited exit unit (A1, note ³) |
| R | Reads, reconcile, lookups, fill adoption, status, notifications |

R is always permitted. "acct" means the whole account; "asset *a*" means every instrument using *a*.

| # | Condition | Scope / mode | A | B | C | D | E | G | Recovery |
|---|---|---|---|---|---|---|---|---|---|
| 1 | None | – | ✔ | ✔¹ | ✔ | ✔ | ✔ | ✔ | – |
| 2 | `stale_valuation` | acct halt | ✘ | ✘ | ✔ | ✔ | ✔ | ✘ | Fresh prices, then owner acknowledgement (as today) |
| 3 | `position_uncovered` on X | acct halt | ✘ | ✘ | ✔ | ✔ | ✔ | ✘³ | Coverage restored, and owner confirmation of restoration (R3, A8); a clean full exit unit is waived (A1, note ³) |
| 4 | Unprotectable on X (below minimum, unrepresentable, or dust without an owner resolution). Owner-accepted dust: row 1, see §7.4. Unaccepted dust opens no `position_uncovered` episode (A2). | acct halt | ✘ | ✘ | ✔ | ✔² | ✔ | ✘ | `uncovered(X)` = 0 through owner action (R18); never automatic |
| 5 | `protection_failed` on X | acct halt; X per §8 | ✘ | ✘ | ✔ | ✔ (X per §8) | ✔ | ✘ | Per §8, then owner acknowledgement |
| 6 | Unresolved outcome on X (`sending`, `unknown`, cancel unconfirmed, past window) | acct halt; X freeze except lookups | ✘ | ✘ | X ✘ / ✔ | X ✘ / ✔ | X ✘ / ✔ | ✘ | Automatic when lookups resolve it (§8.4); then rows 3–5 apply as needed. The freeze on X holds even when only a buy is unresolved (A6, owner decision 2026-12-20; relaxation deferred to VO-1, §8.4) |
| 7 | Manual **Halt Trading** | acct halt | ✘ | ✘ | ✔ | ✔ | ✔ | ✘ | Owner release (re-auth) |
| 8 | `order_mismatch` on X, independence test passes | X freeze; acct halt | ✘ | ✘ | X ✘ / ✔ | X ✘ / ✔ | X ✘ / ✔ | ✘ | Owner release |
| 9 | `order_mismatch` on X, test fails | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | Owner release |
| 10 | Attribution inconsistency on X only, with X's assets unshared and the test passing | X freeze; acct halt | ✘ | ✘ | X ✘ / ✔ | X ✘ / ✔ | X ✘ / ✔ | ✘ | Owner release |
| 11 | Unexplained balance change, unattributable asset *a*, or a third-asset fee in *a* (`third_asset_fee`, §3.6), with *a* not a quote or cash asset | asset *a* freeze, and for `third_asset_fee` the instrument whose fill it was; acct halt | ✘ | ✘ | *a* ✘ / ✔ | *a* ✘ / ✔ | *a* ✘ / ✔ | ✘ | Owner adjustment (§3.7) and release |
| 12 | Unexplained balance change, unattributable asset, or a third-asset fee (`third_asset_fee`, §3.6), where *a* is a quote or cash asset | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | Owner adjustment and release |
| 13 | `unknown_venue_order` or unknown fill (manual activity, another key) | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | Owner classification (§3.5) and release. On the `protective_halt` account, a classification as `unmanaged` keeps the freeze until the asset is transferred out (classified withdrawal) or reclassified as platform capital (re-authenticated) |
| 14 | Unmatched transfer (venue-readable) awaiting classification | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | Owner classification and release. On the `protective_halt` account, a classification as `unmanaged` keeps the freeze until the asset is transferred out (classified withdrawal) or reclassified as platform capital (re-authenticated) |
| 15 | Reservation inconsistency (`observed_locked ≠ expected_locked`), or an `insufficient_balance` the platform cannot explain | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | Owner release |
| 16 | Permission or authentication failure, credential failure, suspected compromise | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | Owner release after the key is checked or rotated |
| 17 | Exchange-wide uncertainty: `reconciliation_failed`, venue degraded or in maintenance, skew > `clock_skew_max`, cross-instrument read errors | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | **Automatic**: 3 clean passes over ≥ 2 min (§2.4); the alert stays for acknowledgement |
| 18 | Trading state unreadable (database or gate read failure) | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | **Automatic, staged** (A7, owner decision 2026-12-20): once readable, the first clean pass steps the account down from freeze to halt (the scope of rows 2, 3 and 7: C, D and E allowed; A, B and G blocked); entries return only after 3 consecutive clean passes, the first and third ≥ 2 min apart (§2.4, D4, T51). A T51 disqualifier during the count resets the entry count, and re-freezes only if it is itself a freeze row; the database or gate becoming unreadable again re-freezes and restarts both stages. The alert stays visible and is not halting |
| 19 | Database restore detected, or `cid_epoch` not yet re-confirmed (§8.5) | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | Owner re-confirmation after full reconciliation (R19) |
| 20 | Manual **Freeze Execution** | acct freeze | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | Owner release (re-auth) |
| 21 | Live mode without a verified notification channel | worker does not start | ✘ | ✘ | ✘ | ✘ | ✘ | ✘ | Channel verified (§9.5) |
| 22 | R13 (forbidden initially, per paper account; revisit by ADR): another version holds or is buying X | entry refused for that version only | ✘ (on X, other versions) | – | ✔ | ✔ | ✔ | per row 1 | Automatic when the other lot is zero |

¹ Only under the `atomic_oco` profile, and only as part of the initial atomic placement.
² D is attempted only for any portion at or above the venue minimum. The sub-minimum remainder stays uncovered.
³ **One audited exit unit (A1, owner decision 2026-12-20).** An exit G that starts in row 1 may finish its own sell after its own cancel puts the position in row 3, within six database-enforced limits: (1) the unit starts only in row 1, by an exit-unit row (account, instrument, exit decision, cancelled orders) written in the same transaction as the first cancel; a partial unique index allows one open unit per instrument; (2) it overrides **only** row 3 caused by its own cancels (the `position_uncovered` alert records the causing cancel); any other row arising mid-exit applies as usual and refuses the sell; (3) the sell guard still applies, and the sell is one order with a deterministic client order id; (4) the unit closes when the sell is terminal or is not recorded within the cycle, and any remainder is ordinary row 3, re-protected by D at the approved price; (5) `entry_blocked` stays true throughout, and the exit window is raised and reported (R14); (6) paper only, `protective_halt` accounts only. The legacy account keeps today's exit path; FX-1 is still required before anything live (R14).
**Acknowledgement waiver for clean full exits (A1 follow-up, owner decision 2026-12-20; amends R3, I1, U16).** An exit unit's own `position_uncovered` episode needs no confirmation only when, each checked by the database at unit closure: (1) the unit closed because its sell is terminal and filled; (2) `attributable = 0` on the instrument afterwards (dust, a partial exit or any remainder re-protected by D means full R3); (3) no other matrix row arose while the unit was open, and every cancel and the sell were confirmed, with no unknown outcome; (4) the unit closed within its cycle; (5) `protective_halt` account, paper only. Otherwise R3 applies in full. The alert is still raised, stored and notified at once with one recovered notice (R14), appears in the audit trail and daily summary, and records the waiver with the conditions it met. Entries stay blocked while the unit is open.

"X ✘ / ✔" (and likewise for an asset): not on X, permitted elsewhere only after that instrument passes its own same-pass checks.

**Precedence.** The effective mode is the strictest of the account, asset and instrument rows, with freeze over halt over normal. Escalation is automatic. De-escalation follows the recovery column. Only rows 6, 17, 18 and 22 recover automatically, and every recovery is audited.

**What changed from revision 2:**
- Column F was removed.
- Rows 4, 6, 10–14, 19 and 22 were added.
- Holdings rows were rewritten as attribution and asset rows (N1).
- G is now explicitly the unchanged existing exit path, permitted only in row 1.

**Unsent orders under a freeze (A14, owner decision 2026-12-20).** On the `protective_halt` account, while the account (or the stop's instrument or asset) is frozen, the send path skips a recorded unsent stop, and an unsent OCO pair (B), writing nothing: it stays `pending_submit`, in `reserved`, out of `stop_covered`, and is not an unresolved outcome (§2.4 criterion 4). At release, before C sends it, it is re-validated against D's rule (quantity ≤ `min(uncovered, free)` at the approved price): if it fits, C sends it with its original client order id; if not, it is withdrawn locally then, after release, and D records a new stop. Unsent entries keep today's local withdrawal with no venue call, so no entry approved before a freeze is sent after it. Unsent exit-unit orders follow the A1 exit-unit rules (note ³). The legacy account keeps today's code. D12 therefore means: under Freeze no venue call is made and no order is created. Tests: T48, T127.

---

## 6. Protective stop-price rounding

**Rule.** A sell stop triggers when the price falls to it. A **higher** stop price gives a smaller loss and is more protective. So:

```
P_raw  = entry_avg × (1 − d/100)                (exact decimal; d = approved stop distance in %)
P_stop = ceil_to(P_raw, tick)                   (round UP to the venue tick)
```

**Constraints:**
- `P_raw ≤ P_stop < P_raw + tick`, so the realised stop distance never exceeds the approved one.
- If `P_stop ≥ entry_avg`, the approved distance cannot be represented at this tick. Do not place it, and never invent a different price.
  - **At approval:** the risk gateway refuses an entry whose distance is under one tick at the expected entry price (new check).
  - **At protection:** if it happens anyway (for example the average moved), the instrument becomes `BLOCKED_OWNER` with reason `stop_unrepresentable`, and its status is `unprotectable` (§7.4, §9.4). Acceptance is refused for this reason (A11, owner decision 2026-12-20; T119), so the instrument blocks entries until the owner resolves it.
- This rounding (the N4 fix) applies to `protective_halt` accounts only; the legacy account is excluded (A18, owner decision 2026-12-20; §2A.6).
- Venue price filters (min/max price, percent bands) are checked before sending. The only adjustment ever allowed is further **up** by whole ticks, to meet a minimum-price filter, and never at or above the last known market price. Otherwise the rejection category is `invalid_order` (§8.2). A stop is never moved down.
- `entry_avg` keeps its existing `ceil_to(cost/qty, ENTRY_STEP)`. Rounding the average up also raises the stop, which is consistent.
- **Quantity** rounds **down** to the step. The remainder is dust (§3.6).

**Examples:**

| Entry avg | d | Tick | P_raw | Existing (floor) | Proposed (ceil) | Loss per unit, proposed vs approved |
|---|---|---|---|---|---|---|
| 101.13 | 2.37 % | 0.01 | 98.733219 | 98.73 (loss 2.40 > approved 2.396781) | **98.74** | 2.39 ≤ 2.396781 ✔ |
| 101.13 | 2.37 % | 0.5 | 98.733219 | 98.5 (loss 2.63) | **99.0** | 2.13 ≤ 2.396781 ✔ |
| 100.00 | 2.50 % | 0.01 | 97.5 | 97.50 | **97.50** | 2.50 = 2.50 ✔ |
| 0.0153 | 1.00 % | 0.0001 | 0.015147 | 0.0151 | **0.0152** | 0.0001 ≤ 0.000153 ✔ |
| 0.0153 | 0.50 % | 0.0001 | 0.0152235 | 0.0152 | 0.0153 = entry: **refused** (`stop_unrepresentable`) | – |

**Property** (to be tested over generated inputs): for every positive entry, `d ∈ (0, 100)` and tick > 0, either the stop is refused as unrepresentable, or:
- `P_stop` is a multiple of the tick;
- `P_stop ≥ P_raw`;
- `P_stop − P_raw < tick`;
- `entry_avg − P_stop ≤ entry_avg × d/100`.

The existing floor rounding fails the third and fourth of these (negative gate).

---

## 7. Coverage monitor, entry block and unprotectable positions (D6)

### 7.1 Entry block

- `entry_blocked` is true whenever any instrument has **effective uncovered** > 0 (A2, owner decision 2026-12-20): `uncovered(i)` minus any **valid** acceptance for exactly that quantity, covering both `accepted_dust` (R18) and `accepted_unprotectable` (A11). Raw `uncovered(i)` is still stored and shown; a database rule keeps effective uncovered ≥ 0 (an acceptance larger than current uncovered is void). The R5 alert (§7.2) uses the same effective uncovered.
- Every other cause of uncovered quantity keeps blocking: a new fill, a lost stop, unaccepted dust, an unknown outcome, the normal exit window (R14), an unfillable triggered stop (A20).
- It is computed by the database (§4.2) and enforced in every entry transaction through `entry_gate` (§4.3, A3).
- **There is no grace period.** The 10-minute `unprotected_position` path no longer influences trading (R12).

### 7.2 Critical alert

`position_uncovered` (critical; entry-halting; protective actions permitted) is inserted **in the same transaction** that makes `uncovered(i) > 0` on quantity that was covered: a stop cancelled, expired, rejected, withdrawn, or an OCO stop leg cancelled.

**Unfillable triggered stops (A20, owner decision 2026-12-20), `protective_halt` accounts only.** The paper venue records the no-fill reason (`below_min_notional`, `no_volume`) on any triggering bar. A stop is not `stop_covered` from any pass where its latest triggering bar did not fill for `below_min_notional`: `position_uncovered` with reason `stop_unfillable` (critical), entries blocked. If the price recovers above the stop, coverage returns and the episode needs your restoration confirmation (A8); if the remainder is below the minimum even at the approved stop price, it is unprotectable and the A11 path applies (§7.4). `no_volume` does not change coverage; it is recorded and shown, and `stop_gapped` still fires on a later fill below the stop. The fill model is not changed: whether paper applies the minimum to triggered stops and partial pieces is deferred to venue-onboarding requirement **VO-2**; it is not designed here. The legacy account is unchanged (a known limitation, §2A.6). Test: T120.

For a **new fill (R5, decided by the owner):**
- the entry block applies in the commit that adopts the fill;
- `position_uncovered` (critical) is raised only if the fill's stop is not **confirmed** by the end of the pass that adopted it;
- a pass that ends early (error, freeze, crash) counts as unconfirmed, so the alert is raised by the next process to run the pass's close-out, or by the restart recovery in §8.4.

Quantity that was previously covered and loses its stop alerts at once, as above.

### 7.3 Protective actions continue

Per §5 and §8.

### 7.4 Unprotectable positions

**Definition.** `uncovered(i) > 0` and the uncovered quantity cannot be offered, for one of these reasons:
- it is below the step;
- it is below the minimum quantity;
- its notional at the approved stop price is below the minimum notional (the approved stop price does not change, so price movement neither causes nor cures this; A11);
- the stop is `stop_unrepresentable`.

| Requirement | Rule |
|---|---|
| Entries | **Blocked globally** for as long as it lasts (`unprotectable_instruments > 0` sets `entry_blocked`) |
| Visibility | Status `unprotectable`, showing the actual `uncovered` quantity, the reason, the minimums that apply, and the time since |
| Notifications | Critical, on the §9 schedule, for as long as it lasts. Acknowledgement does not silence it (R4). |
| Automation | **No** liquidation, no stop-price change, no rounding up of quantity, no buying to reach the minimum, and no automatic re-classification |
| Resolution | Owner action only. Until then the fail-closed consequence stands: entries stay blocked. |

**Dust (R18, owner decision rev 3.2): exact accounting, explicit owner-controlled resolution.** The capped exemption of rev 3.1 is **withdrawn**.

*Definition of dust.* The remainder `attributable(i) − floor_to(attributable(i), step)`, or a whole holding below the venue's minimum quantity or notional, **that arose only from fees or rounding of the platform's own fills**. Quantity left uncovered by a lost, rejected or cancelled stop is never dust, whatever its size.

*Provenance (A16, owner decision 2026-12-20).* Each uncovered episode carries an append-only list of causes, written only by the deferred coverage trigger from the row that changed coverage: `base_fee` (the remainder from a buy fill's base-asset fee), `fill_rounding` (a fill quantity that is not a whole number of steps), `coverage_lost` (a stop cancelled, expired, rejected or withdrawn, a partial stop fill's remainder, or an unfillable piece, A20), `transfer`, `adjustment`. A remainder is dust only if it passes the size test above and every cause since the episode began is `base_fee` or `fill_rounding`; otherwise it is non-dust unprotectable and is resolved through `accepted_unprotectable` (A11). The causes reset only when the episode closes (A2). An `accepted_dust` record stores its episode id and causes, and the database refuses `accepted_dust` for an episode with any other cause. Deliberate trade-off: fee dust and a lost stop in the same episode are labelled non-dust, and entries stay blocked until you act either way. Test: T130.

*Default.* Dust is unprotectable, with every rule of the table above: entries blocked globally, visible, critical reminders, and no automation.

*Owner resolutions.* Each is per instrument and per exact quantity, re-authenticated, audited and append-only.
1. **Convert or sell** (venue dust conversion, or a manual sale). The resulting fills and conversions are classified (§3.7) and reduce the lot exactly.
2. **Accept the residue.** An `accepted_dust` record holds: instrument, lot, exact quantity, valuation and price age at acceptance, reason, owner principal, and time.
   - While `dust(i)` equals the accepted quantity exactly, that residue does not count as unprotectable.
   - It stays in `attributable`, the lot and the asset-ledger identity, with status `accepted_dust`, on the dashboard and in a daily summary.
   - Any change to `dust(i)` (a new fee residue, a fill, a conversion) **voids the acceptance automatically**, and entries are blocked again until you resolve the new quantity.
   - You may revoke an acceptance at any time.
3. **Hold.** Leave it unresolved: entries stay blocked.

*Never:* automatic acceptance, write-off, tolerance, cap-based exemption, or resolution by any model.

*Non-dust unprotectable holdings (A11, owner decision 2026-12-20).* A remainder that is unprotectable but not dust (below the step, minimum quantity or minimum notional; not `stop_unrepresentable`, §6) may be accepted for its exact quantity under R18's controls: owner only, re-authenticated, audited, append-only, per instrument and exact quantity, revocable, never automatic or by a model. Status `accepted_unprotectable` (distinct from `accepted_dust`): kept in `attributable` and the lot, shown with its unprotected value and in the daily summary. It is voided automatically by any change in quantity **or** in the instrument's step, minimum quantity or minimum notional; price movement alone does not void it. No value cap (R18 rejected caps). Accepted cost: that value, below the venue minimum at the approved stop price when accepted, may be lost entirely. Test: T119.

*Invariants.*
- `unprotectable_instruments` counts every instrument with dust > 0 and no valid `accepted_dust` row for exactly that quantity.
- A trigger voids `accepted_dust` when the instrument's dust changes.
- `accepted_dust` rows require an owner principal and a re-authentication reference.
- Unaccepted dust is `unprotectable` (row 4), never `position_uncovered` (A2, owner decision 2026-12-20): it never lost protection, so it opens no R3 episode; it still blocks entries until you resolve it under R18.
- A lost-stop quantity that becomes unprotectable keeps its `position_uncovered` episode; your A11 acceptance of that quantity closes the episode as `accepted`, with no separate restoration confirmation; if the acceptance is later voided, a new episode starts (A2).

*Operational consequence.* On a venue that charges buy fees in the base asset, each buy can create new dust. That blocks entries until you act on it. See U4.

---

## 8. Protection state machine, rejections and unknown outcomes (F removed)

### 8.1 States (per instrument, per uncovered episode)

```
COVERED ──(uncovered>0)──► UNCOVERED ──(pre-write checks pass)──► PLACING ──(ack + lookup open)──► COVERED
                              │  ├─(shortfall reserved by our TP)──► CLEARING_TP ──(terminal confirmed, fills adopted)──► UNCOVERED
                              │  │                                       └─(unconfirmed past window)──► OUTCOME_UNKNOWN
                              │  ├─(freeze applies)──► FROZEN ──(freeze lifted)──► UNCOVERED
                              │  └─(unprotectable)──► UNPROTECTABLE ──(owner action changes attribution)──► UNCOVERED|COVERED
PLACING ──(sending; no answer / timeout / crash)──► OUTCOME_UNKNOWN ──(§8.4 resolution)──► COVERED | UNCOVERED | BLOCKED_OWNER
PLACING ──(rejected)──► classify (§8.2) ──► RETRY_WAIT | BLOCKED_OWNER | FROZEN | UNPROTECTABLE
RETRY_WAIT ──(next_retry_at reached, checks pass)──► PLACING
RETRY_WAIT ──(limit reached)──► BLOCKED_OWNER
BLOCKED_OWNER ──(owner re-auth acknowledgement "retry")──► UNCOVERED (attempt count reset)
any ──(coverage restored by any path)──► COVERED
```

The states are persisted in a `protection_episodes` table (instrument, state, attempts, `next_retry_at`, `last_category`, `started_at`). Each transition is audited and made under L2 `FOR UPDATE`. **There is no exit state and no exit transition.** Revision 2's F is gone.

### 8.2 Rejection classification

| Category | Next state | Automatic retry |
|---|---|---|
| `transient` | `RETRY_WAIT` | Backoff 1, 2, 5, 10, 30 min, then every 30 min. Each attempt needs fresh pre-write checks; an attempt skipped because a check failed does not count. Strict limit per episode (R2). Same price; quantity recomputed. |
| `invalid_order` | Re-read the venue rules, then one retry adjusted **up** only (§6) and with quantity rounded down. Then `BLOCKED_OWNER`. | Once |
| Below minimum, or unrepresentable | `UNPROTECTABLE` / `BLOCKED_OWNER` | Never |
| `price_breached` | `BLOCKED_OWNER` (status `breached`) | Never; no new price is computed |
| `insufficient_balance`, explained by our own take profit | `CLEARING_TP` | Via E, then D (counts toward the limit) |
| `insufficient_balance`, unexplained | Row 15, account freeze | Never |
| `permission` | Row 16, account freeze | Never |
| `unknown` or unmapped | `BLOCKED_OWNER` | Never |

### 8.3 Retries are independent of notifications

- The retry schedule is anchored at the episode's first rejection.
- Reminders are anchored at the episode's start (§9).
- Neither one moves, delays or suppresses the other. Separate tables hold them, and separate code paths run them.

### 8.4 Unknown outcomes: persistence and recovery

**Write-ahead states, persisted before any network call:**
- `sending` (`submit_attempts > 0`, no answer recorded);
- `cancel_requested` (`cancel_requested_at` set, no confirmation).

Existing behaviour has the first; the second is new.

A timeout or error becomes `unknown`.

On **every** start of a process or worker, and after any database recovery, orders in `sending`, `unknown` or `cancel_requested` are treated identically: as unresolved. Resolution only ever reads, never writes:
1. `fills(cid)` and `lookup(cid)`, including closed orders, then `order_history` for the order's time window.
2. **Found** (any state): adopt it. Fills first, then state.
3. **Not found.** This is not proof of absence. An automatic re-send (the same client order id) is allowed **only if** all of these hold:
   - `cid_dedupe = permanent` is declared, **and** it was verified at adapter onboarding by a test-environment check that re-using a closed order's id is refused;
   - "not found" was returned by at least 2 lookups spanning at least `lookup_settle`;
   - `order_history` for the window also shows nothing.
4. Otherwise the order stays `unknown`. The instrument is in `OUTCOME_UNKNOWN`, lookups continue every pass, reminders follow §9, and after the confirmation window (R17) it becomes `BLOCKED_OWNER`. **Paper window (A13, owner decision 2026-12-20): 5 minutes**, declared by the paper profile (paper-only, next to `cid_dedupe` and `lookup_settle`; a new value needs a new profile version), measured in database time from the order's first unresolved moment (the start of its send, the time it was marked `unknown`, or `cancel_requested_at`). After it, lookups and adoption continue, and nothing is re-sent until the owner's re-authenticated retry. A real venue's value remains an onboarding item (R17). The legacy account keeps immediate re-send with no window (A18).
5. **No new order is ever recorded or sent to replace an unresolved one.**
   - The stop generation increments only after the previous stop is confirmed terminal.
   - The unresolved order stays in `reserved`, so `free` excludes it, and the sell guard refuses an overlapping sell.
   - **Kept as is (A6, owner decision 2026-12-20),** including while only a buy is unresolved: on the paper venue an unknown buy resolves at the next pass, and D then re-places a lost stop. The relaxation (D for existing holdings while only a buy is unresolved) is deferred to venue-onboarding requirement **VO-1**, together with the bounded balance tolerance and the second-stop pricing it would need, before any venue whose unknown outcomes can outlast one pass. It is not designed here.
6. The paper venue declares `cid_dedupe = permanent` (its `place` is idempotent on the client order id) and `lookup_settle = 0`. Paper re-sends therefore remain automatic, as today.

**Existing behaviour (N6)** re-sends immediately on the first "not found". Under the proposal, that remains true only for adapters that pass point 3. The N6 fix applies to `protective_halt` accounts only (A18, owner decision 2026-12-20; §2A.6).

**Restarts:**

| Event | Behaviour |
|---|---|
| Process crash during `place` | `sending` persisted; on restart, resolution per 1–5 |
| Worker restart mid-pass | L0 is released by session end. The next pass starts with reconciliation. Episodes resume from their persisted state and `next_retry_at`. |
| Crash during a take-profit cancel | `cancel_requested` persisted; resolved by lookup; never assumed cancelled |
| Database failover with no data loss | Resolution as above, plus a full clean pass before any write (row 18); entries return only after row 18's staged recovery (A7) |

### 8.5 Database restore (data loss possible)

After a point-in-time restore, the database may be missing orders and fills the venue has. Client order ids derived from re-used decision ids could **collide** with ids already used at the venue.

- `protection_state.cid_epoch` is part of every client order id derivation (new). At each bump the database generates it with `gen_random_uuid()`, never derived from the restored value and never entered by the application or the owner; client order ids for the `protective_halt` account are `uuid5(namespace, "purpose:key:epoch")` with the account namespace (D-A14): stable within an epoch, distinct across epochs, with no history parsing and no change of format or length (A12, owner decision 2026-12-20). The legacy account keeps today's ids, with no epoch.
- A restore is detected by a change of the PostgreSQL timeline id (`pg_control_checkpoint()`, recorded by the database; a failover also changes it and requires re-confirmation, failing closed; A12), by a mismatch between the stored "last write" heartbeat and the venue's order history, or is declared by the operator. Any one sets account freeze row 19.
- Recovery is owner-run (R19):
  1. a full reconciliation against `order_history` and `fills` since the backup point;
  2. each venue order or fill is classified as ours (re-adopted with evidence) or as unknown (row 13);
  3. **`cid_epoch` is bumped** (the owner's re-authenticated act, audited with the old and new epochs; the value is generated by the database, A12);
  4. only then is the freeze released.
- Until then, nothing is sent, so no client order id can collide.

**Paper evidence after a restore (plan rev 1.35, owner decision 2026-12-20).** The paper venue, the platform and the candles share one database, so a restore rolls them all back; the history after it is partial and partly re-simulated. (1) Each detected or declared restore records an audited **lost interval**, from the restored database's last-write heartbeat to the detection time, covering both accounts. (2) Labels, reporting only: any fill dated inside a lost interval is shown as "re-simulated after restore" (derived, no schema change), and every verdict, report and chart whose window overlaps one states "paper history lost and partly re-simulated between X and Y (database restore)". (3) Promotion is refused, failing closed, for any version whose paper window overlaps a lost interval, until the owner approves a policy v4; policy v3 is unchanged. A policy v4 is the owner's to approve only if a restore ever overlaps a paper window; the plan records a suggestion for it, not a default. Test: T136.

---

## 9. Notification escalation

1. **Triggers:**
   - `position_uncovered`;
   - unprotectable;
   - `protection_failed`;
   - `OUTCOME_UNKNOWN`;
   - any asset or account freeze;
   - `stale_valuation`.
2. **Schedule (D9):** at once, then +5, +15 and +60 minutes, then hourly, **while the condition lasts**. One "recovered" notice ends the episode. Acknowledgement never silences any of the six triggers above. **After acknowledgement, the cadence is hourly** while the condition lasts (R4, extended to all six by A9, owner decision 2026-12-20); only the single recovered notice ends an episode. A state in which entries are blocked only by an outstanding owner act (an R3 acknowledgement, an A8 confirm restoration) sends an hourly non-critical reminder ("entries blocked: your acknowledgement is pending", with the episode and its recovery time) until the act is done; an A1-waived clean full exit needs no act and sends none. Severities, §9.3 content, retry independence (T63) and R9 are unchanged. Tests: T78, T128.
3. **Content.** Every message contains:
   - the instrument and status;
   - the **actual** `attributable`, `stop_covered` and `uncovered` quantities, and `reserved` and `free`, in venue units;
   - for unprotectable positions, the minimum that applies;
   - the episode state, its start time and the reminder number;
   - the last rejection category, and `next_retry_at` or "no automatic retry: reason";
   - the mode and scope (instrument, asset or account);
   - for freezes, the asset and the size of the unexplained difference.

   Any price-based value carries its age. Messages never contain secrets, keys or account identifiers.
4. **Status (D8).** One function, used by the API, dashboard and messages, computed from the latest pass. Precedence:
   1. `frozen`;
   2. `unverified` (truth not read or matched in this pass);
   3. `breached`;
   4. `unprotectable`;
   5. `unprotected`;
   6. `pending`;
   7. `protected` (`uncovered = 0`, verified this pass, no freeze, carries `verified_at`).

   An alert awaiting acknowledgement never changes the status. It shows as `recovered: true` once coverage is restored.
5. **Channels (D10).**
   - Live: the worker refuses to start without a channel verified by a confirmed test message (the verification window is open: §15.3 R8-live).
   - Paper: R8.
   - Delivery records are kept per (alert, reminder, channel), delivered at least once. A failed delivery never delays later reminders.
   - Persistent delivery failure is shown on the dashboard. Its effect in live mode is open: see §15.3 R8-live.
   - **Catch-up after notifier downtime (A10, owner decision 2026-12-20).** On restart: one catch-up per open episode at its own severity, with §9.3 content recomputed then, the number of missed reminders, and the downtime window from the notifier heartbeat; one summary of episodes that opened and closed during the downtime (instrument, start, end, outcome). The schedule stays anchored to the episode start; slots due during the downtime are collapsed into the catch-up and recorded as `missed` in the delivery records; the next not-yet-due reminder keeps its time; database time throughout. The notifier writes a heartbeat; the status function, API and dashboard show `notifier_stale` when it is more than 5 minutes old (display only). No trading effect (R8). Tests: T94, T129.
   - **External watchdog (plan rev 1.34, owner decision 2026-12-20; required for new-account enablement).** After each completed cycle pass, the execution process sends one outbound request with no body to a URL the owner configures, only if the database is reachable, the notifier heartbeat is under 5 minutes old and the pass completed under its L0. The external dead-man's-switch service alerts the owner through its own channel when pings stop for a grace period set there. No inbound port. The URL is a secret (`SecretStr`, never logged, errors by type only); no account data is sent. No trading effect (R8). Off until configured. **Enablement precondition:** the watchdog is configured, a successful ping is recorded within the last 5 minutes, and the owner's re-authenticated enablement record attests that a test silence alert from the provider reached the owner (T113). The provider, its alert channel and the grace period are the owner's to choose and enter at enablement; the service must not depend on the platform's host. For live trading it is to be mandatory, carried to the live safety review. Test: T135.

---

## 10. Emergency policy (D11)

- It is a versioned, append-only policy record, approved by the owner under re-authentication, with one active-version pointer. Every change is audited. It is **disabled by default**.
- **Triggers** come from a closed list:
  - `uncovered_for ≥ N`;
  - `unprotectable_for ≥ N`;
  - `price_breached`;
  - `outcome_unknown_for ≥ N`;
  - `account_frozen_for ≥ N`;
  - `unacknowledged_critical_for ≥ N`.
- **Actions** come from a closed list. **Version 1 is notification only:** `notify(channel)`, `notify_secondary(channel)`, `repeat_every(minutes)`. **No order action exists in the code.** Adding one would need a code release, an ADR, a safety review and your approval.
- **No AI.** The evaluator takes no model input. Models cannot propose, select or trigger anything.
- **R9 (owner, rev 3.2): the policy stays disabled** until a version is separately configured and approved. Email is recorded as the intended second channel (rev 3.1 answer), but nothing escalates to it until then. Until a version is approved, only the standard escalation of §9 runs. Liquidation stays disabled.

---

## 11. Paper venue profiles (R1 applied)

| Profile | Use | Semantics |
|---|---|---|
| `conservative` | **Default for all new paper trading** | `independent` reservation with per-asset free/locked balances enforced; `native_oco = none` (any take profit refused); `oco_on_partial_fill = unknown`; `breached_stop = reject`; `cid_dedupe = permanent`; fees in the quote asset unless a fee schedule says otherwise (R16) |
| `atomic_oco` | **Research only, explicitly selected** per strategy version and recorded | `independent` reservation; `native_oco = atomic_pair` (one reservation for the list, legs placed together, never attached later); `oco_on_partial_fill = cancels_other` (configurable to `reduces_other`); `breached_stop = reject`. **It represents no particular exchange.** It must not be cited as evidence about the eventual M9 venue. |
| `legacy_paper` | **Historical replay only.** It cannot be selected for new paper trading. | Today's behaviour: shared reservation, take profit attached to an existing stop, breached stops fill at the next bar's open, floor rounding |
| M9 venue profile | Not created | Only once you choose the exchange, built from its documentation and confirmed in its test environment |

**Participation cap (plan rev 1.32, owner decision 2026-12-20).** Declared by the `conservative` profile, for `protective_halt` accounts only: the budget per (venue account, instrument, bar) is 10% of the bar's volume minus that venue account's fills on that instrument in that bar, derived from the fills table (no counter, so re-running `match()` cannot double-count); earlier orders first, with no priority for stops; an exhausted budget leaves the remainder unfilled with reason `no_volume` (A20); no extra lock, since `match()` runs per account under its L0 (A15). The legacy account keeps today's per-order cap. Test: T134.

**Evidence segregation:**
- Every paper order, fill, snapshot and evidence record carries `venue_profile` and `profile_version`.
- Evidence and promotion criteria are computed **per profile**.
- The evidence service refuses to combine records with different profiles. There is no automatic pooling path; a combined view would need your explicit, audited instruction (out of scope here).
- Paper versions now running under legacy semantics: R1a (decided): migration is frozen until an approved transition plan exists (the future transition plan, §15.3 T-plan; T81).

**Paper venue fidelity.** Under each profile the paper venue itself enforces balances, so a sell beyond its own `free` is rejected even if the platform's checks were bypassed. It also offers failure injection, for tests only: transient rejections, unknown outcomes, cancel timeouts, external orders or reservations, venue status changes, lookup lag, and fees in base, quote or a third asset.

---

## 12. Future design requirement FX-1: safe exits with working stops (not designed here)

Removed from this revision: action F. Nothing here implements an exit mechanism. FX-1 must define, before any exit runs under a halt, and before the existing exit path G is relied on in live trading:

1. **Reservation transfer.** How a sell of quantity held by a working stop proceeds when `free = 0`:
   - cancel-then-sell, with explicit protection discontinuity;
   - amend the stop's quantity, where `amend` allows;
   - or a venue-native replace or "cancel-replace" operation.
2. **Confirmation.** Every cancel or amend is confirmed by lookup before the exit is recorded. Unknown outcomes block the exit (as in §8.4).
3. **Protection continuity.** What protects the quantity between cancel and fill. Whether the exit is market or limit. What happens if the exit is rejected, partly fills, or its outcome is unknown: the stop is re-placed for the unsold remainder at the approved price, under §8.
4. **Under halts.** Whether any exit may run under `stale_valuation` (the risk gateway's `stale_account` rule) or Halt Trading (D3 says no).
5. **The coverage monitor.** How the normal exit window is reported (R14).
6. **Tests:** cancel-unknown, a partial exit, an exit rejection with re-protection, a race with stop trigger, and an amend that partly applies.

---

## 13. Required regression tests

Commit rule (plan rev 1.30): each test is committed with the fix or feature that makes it pass, its failing run at the milestone's base commit kept as recorded evidence; no `xfail` anywhere (T132).

None has been written or executed. Write them first; where they describe a defect present at `9bcdbe4`, show them failing; then implement. Each fix gets a negative gate. [P] means run under the `conservative` and `atomic_oco` profiles, and under `legacy_paper` for replay regressions only.

### 13.1 Accounting (asset ledger, instrument attribution, strategy lots)

- **T1.** The asset identity holds exactly for a fixture with: two instruments sharing a quote asset; two sharing a base asset (`ETH-USDT`, `ETH-BTC`); fees in the quote and base asset; a deposit; a withdrawal. Third-asset fees are excluded (they are an R16 freeze condition); their exact asset-ledger effect is tested in T5.
- **T2.** A difference of 1 unit of venue precision in any asset produces an unexplained change, and a freeze of the right scope: the asset, or the account for a quote or cash asset. No tolerance applies.
- **T3a.** `attributable(i)` is never compared with a venue balance. Two instruments sharing a base asset reconcile without a false per-instrument mismatch. **This fails at `9bcdbe4` (N1).**
- **T3b.** On the `protective_halt` account, an unmanaged balance of that shared base asset triggers the R15 freeze.
- **T4.** A base-asset fee reduces `attributable(i)` and the lot. A stop is sized on the net, and is never larger than the venue's balance. **This fails at `9bcdbe4` (N2).**
- **T5.** R16, `protective_halt` account only: a third-asset fee (a fill whose `fee_asset` is neither the instrument's base nor its quote asset) is recorded exactly in the asset ledger (debit *c*), and freezes the affected scope with reason `third_asset_fee`. Three cases: *c* an unshared non-quote asset: asset *c* and the instrument whose fill it was freeze, and entries halt elsewhere (row 11); *c* a quote asset: account freeze (row 12); *c* holding platform cash: account freeze (row 12). This is the only test of R16's behaviour (T79 refers here).
- **T6.** Multiple strategies under R13 (forbidden initially, per paper account; revisit by ADR): a second version's entry on an instrument held by another version is refused, in the recording transaction and by the DB trigger. With zero lots, it is accepted.
- **T7.** Strategy lots sum to instrument attribution, and instrument attribution plus unmanaged plus cash sums to the asset ledger, exactly, across random fill and fee sequences (property test).
- **T8.** A manual console trade shows up as an unknown order and an unknown fill, causing an account freeze. It is never adopted into a lot. Owner classification moves it to unmanaged. On the `protective_halt` account the freeze stays until that quantity is transferred out (classified withdrawal) or reclassified as platform capital (re-authenticated).
- **T9.** An unmatched deposit is an unexplained change and freezes. Once it is matched from `transfers()` and classified, the account recovers.
- **T10.** Dust from base fees remains in `attributable`, the lot and the asset-ledger identity, and is reported. It is never discarded. It blocks entries until you resolve it (§7.4).
- **T11.** An unattributable asset: no protective action is sized from it.

### 13.2 Quantities and reservation [P]

- **T12.** The quantities are computed correctly for: no orders, a stop, an atomic list, an orphaned take profit, a partly filled stop, disjoint stops, a `sending` stop, an `unknown` stop, and a cancel-requested take profit.
- **T13.** An orphaned take profit is not `stop_covered`. `position_uncovered` is raised at once. The take profit is cleared (confirmed), then a stop is placed for `attributable` (S1). **This fails at `9bcdbe4`.**
- **T14.** The same during a stale-price halt (S3).
- **T15.** The sell guard refuses: a standalone take profit; `reserved + q > attributable`; Σ stops > attributable.
- **T16.** `observed_locked ≠ expected_locked`, or an unexplained `insufficient_balance`, leads to an account freeze with no writes.
- **T17.** The paper venue rejects a sell beyond its own free balance even with the platform's checks bypassed.

### 13.3 Partial OCO fills [`atomic_oco`]

- **T18.** The take profit partly fills and the stop is cancelled: `uncovered` equals the remainder, a critical alert is raised in the same transaction, the take profit is cleared, and a stop is placed for the remainder.
- **T19.** The take profit partly fills and the stop is reduced: covered, and nothing is placed.
- **T20.** The take profit partly fills and the stop's state is unreadable: `OUTCOME_UNKNOWN`, with no writes.
- **T21.** The stop partly fills: the remainder is covered, and the take profit's cancellation or reduction is verified.
- **T22.** Property: no generated sequence leaves `uncovered > 0` without `entry_blocked`, an alert, and a status other than `protected`.

### 13.4 Unknown take-profit cancel [P where the take profit exists]

- **T23.** The cancel times out: the take profit remains reserved, and no stop is recorded or sent.
- **T24.** The cancel times out, then the take profit fills at the venue: the fill is adopted, and the stop is sized on the new `uncovered`. No sale exceeds holdings.
- **T25.** The cancel is acknowledged but the lookup shows the order still open: the instrument freezes.
- **T26.** Unconfirmed past the window: `OUTCOME_UNKNOWN`, then `BLOCKED_OWNER`, with reminders throughout. Made specific by A13 (owner decision 2026-12-20): T26-A13 (§13.14).

### 13.5 Concurrency (entry gate and reservations)

- **T27.** Fill adoption against entry recording. Two connections:
  - adoption holds L2 `FOR UPDATE` uncommitted, while entry recording waits on `FOR UPDATE` (A4);
  - after adoption commits, the entry is refused.
  - Repeated 1,000 times with random interleavings: zero entries recorded while uncovered.
- **T28.** Stop cancellation observed (sync) against entry send: the `begin_submit` of a buy is refused when the cancellation commits first, and the cancellation waits if the send's gate transaction holds L2 (`FOR UPDATE` where its write fires the coverage trigger, otherwise `FOR SHARE`; A4). The audit shows the `coverage_epoch` each one saw.
- **T29.** DB-level enforcement: inserting a buy decision order, or moving a buy's `submit_attempts` 0 → 1, while `entry_gate` fails is refused by the trigger even with the application gate bypassed (raw SQL). Extended by A3: each input on its own (T122).
- **T30.** Split by A4 (see T123): **T30a** (negative) a fill insert without `ph_lock_l2` is refused; **T30b** (positive) with L2 taken and `protection_state` not written explicitly, the row is exact at commit.
- **T31.** Two cycles: the second fails L0 and skips. Two workers calling `protect` concurrently produce one stop. Two clearing the same take profit produce one cancel and one stop.
- **T32.** Concurrent sells (protect, take-profit placement, sync) never exceed `attributable`: a stress test over 50 concurrent tasks, with invariants checked after each commit.
- **T33.** Lock order: a static test lists the lock acquisitions per transaction path and checks they follow the order L0, L1, L1k, L2, L3, L4, L5 (A4), and that `strategy_hold` is never held together with L0–L5 (§4.1 item 5). A stress run of all paths for N seconds produces no deadlock.
- **T34.** Risk approval refuses an entry while `entry_blocked` is set (N5). **This fails at `9bcdbe4`.**
- **T35.** Entries are sent only after the pass's clean reconciliation and protection step. A pass whose reconciliation is not clean sends no entries. Rerun under A3-PF (T125).

### 13.6 Stop rounding

- **T36.** The five examples in §6, exactly.
- **T37.** The property test of §6 over generated inputs: at least 10,000 cases, with seeded generation. Negative gate: the floor implementation fails it.
- **T38.** An unrepresentable stop is refused at approval, and becomes `BLOCKED_OWNER` / `stop_unrepresentable` at protection. No other price is ever placed.
- **T39.** Venue filter adjustment moves only up, by whole ticks, never at or above the last known market price. Never down.
- **T40.** Quantity rounds down to the step, never above `free`.

### 13.7 Coverage monitor and unprotectable

- **T41.** A buy fill sets `entry_blocked` in the same commit, with no grace period.
- **T42.** Loss of coverage inserts `position_uncovered` (critical) in the same transaction.
- **T43.** R5 timing:
  - fill and stop confirmed in the same pass: entries blocked in between, no critical alert;
  - stop not confirmed by the end of the pass: critical alert;
  - pass crashes after adoption: the alert is raised by recovery;
  - a confirmed stop lost: alert in the same transaction.
- **T44.** Partial coverage is detected. **This fails at `9bcdbe4` (F1.5).**
- **T45.** Unprotectable (unresolved dust, or any non-dust cause), for each reason (step, minimum quantity, minimum notional reached as the price falls, unrepresentable): entries blocked globally, status `unprotectable` with the actual quantity, critical reminders, and no liquidation, stop change, quantity round-up or buy.
- **T46.** Entries stay blocked while effective uncovered > 0 (A2) and, after restoration, until each episode that raised `position_uncovered` has been acknowledged (R3, A8), except an exit unit waived under A1. Protective actions continue. See T76 and T121.
  The A1 waiver, A2 and A8 rules are in §5 note ³, §7.1 and §15.1 R3; T121 is in §13.14.

### 13.8 Matrix

- **T47.** A parametrised test of condition × action class for all 22 rows of §5, through the real executor and cycle paths. Column F does not exist: grep the code for any exit transition in the protection state machine.
- **T48.** Manual Halt Trading with a fill: the stop is placed and no exit runs. Manual Freeze (A14, owner decision 2026-12-20): no venue call is made and no order is created; unsent stops are left as recorded; unsent entries are withdrawn locally.
- **T49.** The independence test: disjoint assets with Y verified means Y is protected; a shared base or quote means an account freeze; Y failing means an account freeze; two problems mean an account freeze (R6).
- **T50.** Asset-scope freeze: an unexplained change in a non-quote asset freezes exactly the instruments using it, and halts entries elsewhere.
- **T51.** Clean-pass recovery: 3 passes spanning ≥ 2 minutes lift row 17; row 18 lifts in the two stages of A7 (T126). Each disqualifier resets the count (unresolved outcome, reservation difference, unknown order, identity difference, unmatched transfer, skew). Mismatch rows never recover automatically.
- **T52.** Clock skew: an adapter refuses to start without `clock_skew_max`, and refuses a value outside its validated bounds. Skew above it leads to row 17.
- **T53.** Only the owner can engage either control (Halt Trading or Freeze Execution), including the account-scope Freeze on the `protective_halt` account (§2.3, plan rev 1.39), with no re-authentication (owner decision 2026-12-21, plan rev 1.37; §2.3). Only the owner, with re-authentication, can release the controls, adjust balances, classify activity or bump `cid_epoch`. Others get 403, audited.

### 13.9 Rejections, retries, unknown outcomes and restarts

- **T54.** The transient schedule of 1, 2, 5, 10, 30 minutes, then every 30, with a fresh check before each attempt; skipped attempts don't count; the limit leads to `BLOCKED_OWNER` (R2).
- **T55.** `invalid_order` is retried once, up only. `price_breached`, `permission` and `unknown` follow their rows; nothing new is priced.
- **T56.** Process crash after `begin_submit` and before the response: on restart the order is resolved by lookup. With `cid_dedupe ≠ permanent`, there is **no re-send**, and the outcome stays unknown. With `permanent` and the settle rule met, it is re-sent with the same client order id. In neither case is an order with a different client order id created.
- **T57.** Lookup lag: "not found" on the first lookup and found on the second leads to adoption and no duplicate. **This fails at `9bcdbe4` for adapters without permanent deduplication (N6).**
- **T58.** Crash during a take-profit cancel: `cancel_requested` persists, and on restart nothing is placed until the lookup confirms.
- **T59.** Worker restart mid-episode: the state and `next_retry_at` are honoured, and nothing is placed twice.
- **T60.** Database restore simulation: orders sent after the backup point appear as unknown, causing an account freeze. `cid_epoch` bumped by the owner, with the new value generated by the database (A12), gives new ids distinct from all prior ones. Nothing is sent before re-confirmation.
- **T61.** Stop generation increments only after the previous stop is confirmed terminal.

### 13.10 Notifications, status and policy

- **T62.** The schedule (at once, +5, +15, +60, then hourly) under a controlled clock, while uncovered or unprotectable, before acknowledgement. One recovered notice ends it. The schedule after acknowledgement is tested by T78 and T128 only.
- **T63.** Independence: changing the retry timing does not change reminder times, and vice versa.
- **T64.** Messages contain the actual `uncovered` quantity and the fields of §9.3, and no secrets (scanned).
- **T65.** Status precedence (§9.4). `protected` is never shown during a freeze or an unresolved outcome, or without `verified_at`. A recovered, unacknowledged alert shows `protected` with `recovered: true`.
- **T66.** Live start without a verified channel is refused (live gate stubbed; `LIVE_TRADING_SUPPORTED` stays False). Paper follows R8.
- **T67.** Emergency policy: with none active, the standard escalation only. A notification-only policy sends notifications only. An architecture test: the policy module imports nothing that writes orders. Versions are immutable, and owner-only.
- **T68.** Fuzz: no model output field reaches policy evaluation, classification or action classes.

### 13.11 Profiles and evidence

- **T69.** Each profile enforces its semantics. `conservative` refuses any take profit. `atomic_oco` places legs atomically and refuses attaching to an existing stop. `legacy_paper` cannot be selected for new trading.
- **T70.** Every paper record carries a profile and version. The evidence service refuses to combine profiles; there is no pooling code path.
- **T71.** `legacy_paper` reproduces existing behaviour for replay.
- **T72.** Failure injection covers every category in §8.2, lookup lag, cancel timeout, external reservation and fee assets.

### 13.12 Revision 3.2 decisions

- **T75.** Dust resolution:
  - unresolved dust blocks entries and sends critical reminders;
  - acceptance of exactly `dust(i)` unblocks;
  - acceptance of a different quantity is refused;
  - a later fee residue or fill voids the acceptance and blocks again;
  - revocation blocks;
  - acceptance is owner-only and re-authenticated, and the rows are append-only;
  - nothing is ever accepted automatically;
  - quantity uncovered by a lost or rejected stop cannot be accepted as dust;
  - accepted dust remains in the asset ledger, instrument attribution and strategy lots.
- **T76.** R3:
  - a fill whose stop is confirmed within its pass raises no `position_uncovered` alert and needs no acknowledgement;
  - any episode that raised `position_uncovered` (a fill uncovered at the end of its pass, or loss of confirmed coverage) keeps entries blocked after protection is restored, until you confirm restoration (A8);
  - protective actions continue throughout.
  - extended by A1 and A8: the acknowledgement-waiver cases are in T92; premature acknowledgement and zero-position endings in T90 and T91.
- **T77.** R2: the 8th failed transient attempt leads to `BLOCKED_OWNER`, and no 9th attempt is made. Attempts skipped by pre-write checks do not count.
- **T78.** R4: before acknowledgement, the D9 schedule; after acknowledgement, hourly while the position is uncovered or unprotectable; one recovered notice ends it. Extended by A9 (owner decision 2026-12-20): the same rule for each of the six §9.1 triggers, acknowledgement never silences (T128). R9: with no approved policy version, nothing is sent to email, and only the standard escalation runs.
- **T79.** R13: a second version's entry on a held instrument is refused (as T6). R15: a non-platform balance at enrolment or later freezes and is never sold. R16: tested once, in T5.
- **T80.** R12: the legacy `unprotected_position` alert may still be raised, but it is not entry-halting, is not read by the gate, the cycle or the protection state machine, and appears only as a compatibility signal. An architecture test proves no trading path reads it.
- **T81.** R1a and R11: switching a running paper version's venue profile, or migrating an open position or pair to the new model, is refused unless an approved transition record exists (owner, re-authenticated). No automatic migration path exists.

### 13.13 Invariants (always)

- **T73.** `LIVE_TRADING_SUPPORTED` is False. Existing live-trading safety tests stay green. No new path writes to a non-paper adapter.
- **T74.** No AI-contributed record reaches C, D, E, the policy or classification.

### 13.14 Tests added by the A-decisions (plan §3.2)

Copied from the plan, §3.2 (authoritative); complete for T82–T137 except T132, a repository test-tree guard (plan revision 1.30) rather than a design matter. T29, T30, T35, T51 and T76 above are amended to match (pass C1), and T26, T48, T60 and T78 (pass C2).

- **T85.** **Unknown buy on X while X holds a stopped position, and the stop is lost** (A6: freeze kept). On the paper venue, no order on X is recorded or sent while the buy is unresolved; the buy resolves at the next pass; D then re-places the stop for the existing holding at the approved price; no sell exceeds attributable. If the buy does not resolve (lookup failure injected), row 6 escalates per §8.4 and §9, and D is not placed. *(Plan milestone: PH-10.)*
- **T90.** **Premature acknowledgement** (A8, decided). A restoration confirmation before the episode is restored is refused; an alert acknowledgement while uncovered leaves entries blocked after restoration; a confirmation after restoration clears the R3 block; a raw-SQL confirmation timestamped at or before `restored_at` is refused; an alert acknowledgement moves reminders to hourly (R4) and lifts nothing. *(Plan milestone: PH-8.)*
- **T91.** **Episode ended by a zero position** (A8, decided): a normal stop fill on a protected position raises no episode; an episode ended by D's replacement stop filling keeps entries blocked until confirmation; a clean full exit unit is waived (revision 1.9, tested in PH-9 with T92); any other exit needs confirmation. *(Plan milestone: PH-8.)*
- **T92.** **G under the matrix** (A1, one audited exit unit): an exit started in row 1 completes its sell after its own cancel raises row 3; an exit is refused when any other row arises mid-exit, and the stop is re-placed by D; a remainder after a partial, rejected or expired sell is re-protected at the approved price; a second concurrent exit unit on the instrument is refused; a raw-SQL sell without an open unit, or a unit started outside row 1, is refused; `entry_blocked` is true throughout. **Acknowledgement waiver:** a clean full exit clears its own R3 block with a waiver row; each failed condition keeps the block until you confirm restoration (A8): a partial exit, leftover dust, another row mid-exit, an unknown outcome, a unit timeout, a non-`protective_halt` account; a waiver row inserted by raw SQL without a closed qualifying unit is refused (extends T76). Always: the exit sell plus any working stop never exceeds attributable. A stop that triggers during an exit causes no oversell; the guard and the venue reject the second sell. *(Plan milestone: PH-9.)*
- **T96.** **Lock-order enforcement** (A4). A coverage-affecting write on each table in the coverage-trigger list, without `ph_lock_l2` for that row's account, is refused by the immediate trigger (raw SQL, application bypassed). `ph_lock_l2` called while the session holds `orders_sell` or `paper_account` is refused. A transaction that sets the marker without taking the lock, against a holder of L2, fails at commit on `NOWAIT` rather than deadlocking. A stress run of all paths produces no deadlock. *(Plan milestone: PH-7.)*
- **T97.** **A gate-input change and an entry in one transaction** (A5). With the application bypassed (raw SQL), each write that fires the coverage trigger (fill, stop cancellation or expiry, take-profit cancel request, halting alert and acknowledgement, control event, kill-switch event, ledger adjustment) followed in the same transaction by a buy insert or a buy's 0→1 submit for the same account is refused. A second entry write in one transaction is refused. A lone buy passes. A write on another account does not block the buy; a kill-switch event does. *(Plan milestone: PH-7.)*
- **T121.** **Effective uncovered (A2).** Valid `accepted_dust` and `accepted_unprotectable` quantities do not set `entry_blocked`; any other uncovered quantity on the same or another instrument does; unaccepted dust raises no `position_uncovered` and is reported `unprotectable`; a voided acceptance blocks entries again in the same transaction; an A11 acceptance closes a lost-stop episode as `accepted` with no confirmation, and its voiding opens a new episode; raw SQL cannot make effective uncovered negative. *(Plan milestone: PH-7 (predicate), PH-8 (episodes), PH-11 (closure).)*
- **T122.** **The single gate function (A3).** With the application gate bypassed (raw SQL), a buy insert and a 0→1 submit are each refused for every input on its own: effective uncovered, unprotectable, an R3 pending confirmation, an unresolved outcome, a halt, a freeze, a halting alert, the kill switch, a hold, an R13 conflict, a non-paper lifecycle state or wrong account binding, an inert account, and a stale pass with no write since (database time). A kill switch engaged while an entry is in progress serialises with it (the entry either commits before the engagement or is refused). An input writer that does not lock the account's row is refused. `block_reasons` lists every active input, identically from the API and the trigger. The legacy account is unaffected (T111). *(Plan milestone: PH-7.)*
- **T123.** **Deadlock regressions (A4).** (a) Two concurrent entry recordings on one account: both complete or one is refused by the gate; no deadlock (they serialise on L2 `FOR UPDATE`). (b) A sell insert (which takes `orders_sell` in the sell guard) after `ph_lock_l2`, racing a reservation change: no deadlock. (c) A kill-switch event writing every account's row, racing per-account writers on both accounts: no deadlock, and each writer sees the kill switch either before or after, never partially. (d) A transaction touching two accounts in descending id order is refused. **T30 as changed:** T30a (negative) a fill insert without `ph_lock_l2` is refused; T30b (positive) with L2 taken and `protection_state` not written explicitly, the row is exact at commit. *(Plan milestone: PH-7.)*
- **T124.** **Entry transactions stay single-purpose (A5).** The executor's entry-recording and entry-send transactions perform no other write that fires the coverage trigger; a change merging adoption, or any other gate-input write, into either is caught. *(Plan milestone: PH-7.)*
- **T125.** **Pass freshness (A3-PF).** With the application bypassed (raw SQL), an entry recording and a buy's 0→1 send are each refused when: no pass is open; the recorded backend no longer holds the account's L0 (its connection terminated); `last_clean_pass_id ≠ current_pass_id`; `clean_read_at` is more than 60 seconds old by `clock_timestamp()`, including inside a transaction that began within the limit, and with the application clock skewed. Both pass in a live, clean pass within the limit. An owner API risk check outside a pass is not refused for these inputs alone, and lists them in `block_reasons`. Changing `max_clean_read_age` by any non-owner principal is refused and every change is audited. *(Plan milestone: PH-7.)*
- **T126.** **Staged row-18 recovery (A7).** A gate read failure mid-pass freezes the account. The first clean pass allows C, D and E and refuses A, B and G. A T51 disqualifier during the count resets the entry count, and re-freezes only if it is a freeze row. A second database failure re-freezes and restarts both stages. Entries resume only after 3 clean passes with the first and third ≥ 2 minutes apart. The alert stays visible throughout. **T51 as changed:** row 17 keeps full freeze until 3 passes; row 18 lifts in the two stages above. *(Plan milestone: PH-9.)*
- **T26-A13.** **T26 as made specific (A13).** Under a controlled clock with injected lookup failures, a paper order becomes `BLOCKED_OWNER` at exactly 5 minutes from its first unresolved moment (database time), not before; a successful lookup before then resolves it without escalation; in `BLOCKED_OWNER`, lookups and adoption continue and nothing is re-sent until the owner's re-authenticated retry; the value is read from the profile version, and changing it requires a new version; the legacy account is unaffected. *(Plan milestone: PH-10.)*
- **T87.** **Late fee** (A19, decided; run with a test adapter that reports fees late, since the paper venue never does). A fill adopted with `fee_status = pending` does not count in `attributable`, makes the instrument `unknown`, and blocks D on it (and entries); once the fee is final, attributable is the net and D sizes the stop on the net; a base-asset fee reduces the lot exactly; a fee correction that makes an existing stop larger than attributable is detected as a reservation inconsistency (row 15); every paper fill is recorded `final` and in the quote asset, and paper behaviour is unchanged from base. *(Plan milestone: PH-5, PH-6.)*
- **T88.** **Snapshot consistency** (A15, decided). Paper: another session commits a fill while reconciliation runs; the identity is exact against the snapshot, with no false freeze and no masked difference; a real discrepancy injected as a direct balance change is still detected; account B's `match()` never touches account A's orders. VO-4 conformance, with a fake adapter lacking `consistent_snapshot`: differing history reads leave the pass not clean with no freeze; 10 consecutive inconclusive passes raise `snapshot_inconclusive` (non-critical). *(Plan milestone: PH-4.)*
- **T93.** **Restore with `cid_epoch` rolled back** (A12, decided). A simulated point-in-time restore changes the timeline id and sets row 19; nothing is sent before the bump. The bump's epoch is generated by the database; only the owner can bump, with re-authentication and an audit record of old and new epochs. After the bump, the ids for every pre-restore (purpose, key) differ from their old ids. Within one epoch the same (purpose, key) gives the same id, including across a restart. A failover also requires re-confirmation. The legacy account's ids are unchanged. **T60 as adjusted:** the owner's bump gives ids distinct from all prior ones without relying on venue history. *(Plan milestone: PH-10.)*
- **T94.** **Notifier crash between send and record:** at most one duplicate per reminder. **Downtime catch-up** per A10 (decided): one catch-up per open episode, recomputed at restart, with the missed count and downtime window; the next reminder keeps its time (details and the remaining cases in T129). The schedule follows database time. *(Plan milestone: PH-12.)*
- **T113.** **New account inert until enabled (D-A13).** Raw SQL buys for the new account are refused until a re-authenticated enablement record exists. Enablement without re-authentication, or replayed, is refused. **Extended (A17-f, revision 1.31):** enablement is refused without an enrolled opening balance and an approved risk policy version for the new account. **Extended (watchdog, revision 1.34):** enablement is refused unless the watchdog URL is configured, a successful ping is recorded within the last 5 minutes, and the re-authenticated record carries your attestation that a test silence alert reached you. *(Plan milestone: PH-2.)*
- **T118.** **Paper-venue assumptions behind the A18 exclusion.** Placing an order twice with the same client order id yields one venue order; a different request under a used id is refused; a lookup straight after the place commits finds the order; a legacy stop re-sent after "not found" produces no duplicate venue order and no second fill. A guard against change, not a defect fix: it passes at base. *(Plan milestone: PH-10 (also run in PH-2 with T111).)*
- **T119.** **Accepted non-dust unprotectable holding (A11).** An exact-quantity acceptance below the step, minimum quantity or minimum notional is accepted and excluded from `unprotectable_instruments`; one for `stop_unrepresentable`, or for a quantity different from the current one, is refused; a fill or any quantity change voids it; a change to the instrument's step, minimum quantity or minimum notional voids it; a price move alone does not; a non-owner or un-re-authenticated acceptance is refused; status `accepted_unprotectable` shows the unprotected value; an acceptance racing a fill is refused or voided (extends T45 and T89). *(Plan milestone: PH-11.)*
- **T120.** **Honest coverage for unfillable triggered stops (A20).** On a `protective_halt` account: a stop filling in pieces whose remaining piece is below the minimum at the fill price is reported not covered from that pass, raises `position_uncovered` (reason `stop_unfillable`) and blocks entries; a small holding gapping through its stop is reported not covered, then covered again after the price recovers above the stop, and the episode needs restoration confirmation (A8); a remainder below the minimum at the approved stop price is unprotectable (A11 path); a `no_volume` bar records its reason and leaves coverage unchanged; the venue records the no-fill reason on every triggering bar; fills, prices and the fill model's outputs are unchanged from base; the legacy account's behaviour is unchanged (T111). *(Plan milestone: PH-5 (venue reason), PH-7 (coverage), PH-8 (episode reason).)*
- **T127.** **Unsent stops under Freeze (A14).** On the `protective_halt` account during a freeze: no venue call, and no order row changes for an unsent stop or an unsent OCO pair; the stop stays in `reserved` and out of `stop_covered`; an unsent entry is withdrawn locally with no venue call. After release: a stop that still fits D's rule is sent by C with its original client order id; one that no longer fits (a fill adopted during the freeze) is withdrawn locally and D records a new stop. The legacy account behaves as today. **T48 as changed:** under Freeze no venue call is made and no order is created; unsent stops are left as recorded; unsent entries are withdrawn locally. *(Plan milestone: PH-9.)*
- **T128.** **Reminder rule for every alert (A9).** Under a controlled clock: for each §9.1 trigger (uncovered, unprotectable, `protection_failed`, `OUTCOME_UNKNOWN`, any asset or account freeze, `stale_valuation`), the D9 schedule runs before acknowledgement and hourly after it while the condition lasts, and one recovered notice ends it. An outstanding R3 confirmation of restoration (A8) sends hourly non-critical reminders until the act is done, then stop. An A1-waived clean full exit sends none. These reminders do not change the status (§9.4) and do not interact with retries (T63). **T78 as extended:** R4's rule holds for all six triggers. *(Plan milestone: PH-12.)*
- **T129.** **Notifier downtime (A10).** After a simulated notifier outage spanning several reminder slots, while cycles keep running: each open episode gets exactly one catch-up with the missed count and the downtime window, and its quantities are recomputed at restart, not reused; the next reminder keeps its original time; episodes that opened and closed during the outage appear in one summary; collapsed slots are recorded as `missed`; `notifier_stale` appears once the heartbeat is more than 5 minutes old and clears after restart; the outage neither blocks nor permits trading. *(Plan milestone: PH-12.)*
- **T130.** **Dust provenance (A16).** Classified as dust: a base-fee remainder; a fill-rounding remainder. Not dust: a sub-step remainder from a cancelled, expired or rejected stop; a partial stop fill's remainder; an A20 unfillable piece; anything with a transfer or an adjustment cause; a mixed episode. Closing an episode resets its causes. With the application bypassed (raw SQL), `accepted_dust` is refused for a non-dust episode while `accepted_unprotectable` is allowed. Causes are append-only and written only by the trigger. *(Plan milestone: PH-8, PH-11.)*
- **T134.** **Participation cap per account (revision 1.32).** Two orders of the new account on one instrument fill at most 10% of a bar's volume combined, rounded down to the size step, the earlier order first; the second order's remainder records `no_volume`, which a stop reports per A20. Fills on the legacy account never reduce the new account's budget, nor the reverse. Re-running `match()` after a crash injected between fills gives the same fills. Legacy outputs are unchanged (T111). *(Plan milestone: PH-5.)*
- **T135.** **External watchdog heartbeat (revision 1.34).** The ping is sent after a completed pass only when the database is reachable and the notifier heartbeat is under 5 minutes old; it is not sent when the heartbeat is stale, the database is unreachable, the pass was skipped (L0 held elsewhere), or no URL is configured. The URL never appears in logs, errors or exceptions (secret scanning, as T64). A failed or timed-out ping changes nothing in trading or alerts and is logged by type only. The request has no body and carries no account data. *(Plan milestone: PH-12.)*
- **T136.** **Paper evidence after a restore (revision 1.35).** With an actual restore of a test database: a lost interval is recorded from the restored last-write heartbeat to detection, audited, covering both accounts; verdicts and reports whose window overlaps it carry the label; fills dated inside it are labelled re-simulated; promotion of an overlapping version is refused and of a non-overlapping one is allowed; v3's criterion values are identical to those computed without the labels; a declared restore records an interval the same way. *(Plan milestone: PH-10.)*
- **T137.** **PH-7 performance limits (measurement, revision 1.36).** A benchmark script under `scripts/` (not part of the default suite) builds a seeded fixture (both accounts; 50 instruments on the new account; 3 open orders per instrument; 10,000 historical fills) and reports p50/p95/p99 of the deferred trigger's commit-time overhead per transaction and of the cycle pass per account, plus `NOWAIT` refusals, with hardware, PostgreSQL version and seed. Fails if per-transaction p95 > 50 ms or p99 > 200 ms, if a cycle pass p99 > 10 s, or if a `NOWAIT` refusal is not resolved by the next pass. Run at PH-7 acceptance, in PH-13, and on the production host before enablement. *(Plan milestone: PH-7, PH-13.)*
- **T82.** **Partial entry fill.** A buy fills 40%, a stop is placed for the 40%, then the remaining 60% fills. Uncovered rises again, entries stay blocked, and an additional stop is placed. Σ stops ≤ attributable at every commit. *(Plan milestone: PH-6, PH-8.)*
- **T83.** **Stop partial fill (`conservative`).** The remaining stop quantity covers the remaining holding exactly. No extra stop. `uncovered = 0`. The fills are adopted with fees. *(Plan milestone: PH-6.)*
- **T84.** **The stop fills while its placement outcome is unknown.** It is found through `fills(cid)` / `order_history`. Nothing is re-sent, the position is closed, and the episode is resolved. *(Plan milestone: PH-10.)*
- **T86.** **Fee edge cases:** a negative fee (maker rebate); fees on each partial fill; the venue rounding fees; a base fee on the sell side; different fee assets across the partial fills of one order. The identity stays exact in all of them. *(Plan milestone: PH-5.)*
- **T89.** **Dust acceptance race.** An acceptance for quantity *q* races a fill that changes the dust. The acceptance is refused (compare-and-set on quantity and `coverage_epoch`) or voided. A stale quantity is never accepted. *(Plan milestone: PH-11.)*
- **T95.** **A Halt or Freeze engaged while an entry is in flight.** If the control commits first, the entry is refused at record and at send. If the entry's gate transaction commits first, the control waits. The audit shows the order. *(Plan milestone: PH-9.)*
- **T98.** **Per-migration tests:** upgrade → downgrade → upgrade gives an identical schema; data is preserved; append-only triggers refuse UPDATE and DELETE from the application role. *(Plan milestone: Every migration.)*
- **T99.** **Re-authentication replay.** A reused or expired re-authentication reference is refused for control releases, adjustments, dust acceptance and epoch bumps. *(Plan milestone: PH-4, PH-9, PH-10, PH-11.)*
- **T100.** **Accepted dust** sends no critical reminders, appears in the daily summary, and turns critical again the moment it is voided. *(Plan milestone: PH-11, PH-12.)*
- **T101.** **The pending-acknowledgement state (R3) survives a process restart and a database failover.** Entries stay blocked. *(Plan milestone: PH-8.)*
- **T102.** **Clock source.** Retries and reminders are scheduled on database time. Skew on the application host does not move them. *(Plan milestone: PH-8, PH-12.)*
- **T103.** **Account binding (D-A2, D-A3).** Every account-scoped row has a non-null, immutable `account_id`; UPDATE of it is refused. Raw SQL is refused for: a fill whose account differs from its order's; an order whose account differs from its version's bound account; rebinding a version without an approved TP record. Repeated for every new table in PH-4 to PH-11. *(Plan milestone: PH-2, then each milestone.)*
- **T104.** **Legacy entry pause (D-A4).** For the legacy account, raw SQL is refused for a buy insert, a submit 0→1 of a buy, and a re-send of a buy. A buy recorded before the pause is refused at send, including via `sync` after an interrupted send and after a "not found" lookup (the paths that bypass holds, G13). Legacy stops, exits, take profits and cancels are still accepted. **Shown failing at base** (no pause exists; the `sync` paths send a held version's buy). *(Plan milestone: PH-2.)*
- **T105.** **No increase in legacy exposure; drain, then declare (D-A5).** (1) A buy accepted by the venue before the pause is engaged fills or expires; its fill is labelled "pre-pause commitment"; no cancel is issued. (2) The pause cannot be declared in force while any legacy buy is open or of unknown outcome. (3) A property test over seeded random legacy event sequences (stop fills, exits, rejections, re-placements, crashes): per-instrument legacy holdings never increase after the in-force instant. Legacy allocation increases are refused. *(Plan milestone: PH-2.)*
- **T106.** **No transfer path (D-A6).** Architecture test: no SQL statement or function in the code base updates `account_id` or inserts into one account's rows from another account's rows. A database test: every account-moving attempt via raw SQL is refused. *(Plan milestone: PH-2.)*
- **T107.** **Venue isolation (D-A7).** Both accounts hold and trade the same instrument. Each account's `balances()`, `open_orders()`, `fills()` and `order_history()` contain only its own activity. One account's reconciliation is unaffected by the other's fills, rejections and failure injections. *(Plan milestone: PH-1 (interface), PH-2.)*
- **T108.** **Legacy never reported as protected (D-A10).** The status function, the API and the web return `legacy_managed` for every legacy position, in every legacy state (stopped, unstopped, stop rejected). No `protection_state`, episode or dust row can reference the legacy account (database CHECK). Web test: no "protected" or "covered" badge on a legacy position. *(Plan milestone: PH-2, PH-8, PH-12.)*
- **T109.** **Lock and cycle isolation (D-A8).** A legacy pass holding its lock does not delay the new account's protection step beyond one cycle, and vice versa. The global kill switch still freezes both. **Extended (A17 readings, revision 1.29):** one engagement, from the API and from the CLI, blocks entries and protective actions on both accounts; on the new account it behaves as matrix row 20; releasing it leaves an account-scope Freeze on the new account in force. *(Plan milestone: PH-2, PH-7, PH-9.)*
- **T110.** **Evidence and PnL segregation (D-A11, A17-c).** A query combining accounts is refused. Every report names the account and its accounting model. Paused legacy periods are labelled from the hold date. The hold criterion's text names the hold's source. **Regression:** on stored fixtures, every v3 criterion status and verdict is identical before and after the milestone (policy v3 unchanged). *(Plan milestone: PH-2.)*
- **T111.** **Legacy replay equivalence.** On stored legacy fixtures, the legacy account's outputs after the milestone equal those before it, except for the entry pause (A18 applies no fix to the legacy account). Extends T71. *(Plan milestone: PH-2, then each milestone.)*
- **T112.** **Per-account risk state and policy (D-A12, A17-d).** Every check reads the policy of the order's own account; a policy whose quote currency differs from its account's is refused. Allocation totals, daily loss and drawdown are computed from the account's own equity. One account's loss, open risk, exposure or position count never consumes the other's limit. The legacy account's policy version and its verdicts are unchanged. Raw SQL enabling the new account without an approved policy version is refused. *(Plan milestone: PH-2.)*
- **T114.** **Client order id namespacing (D-A14).** Ids generated for the two accounts never collide over seeded random sequences, including across restarts. The global venue uniqueness refuses an injected duplicate. *(Plan milestone: PH-2, PH-10.)*
- **T115.** **Holds kept until TP (A17-c a).** Raw SQL releasing a hold on a legacy-account version is refused while the pause is engaged, draining or in force, even with owner re-authentication. Holds on new-account versions are unaffected. While held, a legacy version's verdict is *not met*. *(Plan milestone: PH-2.)*
- **T116.** **No ageing while inert (A17-c c).** Raw SQL inserting a lifecycle transition into `paper_trading`, `eligible_for_review` or `approved_for_live` for a version bound to an inert account is refused. After enablement, the same transition is accepted, and `window_days` starts from it. *(Plan milestone: PH-2.)*
- **T117.** **No inheritance by a new version (A17-e).** After PH-2, binding any version to the legacy account is refused. Raw SQL linking a version bound to the new account to the legacy version's allocations, positions, orders or paper evidence is refused. A new version with a legacy parent starts at DRAFT, its evidence query returns only its own records, and its provenance still shows the parent link. An unchanged legacy specification published as a new strategy record starts at DRAFT with its `derived_from_version_id` set; no evidence, backtest, allocation or risk query returns the legacy version's records through that link; an UPDATE of `derived_from_version_id` or of the account binding column is refused by the immutability trigger (**failing at base** for the binding: the trigger does not list it). *(Plan milestone: PH-2.)*
- **T131.** **R13 per account (A17 reading, revision 1.29).** A new-account version's entry on an instrument the legacy account holds is accepted; a second new-account version's entry on an instrument another new-account version holds or is buying is refused, in the recording transaction and by the trigger (raw SQL, application gate bypassed); the trigger's query reads no legacy-account row. *(Plan milestone: PH-5.)*
- **T133.** **Opening-balance enrolment (A17-f, revision 1.31).** Enrolment of the new account is refused without re-authentication, in a currency other than the account's registry quote currency (USD) or its risk policy's, for the legacy account, or a second time; a successful one is audited and writes one ledger movement with source enrolment (never a transfer, D-A6). Before your action the new account has no balance: no constant, setting or migration supplies one. *(Plan milestone: PH-4.)*

---

## 14. Rule register

| Rule | Existing (`9bcdbe4`) | Proposed | Required DB invariant | Test |
|---|---|---|---|---|
| Asset identity (asset ledger) | None; per-instrument holdings comparison (N1) | Exact per-asset identity against venue `free + locked` (§3.2) | Ledger entries are append-only; each movement references its source (fill, fee, transfer, adjustment); balances are derived, never edited | T1, T2, T3a, T3b, T9 |
| Instrument attribution | Gross net fills per instrument | Net of base fees; never compared directly with venue balances | Fills reference exactly one order; orders reference a version; Σ instrument attribution + unmanaged + cash = asset ledger (deferred check) | T3a, T4, T7 |
| Strategy lots | Merged per-instrument position, stop re-measured from the latest buy (N3) | Lots per (version, instrument); one version per instrument, R13 (forbidden initially, per paper account; revisit by ADR) | Trigger refuses a buy insert on *i* by version v while another version has a lot ≠ 0 or a non-terminal buy on *i* (R13) | T6, T7 |
| Fees | Always deducted from quote cash (N2) | Applied to the reported fee asset; a third-asset fee (`fee_asset` neither base nor quote) freezes the affected scope (R16, `third_asset_fee`) | `fills.fee_asset` NOT NULL; ledger entry per fee | T1, T4, T5 |
| External activity | None (shows only as an unknown order) | Classified only by the owner; unmanaged never sold; on the `protective_halt` account, unmanaged stays frozen until transferred out or reclassified as platform capital (R15) | Unmanaged ledger rows need an owner principal and a re-auth reference | T3b, T8, T9 |
| Dust | Not modelled | Kept, reported, unprotectable; owner resolution | No delete or update of ledger or fill rows | T10, T45 |
| Three quantities | One `offered` sum, take profits included (F1.1) | `reserved` / `stop_covered` / `free` / `uncovered` | Sell guard: `reserved + q ≤ attributable`; Σ stops ≤ attributable; standalone take profits refused | T12–T17 |
| Take-profit cancel | No write-ahead; cancel assumed by `_clear_protection` | `cancel_requested` write-ahead; confirmed by lookup | `cancel_requested_at` set before a cancel; orders with it count in `reserved` | T23–T26, T58 |
| Partial OCO | Paper: first fill cancels the other; no re-measurement | Lookup of the other leg; immediate re-measurement and alert | Coverage trigger on order and fill changes | T18–T22 |
| Stop rounding | Floor (less protective, N4) | Ceil; refuse if unrepresentable; filters only up | Check: for a stop order, `stop_price` is a multiple of tick and ≥ P_raw recorded with it (store `stop_price_raw`) | T36–T40 |
| Entry block | Halting alerts only; no coverage; not atomic (N5) | DB-maintained `entry_blocked`; checked at risk approval under L2 `FOR SHARE`, at entry recording under L2 `FOR UPDATE`, and at entry send under L2 `FOR UPDATE` where its write fires the coverage trigger, otherwise `FOR SHARE` (A4) | Trigger refuses buy insert and buy submit 0→1 while `entry_blocked` | T27–T30, T34, T41, T97, T122, T124, T125 |
| Concurrency | Per-transaction advisory locks; overlapping cycles possible (N7) | L0 cycle lock and the L0–L5 lock order | Constraint trigger keeps `protection_state` exact at commit | T31–T33, T96, T123 |
| Halt and freeze | One switch, global freeze | Two controls; account, asset and instrument scopes; matrix §5 | Control events append-only; trigger derives `entry_blocked` and the freeze flags | T47–T50, T53, T95, T109, T127 |
| Clean-pass recovery | None | 3 passes over ≥ 2 minutes; skew parameter validated | Pass records append-only, with each check's result | T51, T52 |
| Rejection and retry | All rejections wait for the owner | Classified state machine with a strict limit | `protection_episodes` state transitions by trigger-checked allowed pairs only | T54, T55 |
| Unknown outcomes | Write-ahead send; immediate re-send on "not found" (N6) | Re-send only with verified permanent deduplication and the settle rule | No new order for an instrument while an order of it is `sending`, `unknown` or `cancel_requested` (except lookups) | T56–T61 |
| Database restore | Not handled | `cid_epoch` in client order ids; freeze until re-confirmed | Client order id uniqueness across epochs; row-19 freeze flag set until owner re-confirmation | T60 |
| Unprotectable | Not modelled | Blocks entries; visible; critical; no automation | `unprotectable_instruments > 0` implies `entry_blocked` | T45 |
| Notifications | Once per alert per channel | D9 schedule, independent of retries | Delivery rows per (alert, reminder, channel); unique | T62–T66 |
| Status | Stops-only coverage; `unverified` until acknowledged (F3.3) | Venue truth per pass; `recovered` flag | – (derived; no stored status) | T65 |
| Emergency policy | None | Notification-only, versioned, owner-only | Policy versions append-only; action enum has no order actions | T67, T68 |
| Paper profiles | One behaviour (`legacy_paper`) | `conservative` default; `atomic_oco` research; `legacy` replay | `venue_profile` NOT NULL on paper orders, fills and evidence; evidence queries constrained to one profile | T69–T72 |
| No AI path; live disabled | Existing tests | Unchanged | Existing | T73, T74 |

---

## 15. Remaining decisions

### 15.1 The owner's decisions (rev 3.2; these supersede Claude's rev 3.1 decisions)

| # | Decision | Recorded effect |
|---|---|---|
| R1 | `conservative` default; `legacy_paper` replay only; `atomic_oco` explicit research profile; no pooling | §11 |
| R1a | **Freeze migration** of existing paper versions until a controlled transition plan is approved | Running versions keep their current profile. No switch without an approved transition record (T81). The transition plan is a future deliverable. |
| R2 | 8 attempts, then `BLOCKED_OWNER` | §8.2, T77 |
| R3 | **Owner acknowledgement required after protection is restored** | Applies to every episode that raised `position_uncovered` (interpretation flagged below), T76. **Amended (A8, owner decision 2026-12-20):** two acts: *acknowledge the alert* (any time; R4 cadence; lifts nothing) and *confirm restoration* (re-authenticated, tied to one episode, refused by the database unless the episode is restored and the confirmation postdates `restored_at`); only the confirmation satisfies R3. Zero-position endings: a normal stop fill raises no episode; an episode ended by D's replacement stop filling needs confirmation; a clean full exit unit is waived (A1, §5 note ³); any other exit needs confirmation. T90–T92 |
| R4 | Reminders continue **hourly** while uncovered, even after acknowledgement | §9.2, T78 |
| R5 | Alert at the end of the protection pass if still uncovered; entry block immediate | §7.2, T43 |
| R6 | The stricter interpretation of independence | §2.3, T49 |
| R7 | 3 clean passes over ≥ 2 minutes; adapter-validated skew | §2.4 |
| R7a | Set per selected venue after validation | Paper: 0. Other adapters cannot start until set. |
| R8 | Warn in paper; require verified delivery before live execution | §9.5. Claude's 3.1 additions (a 24-hour window, a halt on delivery failure) are **not adopted**; they are listed in §15.3. |
| R9 | **Emergency policy disabled** until separately configured and approved | §10, T78; email recorded as the intended second channel |
| R10 | Exact asset accounting | §3 |
| R11 | **Freeze and migrate with explicit sign-off** | Open positions and pairs are not migrated automatically. Each migration needs your sign-off under the transition plan (T81). |
| R12 | **Retain** the legacy alert temporarily, **without authority** over trading decisions | T80 |
| R13 | Forbid multiple strategy versions on one instrument **initially** | §5 row 22, T6. Revisit by ADR. **Per paper account** (A17 reading confirmed 2026-12-20, §2A.5; T131): the trigger works on (account, instrument) and never reads a legacy row. |
| R14 | FX-1 required before live execution | §12 |
| R15 | Dedicated trading account or sub-account | §3.5 |
| R16 | Quote or base fees initially; an unexpected third-asset fee freezes the **affected accounting scope** | §3.6, T79 |
| R17 | Venue-specific; validated before enabling automatic resubmission | §8.4. Paper: a 5-minute window declared by the paper profile (A13, owner decision 2026-12-20). |
| R18 | Keep exact accounting; an explicit owner-controlled resolution that never silently discards balances | §7.4 (convert or sell, accept the exact residue, hold), T75 |
| R19 | Full exchange reconciliation and owner re-confirmation before the restore freeze is released | §8.5, T60 |

### 15.2 Interpretations (confirmed by the owner, 2026-12-18)

| # | Your words | How the design reads them | Why |
|---|---|---|---|
| I1 (R3) | "Require owner acknowledgement after protection is restored" | Applies to every episode that raised a `position_uncovered` alert. A fill whose stop is confirmed within the same pass never lost protection and raised no alert (R5), so it needs no acknowledgement. Amended by A1 (owner decision 2026-12-20): a clean full exit unit's own episode is waived (§5 note ³); by A8: only a confirmation of restoration satisfies R3. | Read literally for every buy fill, every entry would stop trading until you acknowledged it |
| I2 (R9) | "Keep disabled until separately configured and approved" | It supersedes the rev 3.1 email escalation after 30 minutes. Email stays recorded as the intended channel for a future approved version. | Your two answers pointed in different directions; the later one, the stricter, is applied |
| I3 (R18) | "Design an explicit owner-controlled resolution" | It replaces the capped exemption you chose in rev 3.1. Acceptance is per exact quantity and is voided by any change. | The later answer, which is stricter, is applied |

### 15.3 Still open (future deliverables, not defaults)

| # | Item | Until then |
|---|---|---|
| T-plan | The controlled transition plan for R1a and R11 | No migration |
| R8-live | Live notification details: the verification window; behaviour on persistent delivery failure | Live is unreachable (`LIVE_TRADING_SUPPORTED = False`) |
| R9-v1 | Emergency policy version 1 (triggers, thresholds, email configuration) | Disabled |
| FX-1 | Safe exits with working stops | Required before live |
| Venue | R7a and R17 values for the chosen venue | Venue adapter cannot start |
| VO-1 to VO-4 | Venue-onboarding tracks deferred by A6 (protection during an unresolved buy), A20 (minimum-notional realism for triggered stops), A19 (stop sizing while a fee is pending) and A15 (reconciliation reads without a consistent snapshot) | Paper keeps the decided rules; a real venue cannot be enabled until each track is designed and approved |
| Enablement values | Entered by the owner when the `protective_halt` account is enabled (§2A): the opening balance (A17-f; quote currency USD), the risk-policy values, and the external watchdog's provider, channel and grace period | The account stays inert (D-A13) |
| Policy v4 | Paper evidence policy v4, needed only if a database restore ever overlaps a paper window (§8.5, plan rev 1.35) | Promotion is refused for the overlapping versions |

**Still owner-only and outside this design:** the M9 exchange choice (D1b), the M9 venue profile, all risk limits, any future emergency order action, FX-1's approval, and live activation.

---

## 16. Unresolved risks and assumptions

| # | Risk or assumption | Effect / mitigation |
|---|---|---|
| U1 | **Exchange events between the last read and an entry send** cannot be prevented in the database (§4.5) | At most the entries of one pass phase. Detected on the next read, which then blocks entries. |
| U2 | **Venue semantics are unverified.** No exchange is chosen; every capability value for M9 is unknown. | `conservative` defaults; M9 profile built and confirmed in a test environment before use |
| U3 | **Paper fidelity.** Profiles model behaviours, not any real venue's matching, latency or rejection codes. | Evidence is labelled per profile; `atomic_oco` explicitly represents no exchange |
| U4 | **Dust from base-asset fees can block entries after many buys**, until you resolve each new residue (convert, sell or accept). | Accepted for safety (R18). Mitigation options for later: a venue or settings that charge buy fees in the quote asset; periodic dust conversion. |
| U5 | **The existing exit path (G) loses protection during each exit** (cancel, then sell) | Until FX-1; see R14 |
| U6 | **Owner unavailability.** Entries stay blocked and positions may stay unprotected indefinitely when owner action is needed. No automation is permitted to resolve it. | By design; escalation per §9; the emergency policy is notification only |
| U7 | **The independence test rarely passes** when instruments share a quote asset, so most instrument problems become account freezes | Intended fail-closed outcome; reduces the value of D2 in practice |
| U8 | **Lock contention.** The `protection_state` row serialises coverage writers and entry gates per account. | Acceptable at one cycle a minute; measure under T32 and T33 |
| U9 | **The deferred trigger adds commit-time work** and complexity in the database | Must be benchmarked; the alternative (application-maintained) is weaker |
| U10 | **The restore detection heuristic** may miss a restore with no venue activity since the backup point | That case is harmless: nothing is missing. `cid_epoch` is still bumped if the operator declares it. A12 (owner decision 2026-12-20) adds the database timeline id and a random epoch mixed into the id hash (§8.5). |
| U11 | **Notification channel dependency.** A single channel (Telegram) is a single point of failure. | R8 and R9 (secondary channel). The external dead-man's-switch watchdog (§9, plan rev 1.34) is required for enablement and alerts on silence, but it is still one more outside service. |
| U12 | **Statements about existing behaviour come from reading code at `9bcdbe4`.** In PH-0 (2026-12-21), N1–N8 were reproduced by scratch tests against the paper venue: N1, N2 (latent: the paper path cannot produce a non-quote fee), N4–N8 reproduced; N3 partly (the merge happens in accounting, but today's duplicate-entry check stops it reaching the pipeline; accepted as latent by the owner on 2026-12-23, plan rev 1.38, on condition that the check is not relaxed, including on the legacy account after PH-5). N5 was worse than described: a kill switch engaged between `_send`'s gate and `place` did not stop a paper order. | The tests marked "fails at `9bcdbe4`" must still be shown failing first (plan rev 1.30) |
| U13 | **Fresh-context review.** Two fresh reviewers covered revision 3.4 in PH-0: no high-severity finding, 5 medium and 7 low, all fixed. | The fixes were checked by their author only, not re-reviewed; T1–T26 were not compared one by one with the plan |
| U14 | **Ledger and migration effort is large.** It touches accounting, the risk gateway, the reconciler, the executor, the paper venue, the evidence service and the database. | Must be split into milestones with separate approvals |
| U15 | **Venue transfer history may be unavailable or delayed** (`transfers_readable = no`) | Every deposit or withdrawal then causes a freeze until you record it. Intended. |
| U16 | **Acknowledgement load (R3).** Every episode that raised `position_uncovered`, including every normal exit until FX-1 (R14), keeps entries blocked until you confirm restoration (A8). Relaxed only by the A1 waiver for clean full exit units (§5 note ³; A8, owner decision 2026-12-20). | Accepted; it compounds U6 (owner unavailability). Accepted cost of the waiver: no forced owner review of each clean exit; a defect that wrongly meets all five conditions is caught only by the database checks and tests. |

---

Approval of this revision (2026-12-23) authorises no implementation: PH-1 needs the owner's separate authorisation. M9 and Option B stay untouched, and `LIVE_TRADING_SUPPORTED = False`.
