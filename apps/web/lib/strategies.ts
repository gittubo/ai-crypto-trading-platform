// Display and input helpers for the strategy pages, kept out of components so they can be
// unit-tested with node --test. Whether a move is allowed is decided by the API; these
// only describe what it said.

export const MAX_DRAFT_CLAIMS = 30;

/** "out_of_sample" → "Out of sample". */
export function stateLabel(state: string): string {
  const words = state.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export type StepView = {
  to_state: string;
  allowed: boolean;
  reauthenticate?: boolean;
  reduces_exposure: boolean;
  unmet: { requirement: string; explanation: string }[];
};

/** One line saying what a lifecycle move would do, or what it still needs. */
export function describeStep(step: StepView): string {
  const target = stateLabel(step.to_state);
  if (step.allowed) {
    return step.reduces_exposure ? `Move back to ${target}` : `Promote to ${target}`;
  }
  if (step.reauthenticate) {
    return `Promote to ${target} (confirm with your password and a fresh code)`;
  }
  const needs = step.unmet.map((u) => u.explanation).join("; ");
  return `${target}: blocked. ${needs || "Not allowed from here."}`;
}

/** "12, 13 14" → [12, 13, 14]. Null if anything is not a positive whole number, or if
 *  there are none or too many. Duplicates are dropped, order kept. */
export function parseClaimIds(text: string): number[] | null {
  const parts = text.split(/[\s,]+/).filter((p) => p !== "");
  if (parts.length === 0) return null;
  const ids: number[] = [];
  for (const part of parts) {
    if (!/^[1-9]\d{0,15}$/.test(part)) return null;
    const id = Number(part);
    if (!ids.includes(id)) ids.push(id);
  }
  return ids.length <= MAX_DRAFT_CLAIMS ? ids : null;
}

export type PaperEvidenceView = {
  met: boolean;
  reasons: string[];
  policy_version: string;
  basis: string;
};

/** One line on whether the paper record counts as evidence, and if not, why. */
export function paperEvidenceLine(p: PaperEvidenceView): string {
  const head = `Paper evidence (policy ${p.policy_version}, ${p.basis}, not live)`;
  return p.met ? `${head}: met.` : `${head}: not met. ${p.reasons.join("; ")}`;
}
