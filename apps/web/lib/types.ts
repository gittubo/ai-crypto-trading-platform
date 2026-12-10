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
