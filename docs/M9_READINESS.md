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
| M0–M8 signed off | 👤 open | M5, M6 and M8 sign-offs are outstanding |

## 2. Blueprint Milestone 9 requirements

| Requirement | Status | Evidence or gap |
|---|---|---|
| Exchange and jurisdictional eligibility confirmed | 👤 | Depends on D1b |
| Trading-only key, withdrawal disabled, IP restricted | ❌ | No exchange key settings or SDK exist (ADR 0002 §5). M9 must add: keys only in the execution worker (A3, built in M7), a startup check that refuses a key with withdrawal permission where the venue reports it, and IP restriction set at the venue |
| Human approval for each initial live strategy | 🟡 | The lifecycle makes approval owner-only, with re-authentication required (ADR 0006 §5). **Gap: nothing can yet satisfy `paper_evidence` or owner re-authentication, so no version can reach `ELIGIBLE_FOR_REVIEW`.** ADR 0006 assigned these to M7 and M8; they were not wired. Closed by M8 slice G |
| Very small, explicitly capped capital | 👤 | Caps come from the D6 policy. M9 must add a live-account allocation cap that sizing cannot exceed |
| Independent monitoring | 🟡 | Monitor, holds, drift and alerts work for paper versions (ADR 0011). Live states are not yet monitored (ADR 0011 §2, "pause it (M9)") |
| Tested kill switch | 🟡 | Append-only, DB-backed, fails closed, checked before every order, with CLI and SQL routes ([runbook](runbooks/kill-switch.md)). The exchange-side backstop (revoke key) cannot be tested until a venue exists |
| Incident runbook | ❌ | Not written. Runbooks exist for kill switch, backup/restore and market data |
| Reconciliation runbook | ❌ | Paper reconciliation is built and tested (ADR 0010 §11); a runbook for acting on its findings against a real venue is not written |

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
| Drawdown within declared limits | ✅ | Research ceiling in the validation policy; trading limits are the owner's (D6) |
| Several chronological periods or regimes | 🟡 | Anchored walk-forward folds with a profitable-fold fraction. No explicit regime labelling |
| Walk-forward and out-of-sample evidence | ✅ | Lifecycle requires both |
| Parameter sensitivity | ✅ | Profitable-grid fraction in sample |
| Paper-forward results over a meaningful period | ❌ → slice G | Paper health and drift exist (ADR 0011); no policy turns them into evidence yet |
| Correct execution and reconciliation, no unresolved critical defects | 🟡 | Paper reconciliation raises alerts; slice G makes an open halting alert block review |
| No dependency on unrealistic fills | ✅ | No fills at touch without trade-through (A9) |
| Capacity and liquidity | ❌ | Not measured. Needs order size against traded volume per bar before live |
| Thresholds declared before the evaluation window | ✅ | Policies are versioned and every result names the version it was judged by |

## 4. What happens next

1. **M8 slice G (technical, no live path):** a versioned paper-evidence policy, and approval
   with re-authentication, so a version can be reviewed. This is what ADR 0006 deferred.
2. **Owner:** decide D1b and D6, and sign off M5, M6 and M8.
3. **M9 itself, once 2 is done:** venue adapter in the execution worker, key handling with
   a withdrawal-permission refusal, the ADR 0002 multi-condition gate, live monitoring,
   capacity check, incident and reconciliation runbooks, and a recorded testnet drill.
   Flipping `LIVE_TRADING_SUPPORTED` is the last reviewed change of M9, not the first.
