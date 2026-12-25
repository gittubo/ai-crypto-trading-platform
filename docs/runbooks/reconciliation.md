# Runbook: reconciliation findings

The execution worker (`python -m app.execution.worker run`, compose service `execution`)
reconciles once a minute (ADR 0010 §11). The venue is authoritative for orders, fills and
holdings (CLAUDE.md §8). Reconciliation **only reports**: it never cancels, re-sends or sells
to make a finding go away. Fixing a finding is the owner's decision.

Today the venue is the paper venue. Sections marked **Live (M9)** must be completed for the
real venue chosen under D1b before live trading; until then they describe intent only.

## Where findings appear

- `GET /risk/alerts` (owner) lists alerts, newest first, with `halted` and the open count;
  `?open_only=true` shows only open ones. The web page `/risk` shows the same.
- Telegram, if `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set (ADR 0010 §12).
- The worker's structured logs: `reconciled` with `synced` and `findings` counts.

A finding seen again while its alert is open adds an occurrence to that alert instead of a
new one.

## What each finding means and what to do

| Kind | Halts new orders | Meaning |
|---|---|---|
| `order_mismatch` | yes | The venue's report of one of our orders does not add up (for example more filled than ordered) |
| `unknown_venue_order` | yes | The venue is working an order we never recorded |
| `holdings_mismatch` | yes | Our fills and the venue's holdings differ after a re-sync |
| `reconciliation_failed` | yes | A pass could not finish; only the exception type is recorded |
| `unprotected_position` | no (warning) | A position held past a 10-minute grace has no working stop |
| `protection_failed` | yes, except protective actions | A protective stop could not be placed or confirmed active |
| `stop_gapped` | no (warning) | A stop filled below its stop price |

A halting alert stops every new order through the same gate as the kill switch until the
owner acknowledges it. Positions and working orders are left as they are. While the only
open halting alerts are `stale_valuation` or `protection_failed`, deterministic protective
actions still go through: a stop for confirmed holdings no working stop covers, and an exit
for what no working order offers (ADR 0010 §10a). Every other halting alert, and the kill
switch, stops those too.

`GET /execution/protection` (owner) says per instrument whether the confirmed holding is
`protected`, `pending`, `unprotected` or `unverified`. It says `protected` only when
working stops the venue has acknowledged cover all of it.

### `order_mismatch`

1. Read the alert's detail: it names the client order id and what disagreed.
2. Compare `GET /execution/orders` and `GET /execution/fills` with the venue's own record of
   that client order id. **Live (M9):** in the venue's console or order history.
3. If the venue's record is right and ours is wrong, that is a defect: keep the kill switch
   engaged ([kill-switch runbook](kill-switch.md)) and record it as an incident. Do not edit
   the `orders` or `fills` tables by hand; they are the audit trail.
4. Acknowledge only once you understand it. If the next pass still sees it, it is raised again.

### `unknown_venue_order`

The executor records every order before sending it, so this is not a race. On the paper
venue it means a defect. **Live (M9):** it can also mean someone or something else is using
the account or the key.

1. Engage the kill switch.
2. Find the order in the venue's console. If it was not placed by this platform, revoke the
   API key at the venue now and treat the key as compromised
   ([incident response](incident-response.md)).
3. Decide whether to cancel it at the venue yourself. The platform does not.

### `holdings_mismatch`

The pass already re-synced working orders and compared again, so a fill landing between
the two reads is ruled out.

1. Compare the alert's two quantities with the venue's balance for that asset.
2. Look for fills the platform missed (an order that filled after being recorded as
   cancelled, a partial fill) or balance changes made outside the platform (a deposit, a
   manual trade, a fee charged in the base asset).
3. **Live (M9):** a manual trade or a transfer in the account explains a difference but also
   breaks the platform's exposure arithmetic. Keep the platform's account separate from any
   account traded by hand.
4. Keep trading halted until the cause is known.

### `reconciliation_failed`

1. Check the worker's logs around the alert time for the error type.
2. Usual causes: the database is unreachable, or the venue is down or rate-limiting.
   **Live (M9):** check the venue's status page and whether the key was revoked or expired.
3. Acknowledge once a later pass completes (a `reconciled` log line with no new failure).

### `unprotected_position`

A warning: nothing halts. A stop may have been cancelled, rejected, or not yet placed.

1. Check `GET /execution/orders` for the instrument's stop order and its status.
2. If the stop was rejected (for example by the venue's price rules), decide whether to
   close the position yourself. The platform does not close it for you.

### `protection_failed`

Critical. A stop the platform tried to place was refused or rejected, its outcome is
unknown, a lookup did not show it open, or the venue's open orders or holdings disagreed
with ours before it was placed. The alert's subject names the instrument; its detail says
which. `GET /execution/protection` shows the instrument as `unverified` (or `unprotected`
after a rejection) while the alert is open.

1. Treat the position as unprotected until the venue shows otherwise. **Live (M9):** check
   the venue's open orders for the instrument now.
2. A rejection is not retried automatically. Read why the venue refused (the order's
   `reject_reason`). If the cause is gone, acknowledge: the next pass places a new stop for
   the uncovered quantity, at the approved stop price. If it is not, decide whether to close
   the position yourself.
3. A disagreement with the venue is a reconciliation problem: follow the matching section
   above. The platform places nothing on state it cannot trust.
4. An unknown outcome is looked up, never resent blindly. If the venue was unreachable,
   check its status (**Live (M9):** and the key) and acknowledge once a lookup has answered.
5. Acknowledging records that you have looked. If the next attempt fails, it is raised
   again.

### `stop_gapped`

A warning: nothing halts. The market opened beyond the stop, and the stop filled at the next
available price, below its stop price. The loss is larger than the approved risk.

1. Read the fill in `GET /execution/fills`. Realised PnL already shows the loss.
2. Nothing to repair: the platform does not re-enter or compensate. Consider whether the
   instrument's gap risk belongs in the strategy's review.

## Passes that overlap

**The `pass_stuck` alert** (critical, does not halt) means one pass has held the account's lock
for 5 minutes or more. **Nothing runs for that account, stops included**, and other accounts
may be waiting for it too. Follow the steps below. It is raised again each minute while the
pass hangs, so acknowledge it once the worker is running normally. No alert comes when the
worker itself has stopped.

In the worker's log, `account_pass_overlapped` means another pass
already held the account's lock, so this one skipped the account (ADR 0010 §13). `once`
prints the same as `overlapped`. Now and then, for example when you run `once` beside the
worker, it is harmless.

If it repeats every minute, or the alert is open, a pass is hanging or its process is cut off:

1. Look for a second execution process and stop it.
2. Restart the execution worker. Its connection closes and the database frees the lock.
3. If the warning still repeats, find the session that has the lock and end it. It should be
   one that belongs to no running process. Use the account the log line names in place of
   `legacy`:

   ```sql
   SELECT a.pid, a.client_addr, a.backend_start, a.state
   FROM pg_locks l JOIN pg_stat_activity a USING (pid)
   WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
     AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
     AND l.objid = CAST(CAST(hashtext('execution_cycle:legacy') AS bigint) & 4294967295 AS oid);
   -- then, with the pid found:
   SELECT pg_terminate_backend(<pid>);
   ```

`PassLockLostError` in a failed job means the pass lost the connection that held its lock and
sent nothing after it noticed; it looks before every send. The next pass carries on.

## Acknowledging

`POST /risk/alerts/{id}/acknowledge` with a `note`, `password` and a fresh `totp_code`,
owner only. Acknowledging records that you have looked; it does not record that the
problem is gone.

## Live (M9) items still to write

- The venue's console paths for orders, fills, balances and API keys.
- How to export the venue's trade history for a date range, to compare with `fills`.
- The venue's rate limits and maintenance windows, which make passes fail.
- A recorded drill on the venue's test environment for each halting kind.
