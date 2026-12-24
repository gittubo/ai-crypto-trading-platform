// Shapes returned by the API's knowledge endpoints (services/api/app/api/knowledge.py).

export type Source = {
  id: number;
  title: string;
  media_type: string;
  original_filename: string | null;
  size_bytes: number;
  rights_basis: string;
  allow_ai_processing: boolean;
  status: string;
  status_detail: string | null;
  created_at: string;
};

export type ClaimRun = {
  id: number;
  requested_model: string;
  status: string;
  batches: number;
  refused_batches: number;
  claims_accepted: number;
  claims_rejected: number;
  input_tokens: number;
  output_tokens: number;
  error: string | null;
  created_at: string;
};

export const CLAIM_KINDS = [
  "entry_rule",
  "exit_rule",
  "risk_rule",
  "position_sizing",
  "indicator",
  "market_condition",
  "other",
] as const;

export type Claim = {
  id: number;
  source_id: number;
  chunk_id: number;
  kind: string;
  statement: string;
  quote: string;
  instruments: string[];
  timeframes: string[];
  served_model: string | null;
  prompt_version: string;
  review_status: string;
  corrected_statement: string | null;
  corrected_kind: string | null;
  page_start: number | null;
  line_start: number;
  line_end: number;
  time_start_ms: number | null; // recordings only
  time_end_ms: number | null;
};

export const RIGHTS_BASES = [
  ["own_work", "My own work"],
  ["licensed_personal_use", "Licensed to me for personal use"],
  ["public_domain", "Public domain"],
  ["open_license", "Open licence"],
  ["permission_granted", "Permission granted by the rights holder"],
] as const;

// -- Strategies (services/api app/api/strategies.py, research.py, drafts.py) ---------------

export type StrategySummary = {
  id: number;
  name: string;
  created_by: string;
  created_at: string;
  latest_number: number;
  latest_state: string;
};

export type NextStep = {
  to_state: string;
  allowed: boolean;
  /** The owner may take it by re-authenticating: the only thing it still needs. */
  reauthenticate: boolean;
  reduces_exposure: boolean;
  unmet: { requirement: string; explanation: string }[];
};

/** Whether a version's paper record counts as evidence for review (simulated, not live). */
export type PaperEvidence = {
  met: boolean;
  reasons: string[];
  policy_version: string;
  since: string | null;
  days: number | null;
  closed_trades: number | null;
  net: string | null;
  held: boolean;
  halting_alert: boolean;
  basis: string;
  /** Policy v2 (ADR 0011 §9a). Absent from a policy v1 verdict. */
  declared_max_drawdown_pct?: string | null;
  platform_ceiling_pct?: string | null;
  drawdown?: PaperDrawdown | null;
  /** Policy v2 only: the v2 name of what v3 calls modelled costs. */
  shortfall?: PaperShortfall | null;
  /** Policy v3: the simulator's fills against candle references. Modelled, not observed. */
  modelled_costs?: PaperModelledCosts | null;
  promotion?: PaperPromotion | null;
  scope?: string;
  /** Policy v3 (ADR 0011 §9b): every mandatory criterion with its status. */
  criteria?: PaperCriterion[];
  valuation?: PaperValuation | null;
  market_data?: string;
  live_readiness?: string;
  /** Absent from verdicts recorded before paper accounts existed. */
  account_id?: string | null;
  accounting_model?: string | null;
  entries_paused?: string | null;
  /** The venue profile its fills were made under, and what they are not evidence of. */
  venue_profile?: string | null;
  profile_version?: number | null;
  profile_note?: string | null;
};

/** Only "met" counts: an unmeasured criterion never qualifies a version. */
export type CriterionStatus = "met" | "not_met" | "unmeasured";

export type PaperCriterion = { name: string; status: CriterionStatus; detail: string };

export type ValuationStatus = "fresh" | "stale" | "unavailable" | "not_needed";

/** How the open positions behind the P&L were valued, and how old those marks were. */
export type PaperValuation = {
  status: ValuationStatus;
  valued_at: string | null;
  age_seconds: number | null;
  max_age_seconds: number;
  open_instruments: string[];
  source: string;
};

/** Peak-to-trough of the version's unitised NAV, marked to completed 5m candles. */
export type PaperDrawdown = {
  max_drawdown_pct: string | null;
  problem: string | null;
  peak_nav: string | null;
  peak_at: string | null;
  trough_nav: string | null;
  trough_at: string | null;
  nav_now: string | null;
  candles_valued: number;
  /** Largest share of NAV held in positions at a close; exposure, not a drawdown. */
  max_exposure_pct?: string | null;
  /** Policy v3: how the drawdown is measured. */
  method?: string;
};

/** Paper fills against their reference prices, in basis points; favourable fills count 0. */
export type PaperShortfall = {
  fills: number;
  weighted_adverse_bps: string | null;
  max_adverse_bps: string | null;
  over_model_pct: string | null;
  modelled_per_side_bps: string | null;
  stop_gap_fills: number;
  stop_gap_bps: string | null;
  stop_gap_loss: string | null;
  problem: string | null;
  limit_bps: string | null;
};

export type PaperModelledCosts = PaperShortfall & { kind: string };

/** The backtest the version was promoted to paper trading on, and how it is known. */
export type PaperPromotion = {
  run_id: number | null;
  source: string | null;
  modelled_per_side_bps: string | null;
};

export type ReportVersion = {
  number: number;
  parent_number: number | null;
  state: string;
  state_changed_at: string;
  executable: boolean;
  name: string;
  summary: string | null;
  market: { instruments: string[]; timeframe: string; market_type: string };
  open_questions: { path: string; question: string }[];
  spec_hash: string;
  rationale: string;
  ai_draft_run: number | null;
  created_by: string;
  created_at: string;
  transitions: {
    from_state: string;
    to_state: string;
    reason: string;
    created_by: string;
    created_at: string;
  }[];
  next_steps: NextStep[];
  paper_evidence: PaperEvidence | null;
  account_id: string;
  accounting_model: string;
  venue_profile: string;
  /** "entries paused (A17) since <date>", or null while its account is open. */
  entries_paused: string | null;
};

export type Evidence = {
  id: number;
  claim_id: number | null;
  stance: string;
  note: string | null;
  claim_statement: string | null; // null when this reader may not read the knowledge base
  claim_kind: string;
  quote: string | null;
  source_title: string;
  line_start: number;
  line_end: number;
};

export type Hypothesis = {
  id: number;
  statement: string;
  falsification: string;
  created_by: string;
  created_at: string;
  evidence: Evidence[];
};

export type DraftRun = {
  id: number;
  status: string;
  version_number: number | null;
  claim_ids: number[];
  cited_claim_ids: number[] | null;
  served_model: string | null;
  prompt_version: string;
  outcome_detail: string | null;
  requested_by: string;
  created_at: string;
};

export type ResearchReport = {
  report_version: string;
  generated_at: string;
  strategy: { id: number; name: string; created_by: string; created_at: string };
  results: { backtest: BacktestRun[]; paper: unknown[]; live: unknown[]; statement: string };
  versions: ReportVersion[];
  hypotheses: Hypothesis[];
  knowledge_text_included: boolean;
  ledger: {
    experiments: number;
    trials_total: number;
    items: {
      id: number;
      purpose: string;
      trial_budget: number;
      trials_used: number;
      status: string;
    }[];
  };
  drafts: DraftRun[];
};

export const STANCES = ["supports", "contradicts", "context"] as const;

// -- Backtests (services/api app/research/backtests.py; every run is a simulation) --------

export type Headline = {
  net_return_pct: number;
  annualised_return_pct: number | null;
  max_drawdown_pct: number;
  exposure_pct: number;
  turnover: number;
  trade_count: number;
  win_rate_pct: number | null;
  expectancy: number | null;
  expectancy_pct: number | null;
  profit_factor: number | null;
  sharpe: number | null;
  sortino: number | null;
  fees_paid: number;
  caveats: string[];
};

export type Evaluation = {
  label: "backtest";
  segment: string;
  configuration: Record<string, number>;
  bars: [number, number];
  from: string;
  to: string;
  strategy: Headline;
  buy_and_hold_net_return_pct: number;
  no_trade_net_return_pct: number;
  beats_buy_and_hold: boolean;
};

export type BacktestResult = {
  label: "backtest";
  bars: number;
  from: string;
  to: string;
  split: {
    split_index: number;
    configurations: number;
    profitable_grid_fraction: number | null;
    in_sample: Evaluation | null;
    out_of_sample: Evaluation | null;
    caveats: string[];
  };
  walk_forward: {
    folds: { train_end: number; chosen: Evaluation | null; test: Evaluation | null }[];
    stitched_return_pct: number;
    test_trades: number;
    profitable_fold_fraction: number | null;
  };
  trials: number;
};

export type Verdict = {
  requirement: string;
  satisfied: boolean;
  reasons: string[];
  policy_version: string;
};

export type BacktestRun = {
  id: number;
  label: "backtest";
  version_number: number;
  experiment_id: number;
  snapshot: string;
  snapshot_sha256: string;
  spec_hash: string;
  engine_version: string;
  code_revision: string | null;
  costs: { fee_bps: number; half_spread_bps: number; slippage_bps: number };
  policy_version: string;
  search_space: Record<string, number[]>;
  first_ordinal: number;
  trial_count: number;
  status: "queued" | "running" | "succeeded" | "failed";
  result: BacktestResult | null;
  verdicts: Verdict[] | null;
  error: string | null;
  requested_by: string;
  created_at: string;
  finished_at: string | null;
};

// -- Decisions (services/api app/contracts/intents.py, app/api/decisions.py) ---------------
// Decimals arrive as strings: the API never rounds them through a float.

export type DecisionMode = "research" | "paper";

export const NO_TRADE_REASONS = [
  "no_signal",
  "stale_data",
  "invalid_data",
  "insufficient_history",
  "strategy_not_eligible",
  "outside_strategy_scope",
  "conflicting_signals",
  "excessive_costs",
  "insufficient_edge",
  "risk_budget_exhausted",
] as const;
export type NoTradeReason = (typeof NO_TRADE_REASONS)[number];

type SnapshotRef = { snapshot_id: number; content_sha256: string };
type EvidenceRef = { kind: "backtest_run" | "hypothesis"; id: number };
type Level = { kind: "percent" | "atr_multiple" | "r_multiple"; distance_pct: string; indicative_price: string };

type DecisionCommon = {
  contract_version: "1";
  mode: DecisionMode;
  decision_key: string;
  strategy: { strategy_id: number; version_number: number; spec_hash: string };
  instrument: string;
  market_type: "spot";
  timeframe: string;
  bar_open_time: string;
  decided_at: string;
};

export type TradeIntent = DecisionCommon & {
  kind: "trade_intent";
  action: "open_long" | "close_long";
  side: "buy" | "sell";
  entry: { order: "market_next_open"; reference_price: string; worst_price: string };
  exit_policy: {
    stop_loss: Level;
    take_profit: Level | null;
    exit_rule: boolean;
    max_holding_bars: number | null;
  } | null;
  data_as_of: string;
  expires_at: string;
  market_snapshot: SnapshotRef;
  thesis: string;
  invalidation_conditions: string[];
  evidence_refs: EvidenceRef[];
  proposed_risk_budget: { basis: string; fraction: string; advisory: true } | null;
  expected_costs: {
    fee_bps: string;
    half_spread_bps: string;
    slippage_bps: string;
    round_trip_bps: string;
  };
  expected_holding_bars: number | null;
  ai_contribution: { provider: string; model: string; prompt_version: string } | null;
};

export type NoTrade = DecisionCommon & {
  kind: "no_trade";
  reason: NoTradeReason;
  detail: string;
  data_as_of: string | null;
  market_snapshot: SnapshotRef | null;
};

export type Decision = TradeIntent | NoTrade;

export type StoredDecision = {
  id: number;
  created: boolean;
  engine_version: string;
  policy_version: string;
  created_at: string;
  decision: Decision;
};

export type ExplanationStatus = "queued" | "running" | "succeeded" | "failed" | "rejected";

export type ExplanationRun = {
  id: number;
  decision_id: number;
  decision_sha256: string;
  label: string;
  status: ExplanationStatus;
  provider: string;
  requested_model: string;
  served_model: string | null;
  prompt_version: string;
  effort: string;
  input_sha256: string;
  model_calls: number;
  input_tokens: number;
  output_tokens: number;
  explanation: {
    summary: string;
    points: { text: string; cites: string[] }[];
    caveats: string[];
  } | null;
  content_sha256: string | null;
  outcome_detail: string | null;
  requested_by: string;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
};

// Shapes returned by the risk endpoints (services/api/app/api/risk.py, ADR 0009). Decimals
// arrive as strings and are shown as given; the browser never does money arithmetic.

export type RiskPolicy = {
  contract_version: "1";
  environment: "paper";
  quote_currency: string;
  allowed_instruments: string[];
  max_leverage: 1;
  max_risk_per_trade_pct: string;
  max_open_risk_pct: string;
  max_position_notional_pct: string;
  max_position_notional: string;
  max_asset_exposure_pct: string;
  max_concurrent_positions: number;
  max_daily_loss_pct: string;
  max_drawdown_pct: string;
  max_state_age_seconds: number;
};

export type StoredPolicy = {
  id: number;
  environment: string;
  version: number;
  verified: boolean;
  content_sha256: string;
  policy: RiskPolicy | null;
  rationale: string;
  created_by: string;
  created_at: string;
};

export type ActivePolicy = {
  environment: string;
  available: boolean;
  unavailable_reason: string | null;
  detail: string | null;
  active: StoredPolicy | null;
};

export type KillSwitchEvent = {
  id: number;
  action: "engage" | "release";
  reason: string;
  open_positions: string;
  via: string;
  by: string;
  created_at: string;
};

export type KillSwitch = {
  engaged: boolean;
  changed: boolean | null;
  last: KillSwitchEvent | null;
  history: KillSwitchEvent[];
};

/** The pause of the legacy account's entries (A17). */
export type EntryPause = {
  changed: boolean | null;
  account_id: string;
  entries_state: "open" | "engaged" | "draining" | "in_force";
  label: string | null;
  since: string | null;
  in_force_since: string | null;
  buys_working: number;
  fills_unbooked: number;
};

export type Position = {
  instrument: string;
  quantity: string;
  entry_price: string;
  stop_price: string | null; // null: no price at the venue's tick, so no stop
  mark_price: string;
};

export type AccountView = {
  available: boolean;
  unavailable_reason: string | null;
  detail: string | null;
  account: {
    snapshot_id: number;
    quote_currency: string;
    cash: string;
    equity: string;
    high_water_mark: string;
    positions: Position[];
    as_of: string;
  } | null;
  account_id: string;
  accounting_model: string;
};

export type RiskCheck = {
  id: number;
  decision_id: number;
  instrument: string;
  action: "open_long" | "close_long";
  outcome: "approved" | "rejected";
  quantity: string | null;
  notional: string | null;
  risk_amount: string | null;
  cash_required: string | null;
  binding_limit: string | null;
  failures: { check: string; detail: string }[];
  inputs: Record<string, unknown>;
  expires_at: string | null;
  evaluated_at: string;
  by: string;
  created: boolean;
};

// -- paper execution (ADR 0010 §10, §14) -------------------------------------------------

export type AlertKind =
  | "order_mismatch"
  | "unknown_venue_order"
  | "holdings_mismatch"
  | "reconciliation_failed"
  | "unprotected_position"
  | "strategy_held"
  | "monitoring_unconfigured"
  | "stale_valuation"
  | "protection_failed"
  | "stop_gapped"
  | "ledger_freeze"
  | "ledger_unchecked"
  | "snapshot_inconclusive";

export type Alert = {
  id: number;
  kind: AlertKind;
  severity: "critical" | "warning";
  halts: boolean;
  subject: string;
  detail: string;
  raised_by: string;
  raised_at: string;
  last_seen_at: string;
  occurrences: number;
  acknowledged_at: string | null;
  acknowledged_by: string | null;
  ack_note: string | null;
};

export type AlertsView = { halted: boolean; open: number; alerts: Alert[] };

export type PaperOrder = {
  id: number;
  account_id: string;
  venue_profile: string;
  client_order_id: string;
  purpose: "decision" | "stop" | "take_profit";
  version_id: number;
  decision_id: number | null;
  risk_check_id: number | null;
  parent_order_id: number | null;
  instrument: string;
  side: "buy" | "sell";
  order_type: string;
  quantity: string;
  filled_quantity: string;
  limit_price: string | null;
  stop_price: string | null;
  state: string;
  reason: string | null;
  created_at: string;
  updated_at: string;
};

export type PaperFill = {
  id: number;
  order_id: number;
  client_order_id: string;
  purpose: PaperOrder["purpose"];
  version_id: number;
  instrument: string;
  side: "buy" | "sell";
  quantity: string;
  price: string;
  fee: string;
  fee_currency: string;
  liquidity: string;
  filled_at: string;
  account_id: string;
  venue_profile: string;
  /** "pre-pause commitment": the venue took the buy before its account was paused, and this
   * fill was booked after. */
  label: string | null;
};

export type ProtectionStatus =
  | "protected"
  | "pending"
  | "unprotected"
  | "unverified"
  | "legacy_managed";

export type Protection = {
  account_id: string;
  instrument: string;
  held: string;
  covered: string;
  pending: string;
  status: ProtectionStatus;
  confirmed_at: string | null;
  doubt: string | null;
};

export type PnlRow = {
  account_id: string;
  accounting_model: string;
  venue_profile: string;
  version_id: number;
  instrument: string;
  bought: string;
  sold: string;
  open_quantity: string;
  average_cost: string | null;
  fees: string;
  realised: string;
  unrealised: string | null;
  net: string | null;
};

/** Every execution report names its basis; the page refuses one that is not paper. */
export type OrdersReport = { basis: string; orders: PaperOrder[] };
export type FillsReport = { basis: string; fills: PaperFill[] };
export type PnlReport = { basis: string; rows: PnlRow[] };
export type ProtectionReport = { basis: string; positions: Protection[] };

// -- monitoring (ADR 0011) ---------------------------------------------------------------

export type HoldEvent = {
  id: number;
  version_id: number;
  strategy_id: number;
  version_number: number;
  action: "hold" | "release";
  source: "owner" | "monitor";
  condition: string | null;
  reason: string;
  by: string;
  created_at: string;
};

export type HoldsView = { changed: boolean | null; held: HoldEvent[]; history: HoldEvent[] };

export type DriftPolicy = {
  min_trades: number;
  hold_at_expectancy_shortfall_pct?: string | null;
  hold_at_frequency_ratio?: string | null;
  hold_at_cost_excess_bps?: string | null;
};

export type MonitoringPolicy = {
  contract_version: "1" | "2" | "3";
  environment: "paper";
  quote_currency: string;
  hold_at_version_drawdown: string;
  hold_at_consecutive_losses: number;
  hold_at_consecutive_data_no_trades: number;
  hold_at_decision_gap_bars: number;
  drift?: DriftPolicy | null; // contracts 2 and 3
  max_strategy_drawdown_pct?: string | null; // contract 3 only
};

export type StoredMonitoringPolicy = {
  id: number;
  environment: string;
  version: number;
  verified: boolean;
  content_sha256: string;
  policy: MonitoringPolicy | null;
  rationale: string;
  created_by: string;
  created_at: string;
};

export type ActiveMonitoringPolicy = {
  environment: string;
  available: boolean;
  unavailable_reason: string | null;
  detail: string | null;
  active: StoredMonitoringPolicy | null;
};

export type Breach = { condition: string; measured: string; threshold: string; detail: string };

export type VersionHealth = {
  account_id: string;
  accounting_model: string;
  venue_profile: string;
  version_id: number;
  strategy_id: number;
  version_number: number;
  state: string;
  timeframe: string;
  held: boolean;
  closed_trades: number;
  wins: number;
  losses: number;
  consecutive_losses: number;
  realised: string;
  fees: string;
  unrealised: string | null;
  net: string | null;
  peak_net: string | null;
  drawdown: string | null;
  open_instruments: string[];
  decisions: number;
  last_decided_bar: string | null;
  decision_gap_bars: number;
  consecutive_data_no_trades: number;
  measured_since: string | null;
  drift: Drift | null;
  breaches: Breach[] | null;
  /** When the marks behind ``unrealised`` and ``net`` were taken, and whether that is current. */
  valued_at?: string | null;
  valuation?: ValuationStatus;
  valuation_source?: string;
  /** Conditions that need current prices and could not be judged: never met, never passed. */
  unmeasured?: string[];
};

export type DriftBaseline = {
  run_id: number;
  finished_at: string;
  test_bars: number;
  test_trades: number;
  expectancy_pct: string | null;
  round_trip_cost_bps: string;
};

export type Drift = {
  basis: string;
  baseline: DriftBaseline | null;
  no_baseline: string | null;
  since: string | null;
  paper_bars: number;
  paper_trades: number;
  expected_trades: string | null;
  trades_per_100_bars: string;
  expected_per_100_bars: string | null;
  expectancy_pct: string | null;
  expected_expectancy_pct: string | null;
  cost_bps: string | null;
  modelled_cost_bps: string | null;
};

export type HealthView = {
  basis: string;
  as_of: string;
  policy_version: number | null;
  policy_unavailable_reason: string | null;
  versions: VersionHealth[];
  drawdown_method?: string;
  max_valuation_age_seconds?: number;
  persistent_staleness_seconds?: number;
};

// Research tasks opened by monitoring findings (ADR 0011 §7). Advisory only.
export type FindingBreach = { condition: string; measured: string; threshold: string; detail: string };

export type ResearchTask = {
  id: number;
  finding_id: number;
  hold_id: number;
  strategy_id: number;
  version_id: number;
  version_number: number;
  version_state: string;
  hypothesis_id: number;
  condition: string;
  breaches: FindingBreach[];
  basis: string;
  measured_since: string | null;
  status: "open" | "closed";
  outcome: TaskOutcome | null;
  close_reason: string | null;
  closed_by: string | null;
  closed_at: string | null;
  created_by: string;
  created_at: string;
  caveat: string;
};

export type TaskOutcome = "confirmed" | "refuted" | "inconclusive";

export type Recommendation = {
  task_id: number;
  strategy_id: number;
  version_id: number;
  version_number: number;
  action: "pause" | "keep_held" | "release" | "retire" | "decide";
  reason: string;
  caveat: string;
  advisory: string;
};

export type AllocationEvent = {
  id: number;
  amount: string;
  quote_currency: string;
  note: string;
  by: string;
  created_at: string;
};

/** A strategy version's paper capital allocation (owner only; simulated money). */
export type AllocationView = {
  strategy_id: number;
  number: number;
  current: AllocationEvent | null;
  history: AllocationEvent[];
  capital: { bought: string; sold: string; fees: string; cash: string | null } | null;
  capital_unavailable: string | null;
};
