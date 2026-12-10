// Display helpers kept out of components so they can be unit-tested with node --test.

/** 75_000 → "1:15", 3_725_000 → "1:02:05". Truncates to whole seconds. */
export function formatTimestamp(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, "0");
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

export type Location = {
  page_start: number | null;
  line_start: number;
  line_end: number;
  time_start_ms: number | null;
  time_end_ms: number | null;
};

/** Where a cited passage sits: a recording's time span, else page and lines. */
export function describeLocation(loc: Location): string {
  if (loc.time_start_ms !== null && loc.time_end_ms !== null) {
    return `${formatTimestamp(loc.time_start_ms)}–${formatTimestamp(loc.time_end_ms)}`;
  }
  const lines = `lines ${loc.line_start}–${loc.line_end}`;
  return loc.page_start !== null ? `page ${loc.page_start}, ${lines}` : lines;
}
