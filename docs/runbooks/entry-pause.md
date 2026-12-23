# Runbook: pause of the legacy account's entries (A17)

The pause stops the `legacy` paper account from opening new positions. It is one way: nothing
releases it until the transfer milestone. It is separate from the kill switch (Freeze
Execution), which stops both accounts and can be released.

Everything here is paper. The new account, `protective_halt`, stays closed throughout: the
database refuses every buy, deposit, allocation and enablement for it.

## What it does

| | Legacy account while paused |
|---|---|
| New buys | refused by the executor, the venue adapter and the database |
| A buy recorded but never sent | withdrawn by the next pass (`cancelled`, reason `entries_paused`) |
| A sent buy the venue confirms it never received | closed (`rejected`, reason `not_placed`); never sent again |
| A buy the venue had accepted | left to finish or expire; its fills booked after the pause are labelled `pre-pause commitment` |
| A buy being sent at that instant | refused by the venue (`rejected`, reason "the account's entries are paused") |
| Stops, exits, take-profits, reconciliation | unchanged |
| Holds on its versions | placed on every version in a paper-trading state; not released |
| Allocations | may go down, not up |
| Promotion into a paper-trading state | refused |

Its positions show as `legacy_managed`: their stops still work, but protective halt does not
manage them. The `unprotected_position` alert still fires when a stop is missing.

## Before engaging

1. The release with migrations `0039` and `0040` is deployed and the worker is running. Stop
   the worker and the API before migrating: the migration locks every trading table.
   The same holds for `0041` to `0043`, for a second reason: from `0041` the locks are per
   account, so a process of the older release does not wait for one of the newer, and both
   could approve against the same risk limit. Stop every old process first, migrate, then start
   the new release. To go back, stop everything and take code and schema back together.
2. No alert is halting ([reconciliation](reconciliation.md)). A halt does not block the pause,
   but uncertain orders delay the end of the drain.

## Engage

On the Risk page, or `POST /risk/entry-pause/engage` with `reason`, `password` and a fresh
`totp_code`. Owner only. In one transaction it records the pause, holds every legacy version in
a paper-trading state that is not held yet (reason "entries paused (A17)"), and starts the
drain. Engaging again changes nothing.

There is deliberately no CLI or SQL route. To stop entries at once when the API is down, use
the [kill switch](kill-switch.md).

## Wait for the drain

`GET /risk/entry-pause`, or the Risk page, shows:

- `buys_working`: legacy buys that are open or whose outcome is unknown;
- `fills_unbooked`: fills of buys not yet booked to the account.

Both reach 0 through the worker's ordinary passes. If `buys_working` stays above 0, look at the
order on the Paper page. An order the venue cannot answer for stays unknown and keeps the drain
open on purpose: resolve the venue or the alert, never the row.

## Declare in force

On the Risk page, or `POST /risk/entry-pause/declare` with the same three fields. It is refused
with 409, spending no code, while either figure is above 0. The database checks again.

## Check

- `GET /risk/entry-pause` says `in_force`.
- Reports and verdicts of legacy versions show "entries paused (A17) since <date>".
- `GET /execution/protection` shows every legacy position as `legacy_managed`.

## Roll back

The code and the schema roll back **together**, with the worker stopped. Old code does not know
the pause, so never run it against a paused account.

1. Engage the kill switch and leave it engaged.
2. Hold every legacy version in a paper-trading state.
3. Stop the worker and the API.
4. Take a [backup](backup-restore.md).
5. Downgrade the schema to the revision before `0040` (or before `0039`), then deploy the
   matching code.

The downgrade refuses when the kill switch is off, when a version in a paper-trading state is
not held, or when any version or record belongs to the new account. **New drafts go to the new
account, so a draft created after deployment blocks the downgrade.** Do not delete rows to get
past the refusal: treat it as a decision to fix forward.

**The downgrade drops the pause's own records.** The `audit_events` rows
`risk.entry_pause_engaged` and `risk.entry_pause_in_force` remain. After upgrading again the
account is open: engage the pause again before releasing the kill switch or any hold.
