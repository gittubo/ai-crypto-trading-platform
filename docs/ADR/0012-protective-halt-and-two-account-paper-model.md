# ADR 0012: Protective halt and the two-account paper model

- Status: Proposed (drafted in PH-0). Not accepted. The owner approved design revision 3.4 on 2026-12-23;
  accepting this ADR is a separate decision.
- Date: 2026-12-21
- Context: Design revision 3.4 (protective-halt design review, §1) found eight defects in
  existing behaviour at commit `9bcdbe4`. They come from reading the code; in PH-0 they were
  reproduced by scratch tests against the paper venue, N3 only partly (design §16, U12).
  - **N1.** Holdings are compared per instrument symbol, not per asset, so two instruments
    sharing an asset, or non-platform holdings, cannot be represented.
  - **N2.** Fees are always taken from quote cash and held quantity is the gross fill, so a
    base-asset fee could make a stop exceed the real balance (latent on the paper path).
  - **N3.** Positions are one per instrument, so fills from different strategy versions merge
    and "the approved instruction's stop" becomes ambiguous.
  - **N4.** Sell stops are rounded down, the less protective side.
  - **N5.** The entry gate is not atomic with the writes it protects, and the risk gateway
    checks the kill switch but not halting alerts.
  - **N6.** After a timeout or restart, a "not found" lookup re-sends at once with the same
    client order id, which is safe only under venue guarantees nobody declared or checked.
  - **N7.** Execution cycles can overlap; existing advisory locks protect single writes, not
    a whole pass.
  - **N8.** Revision 2's action F could never sell anything without touching the stop's
    reservation.

  This record summarises the decisions; the design revision is authoritative and every
  section reference below points into it. Nothing here is implemented.

## Summary

| # | Decision | Design |
|---|---|---|
| 1 | Exchange truth **per asset**, in three layers: asset ledger, instrument attribution, strategy lots | §2.1, §2.2, §3.1 |
| 2 | **Halt** blocks entries; **freeze** blocks all automated order writes. Account, asset and instrument scopes; one action matrix. Protective actions continue under halt | §2.3, §5 |
| 3 | **Halt Trading** and **Freeze Execution**: owner only, audited; engage without re-authentication, release with it | §2.3, §2A.5, §5 rows 7 and 20 |
| 4 | One database entry gate, `entry_gate`, under the global lock order L0–L5 with L1k | §4.1–§4.3 |
| 5 | Pass freshness: entries need a live, clean pass read within `max_clean_read_age` (60 seconds) | §4.2, §4.3 |
| 6 | Protective stop prices round **up** (toward protection) on the new account | §6, §2A.6 |
| 7 | Unknown outcomes are resolved by reads only; no immediate same-id re-send without a verified venue capability | §8.4, §2.1 |
| 8 | Notification escalation with independent retries; an external watchdog is required for enablement | §9, §0 D9 |
| 9 | Two paper accounts: legacy paused and not certified; new `protective_halt` account created inert | §2A |
| 10 | Out of scope: FX-1, VO-1 to VO-4, live trading. `LIVE_TRADING_SUPPORTED = False` unchanged | §12, §15.3 |

## 1. Exchange truth per asset

**Decision:** Adapters read balances per **asset** (`free` and `locked`), open orders, fills
with fee amount and fee asset, transfers, server time and venue status, and declare versioned
capabilities whose unknown values default to the conservative one. Accounting has three layers:
the **asset ledger** (per venue account and asset; the only layer compared with venue
balances), **instrument attribution** (net of base-asset fees; must sum into the asset
ledger) and **strategy lots** (per strategy version and instrument; must sum exactly into
attribution). Placement requires observed total and locked amounts to equal the expected ones
for both base and quote assets; `attributable(i)` is never compared with a venue balance.

**Why:** N1, N2 and N3. Capabilities choose the method; observed truth decides whether to write.

**Consequences:** A difference between declared model and observed truth is classified under
§5 and fails closed. Accounting is exact; no tolerance may conceal a difference (R10).

## 2. Halt versus freeze, and the action matrix

**Decision:** **Halt** blocks entries (A) while protective actions C (send a recorded stop),
D (record and send a new stop for `min(uncovered, free)`) and E (cancel our own take profit to
make room) continue. **Freeze** stops all automated order writes; reads continue. The effective
mode is the strictest of account, asset and instrument, freeze over halt over normal. An
instrument freezes alone only when the independence test passes; otherwise the account
freezes. Action F is removed; G is the unchanged existing exit path, permitted only in row 1
(with the audited exit unit of note ³ on the new account in paper).

**Why:** D2, D3, D12 and N8. Under a genuine freeze no venue call is made and no order is created.

**Consequences:** Only rows 6, 17, 18 and 22 recover automatically; every recovery is
audited. Instruments sharing a quote asset rarely pass the independence test (U7).

## 3. Manual controls

**Decision:** Owner-only controls, from an authenticated owner session or the host CLI,
audited and append-only. **Halt Trading** is an account halt (row 7). **Freeze Execution** is
the global kill switch (row 20 on the new account; unchanged behaviour on the legacy account):
while engaged it blocks entries and protective actions in both paper accounts, leaving
positions open. **Engaging either needs no re-authentication; releasing either needs it**
(owner decision 2026-12-21, plan rev 1.37; Freeze Execution per plan rev 1.29). Releasing the
kill switch does not release an account-scope Halt or Freeze on the new account. The
account-scope Freeze on the new account follows the same rule: no re-authentication to engage,
re-authentication to release (owner decision 2026-12-23, plan rev 1.39).

**Why:** Stopping must be fast; resuming must be deliberate.

## 4. One database entry gate and the lock order

**Decision:** `entry_gate(account, version, instrument)` is the single gate. The buy-insert
trigger, the submit 0→1 trigger, risk approval and the status display all call it. Its
account-wide inputs are stored in the `protection_state` row, which a deferred constraint
trigger maintains from committed rows. Every transaction takes locks in one global order:
L0 cycle lock (per account, whole pass), L1 `risk_checks`, L1k `kill_switch`, L2
`protection_state`, L3 `orders_sell`, L4 `paper_account` / ledger, L5 individual rows. L2 is
taken first by the database (`ph_lock_l2`), and no buy may follow a gate-input change in the
same transaction (A4, A5).

**Why:** N5 and N7. The gate check and the protected write become atomic; L0 prevents overlapping passes.

**Consequences:** Entries on one account serialise on L2 (U8); the deferred trigger adds
commit-time work (U9). Raw SQL with database privileges can bypass lock-order discipline,
but not the exactness of `protection_state`.

## 5. Pass freshness

**Decision:** Entry recording and the 0→1 send require an open pass whose recorded backend
holds the account's L0, `last_clean_pass_id = current_pass_id`, and a clean read no older than
`max_clean_read_age`, **60 seconds** (one cycle period), held in an owner-only audited setting
that agents cannot change (A3-PF). Risk approval and the status display list these inputs but
do not fail on them.

**Why:** A dead worker loses its lock, so the gate fails at once instead of trusting an old read.

## 6. Protective stop rounding

**Decision:** On `protective_halt` accounts the sell stop price is rounded **up** to the venue
tick, so the realised stop distance never exceeds the approved one. If the rounded price
reaches the entry average, the stop is not placed and no different price is invented. The
legacy account is excluded (A18).

**Why:** N4.

## 7. Unknown outcomes

**Decision:** `sending` and `cancel_requested` are persisted before any network call; a
timeout or error becomes `unknown`. On every start and after any database recovery these
orders are resolved by reads only (fills, lookup including closed orders, then order history).
"Not found" is not proof of absence: an automatic re-send with the same client order id is
allowed only when the venue capabilities, including `cid_dedupe = permanent` verified at
onboarding, and the other §8.4 conditions hold. Paper uses a 5-minute confirmation window
(A13). The legacy account is excluded (A18).

**Why:** N6.

## 8. Notification escalation and the external watchdog

**Decision:** Six triggers (`position_uncovered`, unprotectable, `protection_failed`,
`OUTCOME_UNKNOWN`, any asset or account freeze, `stale_valuation`) notify at once, then
+5, +15 and +60 minutes, then hourly while the condition lasts; acknowledgement never
silences them (D9, R4, A9). Retries run independently (1, 2, 5, 10 and 30 minutes, then every
30 minutes, with a strict limit and a fresh venue check). An **external dead-man's-switch
watchdog** is required before the new account is enabled: after each completed pass the
execution process sends one outbound request only if the database is reachable, the notifier
heartbeat is under 5 minutes old and the pass completed under its L0 (plan rev 1.34). Live
execution needs a verified notification channel (D10).

**Why:** A single channel is a single point of failure (U11); silence must itself alert.

## 9. The two-account paper model

**Decision:** A17 (owner, 2026-12-19; sub-decisions A17-a to A17-g decided 2026-12-20).
- The **legacy** account's new entries are **paused** (drain, then declare; enforced by the
  database from PH-2). Its positions and working orders stay under legacy management. They
  are **not certified** and are reported as "legacy-managed: not covered by protective halt".
- A new **`protective_halt`** account is independently accounted. It is **created inert**:
  its entries are refused by the database until a re-authenticated owner enablement record
  exists, which happens only after PH-13's paper-only acceptance (A17-g).
- At enablement the owner enters the **opening balance in USD** (A17-f), together with the
  account's own **risk policy** version (A17-d). No default or fallback balance exists in code.
- Nothing migrates between accounts; any migration needs a separately approved transition plan.

**Why:** The new model cannot certify legacy positions, and the two accounting models must not mix.

**Consequences:** No new entries happen anywhere until enablement (accepted evidence gap). No
limit aggregates across the accounts; the global kill switch is the single control covering both.

## 10. Out of scope

- **FX-1** (safe exits with working stops): required before anything live (R14).
- **VO-1 to VO-4** (venue-onboarding tracks deferred by A6, A20, A19 and A15): a real venue
  cannot be enabled until each is designed and approved.
- **Live trading.** `LIVE_TRADING_SUPPORTED = False` is unchanged. The M9 exchange choice,
  all risk limits and live activation remain the owner's.

## Consequences and risks

From design §16:
- **U1.** Exchange events between the last read and an entry send cannot be prevented in the database.
- **U2, U3.** Venue semantics are unverified; paper profiles model behaviours, not a real venue.
- **U4.** Dust from base-asset fees can block entries until the owner resolves each residue (R18).
- **U5.** The existing exit path loses protection during each exit until FX-1.
- **U6, U16.** Owner unavailability and acknowledgement load can keep entries blocked indefinitely; no automation may resolve it.
- **U7.** The independence test rarely passes, so most instrument problems become account freezes.
- **U8, U9.** Lock contention on `protection_state` and commit-time trigger work must be measured.
- **U11.** Notification dependency; the watchdog is one more outside service.
- **U12.** N1–N8 reproduced in PH-0 (N3 partly; N5 worse than described); tests marked "fails at `9bcdbe4`" must still be shown failing first.
- **U14.** The ledger and migration effort is large and must be split into separately approved milestones.
