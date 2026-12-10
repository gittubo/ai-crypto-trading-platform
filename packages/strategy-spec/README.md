# strategy-spec

The published JSON Schema for `StrategySpec` v1, the closed rule language strategies are
written in (see [ADR 0006](../../docs/ADR/0006-strategy-spec-and-registry.md)).

- `strategy-spec.v1.schema.json` is generated from the Python model in
  `services/api/app/strategies/spec.py`. Do not edit it by hand. Regenerate it from
  `services/api`:

  ```bash
  uv run python -m app.cli strategy-schema > ../../packages/strategy-spec/strategy-spec.v1.schema.json
  ```

  A test fails when this file and the model disagree.
- The schema checks shape only. The Python model also enforces:
  - the rule-tree size limits;
  - `min_per_month ≤ max_per_month`;
  - canonical number spelling.

  It also defines identity (`content_hash`) and evaluation semantics. Treat the API's
  validation as authoritative.
- Numbers may be sent as JSON numbers or decimal strings. The canonical form, stored and
  hashed, writes them as decimal strings so no precision is lost; send strings where
  exactness matters.
