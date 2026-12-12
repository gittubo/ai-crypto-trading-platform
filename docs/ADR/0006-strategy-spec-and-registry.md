# ADR 0006: Milestone 3: strategy specification and registry

- Status: Accepted (sections 1–6.5 implemented)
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
  `packages/strategy-spec/strategy-spec.v2.schema.json` (`python -m app.cli
  strategy-schema`); it accepts v1 and v2 documents. A test fails when the file drifts
  from the code. Another test checks, with an independent JSON Schema validator, that the
  schema accepts a valid spec and rejects free-text rules, futures and a missing stop. The
  v1 file is kept as published and frozen: a test checks it still accepts v1 documents
  and refuses v2 ones.

## 2a. Spec v2: declared risk limits, and who may set them (implemented)

Paper evidence policy v2 (ADR 0011 §9) compares a version's mark-to-market paper drawdown
with a maximum the strategy declares about itself. Spec v2 adds that declaration:

```json
"spec_version": "2",
"risk_limits": {"max_drawdown_pct": "20"}
```

- **Shape.** `risk_limits` is optional, and allowed only with `spec_version` `"2"`.
  `max_drawdown_pct` is a percentage above 0 and at most 100. A v2 spec without limits is
  valid; it simply cannot meet paper evidence v2 (*missing limit refuses eligibility*).
- **Backward compatibility.** v1 is unchanged. A v1 spec's canonical JSON has no
  `risk_limits` key, so every existing version keeps its content hash; a test pins the
  hash of the v1 example as published before v2 existed.
- **It only makes evidence harder to meet.** The declared limit is compared with the
  measured drawdown. It never sizes or approves anything, and it cannot override the
  platform-wide ceiling, `max_strategy_drawdown_pct` in monitoring policy contract 3
  (ADR 0011 §6): a declaration above the ceiling refuses eligibility, it is not clamped.
  The 35% backtest validation threshold (ADR 0003 D7, ADR 0007) is a separate check, not a
  substitute for a missing declaration.
- **Only the owner introduces, raises or removes a limit.** Anyone else, an AI agent
  included, may only keep the parent version's limit or lower it, and may not declare one
  on a version whose parent has none (or on a new strategy). This is checked twice:
  `registry.check_limit_authority` before a version is stored (the API returns 403), and
  migration 0033's trigger `strategy_versions_limit_authority`, which refuses the same
  insert in the database whatever path it takes. The trigger also keeps the stored
  `spec_version` column equal to the spec's own and refuses `risk_limits` on a v1 spec.
- **Never from model output.** An AI draft (§6.4) gets the parent version's limits
  unchanged, or none for a new strategy, whatever the model wrote and whoever asked for the
  draft. The owner sets a limit by publishing a new version by hand.
- **Spot and long only**, like the rest of v1. Futures, shorts and leverage need their own
  valuation, exposure, margin and liquidation-risk model, and a later spec version.

Tests: `tests/strategies/test_spec.py` (v1 hash pinned, bounds, v2 only),
`tests/research/test_limit_authority.py` (API and database), and
`test_declared_limits_never_come_from_the_model` in `tests/research/test_drafting.py`.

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

## 4. Registry and immutable versions (implemented)

- **Every version is immutable from creation.** There is no editable draft: an agent
  iterating on a draft simply creates versions, which keeps the full provenance of how a
  candidate came about.
- **What a version stores:** the canonical spec, its hash, its parent, a rationale, its
  author (owner, agent or system), and a leaf-level diff against the parent. Versions are
  numbered 1, 2, 3… within their strategy. A new version's parent is the latest version
  unless the request names one, so branches are possible.
- **No empty versions.** A spec identical to an existing version of the same strategy is
  refused (409). This compares the canonical hash, so respelling a number or reordering
  keys does not count as a change.
- **Integrity on read.** When a stored spec is read, it is re-validated and its hash
  re-checked. A mismatch raises rather than being served.
- **Enforcement in the database (migration 0012):**
  - Updating a version's content is refused.
  - A version's state can change only when the latest transition row for that version
    records exactly that change.
  - Strategies and transitions are never updated, and no registry row is ever deleted.

  These rules hold for raw SQL too, and tests check each of them.
- **API (`/strategies`):** create a strategy with its first version, add versions, read
  strategies and versions, make transitions, read transition history, and read the
  published lifecycle table.
  - Reads need the `strategies:read` scope and writes `strategies:write`; the owner holds
    both implicitly.
  - Every creation and transition writes an audit event.
  - Refused transitions are audited too. The refusal is committed before the error
    response is sent.

## 5. Lifecycle state machine (implemented)

`app/research/lifecycle.py` holds one table of allowed transitions. Each row names who may
take the step and what must be true first. Any transition not in the table is refused.

The states are those in CLAUDE.md §5: `DRAFT → RESEARCH → BACKTESTING → OUT_OF_SAMPLE →
WALK_FORWARD → PAPER_TRADING → ELIGIBLE_FOR_REVIEW → APPROVED_FOR_LIVE → LIVE`, plus
`PAUSED` and `RETIRED`.

**Who may move a version:**
- Agents work only between DRAFT and RESEARCH.
- Moves from RESEARCH towards paper trading are for the owner or the quant pipeline (the
  "system" kind).
- Approval for live is owner-only and needs re-authentication, and paper evidence again,
  judged on the record as it stands at approval (ADR 0011 §9a).
- LIVE also needs `LIVE_TRADING_SUPPORTED`, the code constant from ADR 0002.

**What each promotion needs:** every promotion past DRAFT needs an executable spec, with
no open questions. Beyond that, each stage needs the previous stage's evidence: a backtest
for out-of-sample, an out-of-sample result for walk-forward, a walk-forward result for
paper trading, and paper results for review.

**Reducing exposure is never blocked.** Moving a version back to research, pausing it,
revoking an approval, or retiring it needs no evidence. Retiring is owner-only and final.

**Fail closed until the producing milestone exists.** In M3, no evidence and no owner
re-authentication can be satisfied. Evidence arrives with the backtester (M4) and the paper
engine (M7). Re-authentication will be built in M8, the first milestone in which a version
can reach ELIGIBLE_FOR_REVIEW. So today nothing gets past BACKTESTING, and a version forced
to ELIGIBLE_FOR_REVIEW with SQL still cannot be approved (tested).

*Update (M8 slice G):* both are now proved by the API for one move and granted to
the registry; see [ADR 0011 §9](0011-monitoring-and-research-loop.md).

*Update (paper evidence v2):* `ELIGIBLE_FOR_REVIEW -> APPROVED_FOR_LIVE` now needs
`paper_evidence` as well as `owner_reauthentication`. The evidence is re-judged at approval,
not carried over from review ([ADR 0011 §9a](0011-monitoring-and-research-loop.md)).

**Tests pin the table's invariants:**
- agents stay in DRAFT and RESEARCH;
- only the owner approves or goes live, and only with re-authentication;
- each promotion requires its evidence;
- reductions need nothing;
- RETIRED is final;
- LIVE is unreachable for every actor even with all evidence present;
- the policy decision matches the table for every combination of states and actor.

**Negative gates:**
- letting the database change a state without a matching transition row;
- having the registry claim evidence that does not exist;
- granting agents the move from RESEARCH to BACKTESTING.

Each makes tests fail.

## 6. Hypotheses, evidence and the experiment ledger (6.1–6.3 implemented in slice D)

Migration 0013, `app/research/ledger.py`, and the routes under `/strategies/{id}` in
`app/api/research.py`. Every table is append-only, and the database enforces it with
triggers, so a bug or a hand-written SQL statement cannot rewrite the record. Every write
is audited (`research.*` actions).

### 6.1 Hypotheses and cited evidence

- A **hypothesis** belongs to a strategy. It states what is claimed and, as a required
  field, what result would falsify it. It cannot be edited or deleted; a better idea is
  a new hypothesis.
- **Evidence** cites one knowledge claim with a stance (supports, contradicts, context).
  Only claims the owner has reviewed as `accepted` or `corrected` can be cited (409
  otherwise), so unreviewed model output never becomes evidence. A claim is cited at
  most once per hypothesis.
- Citing needs `strategies:write` **and** `knowledge:read`. Otherwise an agent could
  learn the content of claims it may not read.
- **Snapshot.** Each evidence row copies the claim's statement and kind (the corrected
  ones if the owner corrected them), its verbatim quote (at most 300 characters, the
  limit claims already have), and the source's id, title, page and lines. If the owner
  deletes the source, the claim goes with it, and the database sets `claim_id` to NULL.
  That is the only update the evidence table accepts. The snapshot stays, so the record
  still shows what the hypothesis rested on.
  - *Trade-off, owner decision available.* Deleting a source therefore does not delete
    these short quotes. They are private, short, and kept for provenance (CLAUDE.md
    §2.11 forbids redistribution, which this is not). If the owner wants a deletion to
    remove them too, that needs a separate, audited redaction operation; the
    append-only guard would have to allow exactly that change.

### 6.2 Experiments and the trial budget

- An **experiment** declares, before any trial runs, its purpose, an optional
  hypothesis, a search space (a JSON object of at most 16 KiB), and a trial budget from 1
  to 10,000. None of these can change afterwards: the only update allowed is
  open → closed, with a reason. A larger budget means declaring a new experiment, which
  stays visible in the ledger.
- A **trial** is registered *before* it runs, against a version of the same strategy
  (the database refuses another strategy's version). Trials are numbered 1, 2, 3, ... per
  experiment.
  The database refuses a trial past the budget or in a closed experiment, independently
  of the service check.
- A trial's outcome moves once, from `registered` to `completed`, `failed` or
  `abandoned`, and never back. Abandoned and failed trials **still count**. This is the
  point: the trial count M4 uses to correct for multiple testing (CLAUDE.md §7) includes
  every attempt, not just the good ones.
- `GET /strategies/{id}/ledger` sums experiments and trials by outcome across the whole
  strategy, so starting a fresh experiment does not reset the count.

### 6.3 Who can record a result

- Owners and agents (with `strategies:write`) can declare experiments, register trials,
  abandon trials, and close experiments.
- **Nobody records a result over HTTP.** `record_trial_result` accepts only a SYSTEM
  principal, the quant pipeline that arrives in M4. A completed trial must carry a result
  and a failed one must not. The database requires `completed` if and only if a result
  is present. Results are computed, never typed in (CLAUDE.md §2.10, "no fabricated
  performance"). Until M4 no result can exist.

Tests: `tests/research/test_ledger_api.py`. 23 tests, including one per database guard,
each asserting the specific refusal. Negative gates (each protection removed in turn
makes a test fail): the service budget check, the trigger budget check, the
SYSTEM-only result rule, and the `knowledge:read` check on citing.

### 6.4 AI drafts of specs from reviewed claims (implemented in slice E)

Migration 0014, `app/research/drafting.py`, `/strategy-drafts` in `app/api/drafts.py`.

- **A draft run** names 1 to 30 claims and a target: a new strategy name, or an existing
  strategy, for which the model revises the latest version. An optional guidance note
  (at most 1000 characters) can be added. The run is asynchronous (202) and executes on
  the job queue, like claim extraction.
- **Who may ask.** `strategies:write` and `knowledge:read`, because the model reads the
  claims' text. A version an agent's run creates records the agent as its creator.
- **What may be sent.** Only claims the owner accepted or corrected, from sources that
  allow AI processing. This is checked three times: when the run is requested (409, and
  nothing is queued), before the model is called, and again before the version is
  stored, so consent withdrawn while the model is answering still stops the run.
- **Untrusted input and output.** The claims, the current spec and the guidance go in as
  data elements the model is told never to obey, and none of them can close its element
  early. The model returns the spec as a JSON string, a rationale, and the claim ids it
  used. *Decision:* the spec is not passed as the provider's structured-output schema,
  because the rule language is recursive and provider support for recursive schemas is
  not something to depend on. Instead the string is validated here against
  `StrategySpec`, the same validation every other version passes.
- **One repair.** If the answer does not validate, or cites a claim it was not given, the
  model gets one more call with its answer and the errors. A second failure, a refusal,
  or a spec identical to an existing version ends the run as `rejected` with the reason,
  and nothing is stored.
- **What a success creates.** Exactly one new version, in DRAFT, linked from the run. Its
  rationale starts with `AI draft (run N, model M, prompt P) from claims ...`. The system
  prompt requires every unstated or unclear field (typically the stop, the take-profit
  and the sizing) to become an open question, with a placeholder value. A spec with
  open questions is not executable, so it cannot leave RESEARCH until a revised version
  resolves them. The owner remains the only one who can promote past RESEARCH, and
  every evidence gate still fails closed. The model can never mark anything as tested.
- **Provenance.** Each run records provider, requested and served model, prompt version
  (`spec-draft-v1`), effort, a SHA-256 of prompt plus input, model calls, tokens, the
  cited claim ids, and the outcome. Requests and outcomes are audited
  (`research.draft_requested`, `research.draft_finished`).
- **Declared risk limits** (§2a) are never taken from the model: the stored version
  carries the parent's limits unchanged, or none.
- **Not yet verified against a real model.** Tests use a fake model; no API key is
  available in development. How often a real model produces a valid spec at the first or
  second attempt is unmeasured; the first real runs should be watched.

Tests: `tests/research/test_drafting.py`, 22 tests. Negative gates (each check removed in
turn makes a test fail): the request-time, pre-call and pre-store claim checks; the check
that cited claims were given; the single repair; and the `knowledge:read` requirement.

### 6.5 Research reports and web views (implemented in slice F)

- **One read-only report per strategy.** `GET /strategies/{id}/report` (JSON) and
  `GET /strategies/{id}/report.md` (a Markdown download) gather every version with its
  spec, open questions, rationale, diff, transition history and AI draft run, plus the
  hypotheses and their evidence, the experiment ledger, and the draft runs. It needs
  `strategies:read`.
- **It says what has not been shown.** The results section has empty backtest, paper and
  live lists and a fixed statement: no result exists, backtests arrive with M4 and paper
  trading with M7, and nothing in the report is evidence that the strategy works. When
  M4 and M7 attach results, they are listed there under their own labels and never merged.
- **Next steps come from the lifecycle rules.** For each version the report lists the
  moves this reader may make from its state, and for each blocked move the requirements
  still unmet with their explanation (for example "executable" for a draft with open
  questions, or "backtest_evidence"). Moves the reader may never make are left out, so an
  agent sees only draft and research. The report decides nothing: a move is still
  checked by the transition endpoint.
- **Knowledge text is withheld without `knowledge:read`.** Claim statements and quotes in
  cited evidence are null for such a reader, in the report and in
  `GET /strategies/{id}/hypotheses`. This closes a gap in slice D, where that endpoint
  returned them to anyone with `strategies:read`. The source title and line range stay
  visible, so the reader can see that evidence exists.
- **Markdown cannot be shaped by its content.** Every piece of stored text is folded onto
  one line, so a name or statement cannot start a heading or forge a section such as
  "Results".
- **Web views.** `/strategies` lists strategies and their drafts and requests AI drafts
  from claim numbers (now shown on the claims page). `/strategies/{id}` shows the report
  with the results statement first, and takes lifecycle moves (with a reason),
  hypotheses and citations. The page only shows what the API returned; every action is
  checked by the API. The browser proxy now also forwards `strategies` and
  `strategy-drafts`, and passes `Content-Disposition` so the export downloads.

Tests: `tests/research/test_report.py`, 5 tests; `apps/web/lib/strategies.test.ts`.
Negative gates: removing either redaction, dropping the no-results statement, or
removing the newline folding each makes a test fail.
