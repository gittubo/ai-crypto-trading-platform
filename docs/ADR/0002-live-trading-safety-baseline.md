# ADR 0002: Live trading is impossible by default (safety baseline)

- Status: Accepted
- Date: 2026-12-10

## Context

CLAUDE.md §2 rules 1–2: live trading must be disabled by default in every environment, and no
live order may be placed unless an explicit flag, account configuration, strategy eligibility
and risk checks all pass. Blueprint §3.2: "A UI toggle alone is not sufficient to enable
live trading." The Milestone 0 acceptance criteria require tests proving it.

A plain `LIVE_TRADING_ENABLED=false` environment variable is not enough. One mistaken
deployment variable would be the only barrier between a bug and real orders.

## Decision

Defence in depth, starting with a control that configuration cannot override:

1. **Code-level constant.** `app/core/safety.py` defines `LIVE_TRADING_SUPPORTED = False`.
   No environment variable, database row, API endpoint or UI toggle changes it. Flipping it
   is a reviewed code change and a governance event, allowed only after the Milestone 9
   readiness review.
2. **Fail at startup, not at order time.** `TradingMode` names all five blueprint modes, so
   the vocabulary is stable. But `Settings` validation rejects `live_assisted` and
   `live_autonomous` while the constant is `False`. The process refuses to start; it does
   **not** silently downgrade to paper, which would hide the misconfiguration.
3. **Single gate for order placement.** `require_live_trading_permitted(mode)` must be called
   by any future code path that could send a real order (M7 adds a CI check that the live
   exchange adapter calls it). Today it raises for every mode.
4. **Immutable settings.** The settings object is frozen; it cannot be mutated into a live mode
   at runtime. Unknown variables (e.g. `LIVE_TRADING_ENABLED=true`) are ignored and can
   enable nothing; a test covers this.
5. **No credentials exist.** There are no exchange key settings, no exchange SDK dependency
   and no mutating HTTP endpoints. A test asserts that only GET/HEAD routes exist.
6. **Visible state.** `/health/live` and `/health/ready` report `trading_mode`,
   `live_trading_supported` and `live_trading_permitted`; the web status page shows them.

When live trading is eventually introduced (M9), the gate will additionally require, all
together: the constant, an explicit server-side activation record created by the owner with
re-authentication, a live-scoped account configuration, strategy state `APPROVED_FOR_LIVE`
or `LIVE`, and a passing risk check. Each will be an independent condition with its own test.

## Verification

`services/api/tests/test_safety.py` covers:

- the default mode is `paper` (both constructed directly and from a bare environment);
- both live modes are rejected through the environment, through the constructor, and by
  `create_app()`;
- the gate refuses every mode;
- settings cannot be mutated;
- health reports live trading as not permitted.

Negative check performed when this ADR was written: with the constant temporarily set to
`True`, 12 of the 22 safety tests fail. The tests detect the change.

## Consequences

- Enabling live trading needs a code change plus review. That is intentional friction.
- An operator who sets a live mode by mistake gets an immediate, explicit startup error.
