# M9 readiness review (draft for the owner)

Status: **not ready.** Prepared 2026-12-12, after M8. This is the "separate readiness review"
that the blueprint (§12, Milestone 9) and the plan (§2, M9) require before any live work
starts. It checks each requirement against what is built and tested today. It decides
nothing: the owner's decisions are listed as such, and live trading stays impossible in
this build (`LIVE_TRADING_SUPPORTED = False`, ADR 0002).

Legend: ✅ met and tested · 🟡 partly met · ❌ not built · 👤 owner decision.

## 1. Preconditions (plan §2, M9)

| Item | Status | Evidence or gap |
|---|---|---|
| D1b trading venue | 👤 open | Owner's jurisdiction is Nigeria. Venue and product eligibility, API terms and testnet availability must be confirmed for the chosen venue; nothing is assumed |
| D6 risk limits and capital | 👤 open | The risk gateway refuses to start without an owner-published policy (ADR 0009 §1) |
| D9 live approval mode | ✅ decided | `live_assisted` only: every order human-approved (ADR 0003) |
| M0–M8 signed off | 👤 open | M5, M6 and M8 sign-offs are outstanding. The M6 corrective items (reservation lifecycle, concurrency tests; ADR 0009 §8) and the M8 corrective items (evidence v3, valuation age, version sizing; ADR 0011 §9b, ADR 0009 §5b) are done, as are per-version open-risk and exposure limits (pre-M9 fix 1, ADR 0009 §5c) and fail-closed monitoring on stale prices (pre-M9 fix 2, ADR 0011 §5a), with protective actions still permitted during a stale-price halt (ADR 0010 §10a) |

## 2. Blueprint Milestone 9 requirements

| Requirement | Status | Evidence or gap |
|---|---|---|
| Exchange and jurisdictional eligibility confirmed | 👤 | Depends on D1b |
| Trading-only key, withdrawal disabled, IP restricted | ❌ | No exchange key settings or SDK exist (ADR 0002 §5). M9 must add: keys only in the execution worker (A3, built in M7), a startup check that refuses a key with withdrawal permission where the venue reports it, and IP restriction set at the venue |
| Human approval for each initial live strategy | ✅ | Approval is owner-only and re-authenticated; review, approval and every move into LIVE need paper evidence, judged afresh under the current policy, with the policy version and every criterion's status audited (ADR 0011 §9 to §9b). Going live is still refused by `LIVE_TRADING_SUPPORTED`; M9 must keep the re-check |
| Very small, explicitly capped capital | 👤 | Caps come from the D6 policy. Paper versions already size within an owner-set allocation (ADR 0009 §5a, paper only). M9 must add a live-account allocation cap that sizing cannot exceed |
| Independent monitoring | 🟡 | Monitor, holds, drift and alerts work for paper versions (ADR 0011), and stale prices fail closed (§5a). Live states are not yet monitored (ADR 0011 §2, "pause it (M9)") |
| Tested kill switch | 🟡 | Append-only, DB-backed, fails closed, checked before every order, with CLI and SQL routes ([runbook](runbooks/kill-switch.md)). The exchange-side backstop (revoke key) cannot be tested until a venue exists |
| Incident runbook | 🟡 | [Written](runbooks/incident-response.md) for the paper platform; its **Live (M9)** steps need the venue |
| Reconciliation runbook | 🟡 | [Written](runbooks/reconciliation.md) for each finding kind; venue console paths, trade-history export and a testnet drill need the venue |

Acceptance criteria:

| Criterion | Status | Evidence or gap |
|---|---|---|
| All previous milestone gates pass | 🟡 | CI green on every M8 commit; sign-offs outstanding |
| Live flag protected by server-side policy and explicit operator activation | ❌ | ADR 0002 specifies the multi-condition gate (constant, owner activation record with re-auth, live-scoped account, `APPROVED_FOR_LIVE`/`LIVE` state, passing risk check). Only the constant exists |
| No withdrawal permissions | ❌ | See key handling above |
| Order, fill, balance, position reconciliation | 🟡 | Built against the paper venue; needs a live adapter |
| Emergency stop and recovery tested | 🟡 | Kill switch and holds tested in code; a recorded drill against a venue testnet is needed |

## 3. Validation and live-readiness policy (blueprint §13)

| Item | Status | Evidence or gap |
|---|---|---|
| Enough independent trades | ✅ | Minimum trade counts per segment (validation policy v1, ADR 0007) |
| Positive net expectancy under conservative costs | ✅ | Costs stated per run; conservative fill model (A9) |
| Drawdown within declared limits | ✅ | Each strategy declares a maximum drawdown (spec v2, owner-only), at or below the platform ceiling in monitoring policy contract 3. Paper evidence v2 compares the version's paper NAV drawdown with it (ADR 0011 §9a). The 35% backtest threshold stays a separate research gate |
| Several chronological periods or regimes | 🟡 | Anchored walk-forward folds with a profitable-fold fraction. No explicit regime labelling |
| Walk-forward and out-of-sample evidence | ✅ | Lifecycle requires both |
| Parameter sensitivity | ✅ | Profitable-grid fraction in sample |
| Paper-forward results over a meaningful period | 🟡 | Paper evidence policy v3 (ADR 0011 §9b): 56 days, 30 closed trades, positive net after fees from current marks, allocated-capital NAV drawdown within the declared limit, modelled costs at most 1.5× the backtest model, no hold or halting alert. Execution shortfall is **unmeasured** in paper and never counts as met, so no version can pass until observed fills exist or the owner redefines D7 (ADR 0003 D7 note). Spot, long only |
| Correct execution and reconciliation, no unresolved critical defects | 🟡 | Paper reconciliation raises alerts, and an open halting alert blocks review (slice G). Live reconciliation needs a venue |
| No dependency on unrealistic fills | ✅ | No fills at touch without trade-through (A9) |
| Capacity and liquidity | 🟡 | Measured: every backtest reports each fill's share of its bar's volume (ADR 0007 §3, engine 3). Still needed: a participation limit in the risk policy (owner number, D6) and its pre-trade check |
| Thresholds declared before the evaluation window | ✅ | Policies are versioned and every result names the version it was judged by |

## 3a. Other gaps found while writing the runbooks

| Gap | Why it matters |
|---|---|
| ~~No password-change route for the owner~~ | ✅ Closed: `POST /auth/password` (re-authenticates, ends other sessions; ADR 0005), and the web Account page |

## 4. What happens next

1. ✅ **M8 slice G (technical, no live path):** a versioned paper-evidence policy, and
   approval with re-authentication, so a version can be reviewed (ADR 0011 §9).
   ✅ **Paper evidence v2:** allocations, declared drawdown limits under a platform
   ceiling, NAV drawdown, execution shortfall and promotion pinning, re-checked at approval
   (ADR 0011 §9a). M9 adds the same re-check before LIVE.
2. **Owner:** decide D1b and D6, and sign off M5, M6 and M8.
3. **M9 itself, once 2 is done:** venue adapter in the execution worker, key handling with
   a withdrawal-permission refusal, the ADR 0002 multi-condition gate, live monitoring,
   capacity check, incident and reconciliation runbooks, and a recorded testnet drill.
   Flipping `LIVE_TRADING_SUPPORTED` is the last reviewed change of M9, not the first.
