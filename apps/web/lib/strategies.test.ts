import assert from "node:assert/strict";
import { test } from "node:test";

import { describeStep, MAX_DRAFT_CLAIMS, parseClaimIds, stateLabel } from "./strategies.ts";

test("states read as words", () => {
  assert.equal(stateLabel("out_of_sample"), "Out of sample");
  assert.equal(stateLabel("draft"), "Draft");
});

test("a step says what it does, or everything it still needs", () => {
  const base = { to_state: "backtesting", allowed: true, reduces_exposure: false, unmet: [] };
  assert.equal(describeStep(base), "Promote to Backtesting");
  assert.equal(
    describeStep({ ...base, to_state: "research", reduces_exposure: true }),
    "Move back to Research",
  );
  const blocked = {
    ...base,
    to_state: "out_of_sample",
    allowed: false,
    unmet: [
      { requirement: "executable", explanation: "Answer the open questions." },
      { requirement: "backtest_evidence", explanation: "Needs a backtest." },
    ],
  };
  assert.equal(
    describeStep(blocked),
    "Out of sample: blocked. Answer the open questions.; Needs a backtest.",
  );
  assert.equal(
    describeStep({ ...blocked, unmet: [] }),
    "Out of sample: blocked. Not allowed from here.",
  );
});

test("claim ids are positive whole numbers, deduplicated, within the limit", () => {
  assert.deepEqual(parseClaimIds("12, 13 14,12"), [12, 13, 14]);
  assert.deepEqual(parseClaimIds(" 7 "), [7]);
  for (const bad of ["", " , ", "0", "-1", "1.5", "1e3", "abc", "3, x"]) {
    assert.equal(parseClaimIds(bad), null, bad);
  }
  const many = Array.from({ length: MAX_DRAFT_CLAIMS + 1 }, (_, i) => i + 1).join(" ");
  assert.equal(parseClaimIds(many), null);
});
