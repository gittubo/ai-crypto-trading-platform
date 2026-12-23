# Runbook: kill switch

The kill switch stops the platform from opening new exposure. Its state is the newest row of
the append-only `kill_switch_events` table in PostgreSQL (plan amendment A4, ADR 0009 §4).
While it is engaged, or while its state cannot be read, `ensure_trading_allowed` refuses.
From M6 slice D every risk evaluation calls it first, and M7's executor calls it before
every order. The [entry pause](entry-pause.md) is separate: it stops only the legacy account's
buys, and has no release.

**Engaging it never closes positions.** Each event records `open_positions = 'leave_open'`,
which is the only policy that exists today. Deciding what to do with open positions is a
separate, deliberate step: the switch does not liquidate them.

Who may do what (the API, the service and a database trigger each check this):

| Action  | Owner | `kill-switch-cli` (system) | Agent |
|---------|-------|----------------------------|-------|
| Engage  | yes, without re-authentication, so it is fast | yes | no |
| Release | yes, with password and a fresh TOTP code | no | no |

Engaging a switch that is already engaged changes nothing (the API answers `changed: false`).
Each change made through the API or the CLI is audited (`risk.kill_switch_engaged`,
`risk.kill_switch_released`). The SQL route below is recorded in the table only.

## Engage: use the first route that works

### 1. The API (dashboard or HTTP)

Signed in as the owner, `POST /risk/kill-switch/engage` with `{"reason": "what happened"}`.

### 2. The CLI, when the API is down

It talks to the database directly. From `services/api`:

```bash
uv run --env-file ../../.env python -m app.cli kill-switch engage --reason "what happened"
```

```bash
uv run --env-file ../../.env python -m app.cli kill-switch status
```

The event is recorded as `via = cli` by the `kill-switch-cli` system principal.

### 3. SQL, when the application cannot start

With `psql` connected to the platform's database:

```sql
INSERT INTO kill_switch_events (action, reason, open_positions, via, principal_id)
SELECT 'engage', 'what happened', 'leave_open', 'sql', id
FROM principals WHERE name = 'kill-switch-cli';
```

If the switch is already engaged, the trigger refuses this with "the last event was already
engage". That is the state you want.

### 4. The exchange-side backstop, when the database is unreachable

With the database down nothing can be approved, because an unknown kill-switch state counts
as engaged. To stop trading independently of the platform:

1. Revoke or disable the platform's API key in the exchange's own console. The key never
   has withdrawal permission, so this only stops trading.
2. Stop the worker process.

Note what you did and when, and engage the switch through route 2 or 3 once the database is
back.

## Release

Only the owner can release the switch: `POST /risk/kill-switch/release` with `reason`,
`password` and a fresh `totp_code`. There is deliberately no CLI or SQL route for releasing:
the trigger refuses a release from any principal but the owner. Before releasing:

- check open positions and orders on the exchange itself;
- check that market data is fresh and the account state reconciles;
- if you revoked the exchange key, issue a new one with the same restricted permissions.

## What the table refuses

`kill_switch_events` cannot be updated, deleted or truncated. An insert is refused when:

- its principal is an agent, or is missing or disabled;
- it is a release from anyone but the owner;
- it repeats the last action.

To see the history:

```sql
SELECT k.id, k.action, k.reason, k.via, p.name, k.created_at
FROM kill_switch_events k JOIN principals p ON p.id = k.principal_id ORDER BY k.id DESC;
```
