# ADR 0006: Milestone 3: strategy specification and registry

- Status: Accepted (sections 1–3 implemented; 4–6 planned for M3 slices C–F)
- Date: 2026-12-10
- Context: M3 gives strategies a precise, machine-checkable form before any backtest (M4)
  or trade intent (M5) exists. CLAUDE.md requires deterministic strategy definitions,
  immutable published versions, explicit audited lifecycle transitions, and that neither
  an agent nor the quant pipeline can promote a strategy to live.

## 1. A closed rule language, not free text (implemented)

A strategy is a `StrategySpec` (`services/api/app/strategies/spec.py`). Its rules are
expression trees over a fixed vocabulary:

- **Series:** `price` (open, high, low, close, volume), `const`, `lag`, `sma`, `ema`,
  `rsi`, `atr`, `highest`, `lowest`, and `add`/`sub`/`mul`/`div`.
- **Conditions:** `gt`, `ge`, `lt`, `le`, `crosses_above`, `crosses_below`, `all`, `any`,
  `not`.

The choices behind this:

- **No equality.** Float equality on prices is a bug, never a rule.
- **No negative lag.** No node can name a future bar.
- **No free text in rules.** Free text appears only in descriptive fields (summary, regime
  assumptions, known failure modes). A rule that cannot be expressed goes into
  `open_questions`. A spec with open questions is not executable, so it can be researched
  but never backtested or run.

  This is how M3 slice E's LLM drafts stay honest: the model can say "unclear" but cannot
  smuggle prose into an executable rule.
- **Unknown fields are rejected** at every level (`extra="forbid"`).
- **Size limits.** Trees are bounded (depth 8, 64 nodes per rule; periods and lags of at
  most 500), so a hostile or confused spec cannot make evaluation expensive.

v1 is deliberately narrow:
- spot only, long only, one timeframe (5m, 15m, 1h, 4h, 1d), and 1–10 instruments;
- a mandatory stop-loss, as a percentage or an ATR multiple (a spec without one is
  invalid);
- an optional take-profit (percentage, ATR multiple, or a multiple of the stop distance),
  an optional `exit_when` rule, and an optional holding limit.

`sizing` is a research assumption for backtests only: CLAUDE.md §6 requires the risk
service to size from trusted account state, and it will never read this field. Futures,
shorts and leverage need a later spec version and their own review.

## 2. Identity and the published schema (implemented)

- **Numbers** are `Decimal`, normalised to one spelling (`"2.0"`, `"2"` and `"20E-1"` are
  all `"2"`) and serialised as strings.
- **Canonical form.** `canonical_json()` sorts keys and drops whitespace;
  `content_hash()` is its SHA-256. Two specs with the same meaning have the same hash,
  whatever key order or number spelling they arrived in. Slice C uses the hash to make
  versions immutable and to detect a "new" version that changes nothing.
- **The JSON Schema** is generated from the model and published at
  `packages/strategy-spec/strategy-spec.v1.schema.json` (`python -m app.cli
  strategy-schema`). A test fails when the file drifts from the code. Another test checks,
  with an independent JSON Schema validator, that the schema accepts a valid spec and
  rejects free-text rules, futures and a missing stop.

## 3. Reference evaluator and its guarantees (implemented)

`app/strategies/evaluate.py` turns a spec and a bar series into per-bar entry and exit
signals. It is the definition the M4 backtester and the M7 paper engine must agree with.

- **Purity.** No database, network, clock or model access. An import-linter contract
  forbids `app.db`, `app.jobs`, `app.auth`, `app.core.config`, SQLAlchemy, httpx and model
  SDKs inside `app.strategies`.
- **Input checks.** Bars must be in strictly increasing time order with finite prices.
  Anything else raises.
- **Bar t means the bar that just closed.** A signal at t may use bars 0..t only.
- **Three-valued logic.** An indicator without enough history is *unknown*, not zero or
  false. Unknown propagates through comparisons; `not unknown` is unknown; `any` and `all`
  follow Kleene logic. A rule fires only when it is definitely true, so nothing fires
  during warm-up, and division by zero or overflow makes the value unknown instead of
  raising.
- **Indicator conventions are fixed and tested by hand-computed values:**
  - SMA and highest/lowest use a plain window;
  - EMA is seeded with the SMA of its first window;
  - RSI and ATR use Wilder smoothing, with ATR's true range starting at bar 1 (it needs
    the previous close).
- **Warm-up.** `lookback(node)` declares each tree's warm-up, and `warmup_bars` declares
  the spec's.

Property tests (Hypothesis, 200 random specs and series each) pin the two guarantees that
matter most for backtest integrity:
1. **No look-ahead.** Replacing every bar after t with unrelated bars, or cutting the
   series at t, changes no signal at or before t.
2. **Declared warm-up is exact.** On gap-free data without division, a series is unknown
   for exactly `lookback` bars and defined afterwards.

Negative gates: a `lag` that reads forward fails property 1, an off-by-one ATR lookback
fails property 2, a `not` that fires on unknown fails the warm-up test, and an injected
SQLAlchemy import breaks the purity contract.

## 4. Registry and immutable versions (planned, slice C)

- A strategy has many versions. A version stores the canonical spec, its hash, its parent
  version, a rationale and its author (owner, agent or system).
- Once published, a version is never updated: a change is a new version whose diff
  against its parent is stored.
- The database enforces immutability. Updates to published version rows are refused, so
  a code bug cannot rewrite history.

## 5. Lifecycle state machine (planned, slice C)

The states are those in CLAUDE.md §5: `DRAFT → RESEARCH → BACKTESTING → OUT_OF_SAMPLE →
WALK_FORWARD → PAPER_TRADING → ELIGIBLE_FOR_REVIEW → APPROVED_FOR_LIVE → LIVE`, plus
`PAUSED` and `RETIRED`.

- Every allowed transition is a row in one table that names who may take it and what
  evidence it requires. Each transition writes an append-only audit event.
- Agents may move a version only between DRAFT and RESEARCH.
- A transition whose required evidence does not exist yet fails closed. That covers
  backtest results (M4), paper results (M7), and anything else M3 cannot produce.
- `APPROVED_FOR_LIVE` is owner-only, with re-authentication.
- `LIVE` is refused outright until M9's readiness review.
- A version with open questions cannot leave RESEARCH.

## 6. Hypotheses, evidence and the experiment ledger (planned, slices D–F)

- **Hypotheses** link a version to reviewed knowledge claims (M2). Each evidence record
  keeps a quote snapshot of at most 300 characters, so a later edit or deletion of the
  claim does not silently change what the version was based on.
- **The experiment ledger** records every trial, including failed and abandoned ones,
  against a trial budget declared beforehand. This is what lets M4 correct for multiple
  testing (CLAUDE.md §7).
- **Slice E** lets the LLM draft specs from reviewed claims. Drafts are schema-validated,
  enter as DRAFT, and must put anything unclear into `open_questions`.
- **Slice F** adds research reports and the web views.
