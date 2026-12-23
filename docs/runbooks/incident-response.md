# Runbook: incident response

What to do when something goes wrong, in order. The rule throughout is **fail closed**:
stop new exposure first, understand second, resume last (CLAUDE.md §2). Nothing in the
platform liquidates positions on its own; closing a position is always a separate,
deliberate decision.

Today the platform trades on paper only. Steps marked **Live (M9)** must be completed for
the venue chosen under D1b before live trading.

## 1. Stop new exposure

Use the [kill switch](kill-switch.md): the API, else the CLI, else SQL, else (live) revoke
the exchange key at the venue. To stop only one strategy version, hold it instead:
`POST /risk/holds` with `version_id` and `reason` (owner). A hold blocks that version's
entries and leaves everything else running. To stop the legacy account's entries for good, use
the [entry pause](entry-pause.md); it has no release.

Engaging the switch never closes positions or cancels orders. **Live (M9):** decide
separately whether to cancel working orders at the venue.

## 2. Classify

| Incident | First signs | Go to |
|---|---|---|
| Reconciliation finding | a halting alert (`order_mismatch`, `unknown_venue_order`, `holdings_mismatch`, `reconciliation_failed`) | [reconciliation runbook](reconciliation.md) |
| Stale or bad market data | `no_trade` decisions with data reasons; quality gaps | [market-data runbook](market-data.md) |
| A strategy misbehaving | a `strategy_held` alert; drift or loss breaches on `/monitoring` | §4 below |
| Database lost or corrupt | the API's `/health/ready` fails on the database | [backup and restore](backup-restore.md) |
| Credential exposure | a secret in a log, a commit, a screenshot or a message; an unknown order or login | §3 below |
| A defect in the platform | any result that does not add up and is not explained by the above | §5 below |

## 3. Credential exposure

Act on suspicion; do not wait for proof. Commands run from `services/api`.

| What may be exposed | Do this |
|---|---|
| Owner TOTP secret or device | `uv run --env-file ../../.env python -m app.cli reset-owner-mfa --username <owner>`: issues a new secret and ends all sessions |
| Owner password | Signing in also needs a TOTP code, so a password alone does not let anyone in. Change it on the web Account page (or `POST /auth/password`) (current password, new password and a fresh TOTP code); every other session ends. If the TOTP secret may also be exposed, run `reset-owner-mfa` as above first |
| An agent token | `uv run --env-file ../../.env python -m app.cli revoke-agent-token --prefix tpa_xxxxxxxx` |
| `APP_SECRET_KEY` | replace it in `.env` and restart. It encrypts the stored TOTP secret, so run `reset-owner-mfa` straight after |
| `ANTHROPIC_API_KEY` | revoke it in the provider's console, set a new one in `.env`, restart |
| `TELEGRAM_BOT_TOKEN` | revoke it with the bot's issuer, set a new one, restart the `execution` service |
| Database password | change it in PostgreSQL and `.env`, restart every service |
| **Live (M9):** exchange API key | engage the kill switch, revoke the key at the venue, check the venue's order and login history, issue a new trade-only key without withdrawal permission, restricted by IP |

Then remove the secret from wherever it leaked. If it reached a git commit, rotating it is
the fix; rewriting history does not un-leak it.

## 4. A strategy misbehaving

1. Hold the version (§1) if the monitor has not already.
2. Read its health and drift on `/monitoring`, its research task and its comparison with its
   parent version. Monitoring states associations, not causes (ADR 0011).
3. A running version is never edited. A fix is a new version that goes through the whole
   lifecycle again, including paper evidence.
4. Release the hold (`POST /risk/holds/release`, re-authenticated) only once you know why it
   tripped. Measurement restarts at the release.

## 5. A defect in the platform

1. Keep the kill switch engaged while the defect could affect orders or accounting.
2. Record what was seen: alert ids, order client ids, request ids from the logs, times in UTC.
   Do not edit append-only tables by hand; their triggers refuse it, and they are the audit
   trail.
3. Write a test that fails because of the defect before fixing it.
4. Deploy the fix, check that reconciliation passes cleanly, then release the switch.

## 6. Resume

Before releasing the kill switch (owner, re-authenticated):

- no halting alert is open, or each open one is understood and acknowledged;
- the database is up (`/health/ready`, which checks the database only);
- market data is fresh: no `dead` ingestion jobs (`python -m app.cli jobs`), and the newest
  paper decisions are not `no_trade` for data reasons ([market-data runbook](market-data.md));
- the paper account reconciles: a recent `reconciled` log line with no findings;
- **Live (M9):** positions and working orders at the venue match the platform's.

## 7. Afterwards

Write a short record: what happened, when (UTC), what was done, what was lost, and what
changes so it does not happen again. Keep it with the platform's docs. Change thresholds or
limits only through their policies (a new, audited version), never by editing rows.
