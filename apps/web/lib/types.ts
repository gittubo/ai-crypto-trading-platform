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
  reduces_exposure: boolean;
  unmet: { requirement: string; explanation: string }[];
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
  results: { backtest: unknown[]; paper: unknown[]; live: unknown[]; statement: string };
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
