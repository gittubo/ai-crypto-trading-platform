import assert from "node:assert/strict";
import { test } from "node:test";

import { describeLocation, formatTimestamp } from "./format.ts";

test("timestamps read as m:ss or h:mm:ss", () => {
  assert.equal(formatTimestamp(0), "0:00");
  assert.equal(formatTimestamp(9_999), "0:09");
  assert.equal(formatTimestamp(75_000), "1:15");
  assert.equal(formatTimestamp(3_725_000), "1:02:05");
  assert.equal(formatTimestamp(-5), "0:00");
});

test("recordings are located by time, documents by page and lines", () => {
  const base = { page_start: null, line_start: 3, line_end: 5, time_start_ms: null, time_end_ms: null };
  assert.equal(describeLocation(base), "lines 3–5");
  assert.equal(describeLocation({ ...base, page_start: 2 }), "page 2, lines 3–5");
  assert.equal(
    describeLocation({ ...base, time_start_ms: 61_000, time_end_ms: 125_500 }),
    "1:01–2:05",
  );
});
