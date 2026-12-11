# contracts

The published JSON Schema for trade decisions v1: a `TradeIntent` or a `NoTrade` for one
strategy version, one instrument and one closed bar (see
[ADR 0008](../../docs/ADR/0008-market-analysis-and-trade-intents.md)).

- `trade-decision.v1.schema.json` is generated from the Python models in
  `services/api/app/contracts/intents.py`. Do not edit it by hand. Regenerate it from
  `services/api`:

  ```bash
  uv run python -m app.cli decision-schema > ../../packages/contracts/trade-decision.v1.schema.json
  ```

  A test fails when this file and the models disagree.
- A decision is a proposal, never an order. It has no quantity, size, leverage or
  risk-percentage field, and one sent anyway is refused. The risk engine (M6) sizes from
  trusted account state. `proposed_risk_budget` repeats the spec's research sizing
  assumption and is marked `advisory`; the risk engine never reads it.
- `mode` is `research` or `paper`. There is no `live` mode in v1; live use needs a new,
  reviewed contract version.
- The schema checks shape only. The Python models also enforce:
  - `decision_key` matches the strategy version, instrument, timeframe, bar and mode;
  - the bar starts on its timeframe boundary, and every timestamp is UTC;
  - an intent's `data_as_of` is its bar's close, it expires at the next bar's close,
    and it was decided between the two;
  - an `open_long` is a buy with a stop below and any target above the reference price;
    a `close_long` is a sell with no exit policy or risk budget;
  - the worst acceptable price is never better than the reference for the side;
  - `round_trip_bps` is twice the per-side costs.

  Treat the API's validation as authoritative.
- Numbers may be sent as JSON numbers or decimal strings. The canonical form, stored and
  hashed, writes them as decimal strings.
