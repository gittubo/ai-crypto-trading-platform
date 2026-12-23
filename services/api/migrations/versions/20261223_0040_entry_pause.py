"""The legacy entry pause and the inert new account (plan PH-2A, revision 1.43; D-A4,
D-A5, D-A13, A17-a, A17-c).

``paper_accounts.entries_state`` says whether an account may open positions. Only ``open``
may. It moves by appending to ``paper_account_events``, one step at a time, owner only:

    open -> engaged -> draining -> in_force          (``legacy`` only; there is no way back)

* **engaged**: every new buy of the account is refused from this instant.
* **draining**: refused unless every version of the account in a paper-trading state is
  held (M2). Buys the venue had already accepted finish or expire; none is cancelled.
* **in_force**: refused while any buy of the account is open or of unknown outcome, here or
  at the venue, or a fill of one is not booked.

While an account is not ``open`` the database refuses, whatever the application does:

* a buy recorded, sent for the first time or sent again, and a new buy at the paper venue;
* a promotion into a paper-trading state (and into ``live``), as a transition record and as
  the version's own state. Moves away from live stay
  allowed on a paused account;
* on a paused account, a larger allocation and the release of a hold;
* on the ``inert`` account, any allocation and any order, sells included: it holds nothing to
  sell, and the guard on sells counts both accounts together until PH-2B. Its
  deposits and policies are refused by 0039.

The legacy account's sells, cancels, fills and all that reduces exposure are never touched.

Each of these reads the account's row ``FOR SHARE`` and a move updates it, so a buy either
commits before the pause is engaged or is refused.

``paper_account_enablements`` is the record the new account will need before it may trade
(T113). This build refuses every row: the balance (PH-4), the watchdog (PH-12) and the
acceptance (PH-13) it must be checked against do not exist yet (M8).

The downgrade drops the pause, so a database that holds strategy versions refuses it unless
Freeze Execution is engaged, every version in a paper-trading state is held, and no version
belongs to another account (M4). The
events are lost; ``audit_events`` keeps the record of who did what. After upgrading again the
account is ``open`` and the pause must be engaged again.

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ: Final = sa.DateTime(timezone=True)
PAPER_STATES: Final = "'paper_trading', 'eligible_for_review', 'approved_for_live'"
TERMINAL: Final = "'filled', 'cancelled', 'rejected', 'expired'"

# Versions of an account that trade on paper and are not held.
UNHELD: Final = f"""
    SELECT count(*) FROM strategy_versions v
    WHERE v.account_id = NEW.account_id AND v.state IN ({PAPER_STATES})
      AND (SELECT h.action FROM strategy_holds h WHERE h.version_id = v.id
           ORDER BY h.id DESC LIMIT 1) IS DISTINCT FROM 'hold'
"""  # noqa: S608 - fixed text, no input

# The register as in 0039: nothing changes it.
REGISTER_0039: Final = """
CREATE OR REPLACE FUNCTION paper_accounts_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'paper_accounts: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""

REGISTER: Final = """
CREATE OR REPLACE FUNCTION paper_accounts_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    latest paper_account_events%ROWTYPE;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        SELECT * INTO latest FROM paper_account_events
            WHERE account_id = OLD.account_id ORDER BY id DESC LIMIT 1;
        IF (NEW.account_id, NEW.accounting_model, NEW.quote_currency, NEW.venue_account,
            NEW.created_at)
           IS NOT DISTINCT FROM
           (OLD.account_id, OLD.accounting_model, OLD.quote_currency, OLD.venue_account,
            OLD.created_at)
           AND latest.from_state = OLD.entries_state
           AND latest.to_state = NEW.entries_state THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'paper_accounts: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""

EVENTS: Final = f"""
CREATE FUNCTION paper_account_events_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    account paper_accounts%ROWTYPE;
    actor_kind text;
    waiting bigint;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'paper_account_events is append-only: % is not allowed', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT kind INTO actor_kind FROM principals
        WHERE id = NEW.principal_id AND disabled_at IS NULL;
    IF actor_kind IS DISTINCT FROM 'owner' THEN
        RAISE EXCEPTION 'paper_account_events: only the owner may pause an account'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Waits for every buy that has read this row, and holds back every later one.
    SELECT * INTO account FROM paper_accounts
        WHERE account_id = NEW.account_id FOR NO KEY UPDATE;
    IF account.accounting_model IS DISTINCT FROM 'legacy' THEN
        RAISE EXCEPTION 'paper_account_events: only the legacy account is paused'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.from_state <> account.entries_state
       OR (NEW.from_state, NEW.to_state) NOT IN
          (('open', 'engaged'), ('engaged', 'draining'), ('draining', 'in_force')) THEN
        RAISE EXCEPTION 'paper_account_events: % -> % is not allowed; the account is %',
            NEW.from_state, NEW.to_state, account.entries_state
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.to_state = 'draining' THEN
        waiting := ({UNHELD});
        IF waiting > 0 THEN
            RAISE EXCEPTION 'paper_account_events: % version(s) in a paper-trading state '
                'are not held', waiting USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF NEW.to_state = 'in_force' THEN
        SELECT count(*) INTO waiting FROM orders
            WHERE account_id = NEW.account_id AND side = 'buy' AND state NOT IN ({TERMINAL});
        IF waiting > 0 THEN
            RAISE EXCEPTION 'paper_account_events: % buy(s) are open or of unknown outcome',
                waiting USING ERRCODE = 'check_violation';
        END IF;
        SELECT count(*) INTO waiting FROM paper_venue_orders
            WHERE account_id = NEW.account_id AND side = 'buy' AND status = 'open';
        IF waiting > 0 THEN
            RAISE EXCEPTION 'paper_account_events: % buy(s) are open at the venue', waiting
                USING ERRCODE = 'check_violation';
        END IF;
        SELECT count(*) INTO waiting FROM paper_venue_fills vf
            JOIN paper_venue_orders vo ON vo.client_order_id = vf.client_order_id
            WHERE vo.account_id = NEW.account_id AND vo.side = 'buy' AND NOT EXISTS (
                SELECT 1 FROM fills f JOIN paper_account_snapshots s ON s.fill_id = f.id
                JOIN orders o ON o.id = f.order_id
                WHERE f.venue_fill_id = vf.venue_fill_id
                  AND o.client_order_id = vf.client_order_id);
        IF waiting > 0 THEN
            RAISE EXCEPTION 'paper_account_events: % fill(s) of buys are not booked', waiting
                USING ERRCODE = 'check_violation';
        END IF;
        SELECT count(*) INTO waiting FROM fills f JOIN orders o ON o.id = f.order_id
            WHERE o.account_id = NEW.account_id AND o.side = 'buy' AND NOT EXISTS (
                SELECT 1 FROM paper_account_snapshots s WHERE s.fill_id = f.id);
        IF waiting > 0 THEN
            RAISE EXCEPTION 'paper_account_events: % fill(s) of buys are not booked', waiting
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
"""  # noqa: S608 - fixed text, no input

APPLY: Final = """
CREATE FUNCTION paper_account_events_apply() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE paper_accounts SET entries_state = NEW.to_state WHERE account_id = NEW.account_id;
    RETURN NULL;
END;
$$;
"""

# Locks the account's row, so a move of its state waits for this transaction and this
# transaction sees a move that came first.
STATE: Final = """
CREATE FUNCTION paper_entries_state(account text) RETURNS text
LANGUAGE sql VOLATILE AS $$
    SELECT entries_state FROM paper_accounts WHERE account_id = account FOR SHARE
$$;
"""

BUYS: Final = """
CREATE FUNCTION paper_entries_gate() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    entries text := paper_entries_state(NEW.account_id);
BEGIN
    IF entries IS DISTINCT FROM 'open' THEN
        RAISE EXCEPTION '%: account % may not buy; its entries are %',
            TG_TABLE_NAME, NEW.account_id, entries USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;
"""

ALLOCATIONS: Final = """
CREATE FUNCTION strategy_allocations_entries() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    entries text;
    before numeric;
BEGIN
    -- The table's own lock first, so the amount compared with is the newest.
    PERFORM pg_advisory_xact_lock(hashtext('paper_account'));
    entries := paper_entries_state(NEW.account_id);
    IF entries = 'open' THEN
        RETURN NEW;
    END IF;
    SELECT amount INTO before FROM strategy_allocations
        WHERE version_id = NEW.version_id ORDER BY id DESC LIMIT 1;
    IF entries IS DISTINCT FROM 'inert' AND NEW.amount <= coalesce(before, 0) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'strategy_allocations: account % takes no more capital; its entries are %',
        NEW.account_id, entries USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""

HOLDS: Final = """
CREATE FUNCTION strategy_holds_entries() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    entries text := paper_entries_state(
        (SELECT account_id FROM strategy_versions WHERE id = NEW.version_id));
BEGIN
    IF entries IN ('engaged', 'draining', 'in_force') THEN
        RAISE EXCEPTION 'strategy_holds: a hold is not released while entries are %', entries
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;
"""

# Takes no lock: no legacy sell may wait here, and nothing moves an account out of inert.
INERT_ORDERS: Final = """
CREATE FUNCTION paper_inert_gate() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF (SELECT entries_state FROM paper_accounts
        WHERE account_id = NEW.account_id) = 'inert' THEN
        RAISE EXCEPTION '%: account % is inert and takes no order', TG_TABLE_NAME, NEW.account_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;
"""

PROMOTIONS: Final = """
CREATE FUNCTION strategy_transitions_entries() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    entries text := paper_entries_state(
        (SELECT account_id FROM strategy_versions WHERE id = NEW.version_id));
BEGIN
    IF entries = 'open' OR (entries <> 'inert' AND NEW.from_state IN ('approved_for_live', 'live')
                            AND NEW.to_state <> 'live') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'strategy_transitions: no version enters % while the account''s entries '
        'are %', NEW.to_state, entries USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""

# The same rule on the version itself: a transition recorded before the pause must not be
# applied after it.
STATES: Final = """
CREATE FUNCTION strategy_versions_entries() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    entries text := paper_entries_state(NEW.account_id);
BEGIN
    IF entries = 'open' OR (entries <> 'inert' AND OLD.state IN ('approved_for_live', 'live')
                            AND NEW.state <> 'live') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'strategy_versions: no version enters % while the account''s entries '
        'are %', NEW.state, entries USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""

ENABLEMENTS: Final = """
CREATE FUNCTION paper_account_enablements_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'paper_account_enablements: no account can be enabled yet (% refused)',
        TG_OP USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""

GATES: Final = (
    ("orders_entries_insert", "INSERT ON orders", "NEW.side = 'buy'", "paper_entries_gate"),
    (
        "orders_entries_send",
        "UPDATE ON orders",
        "NEW.side = 'buy' AND NEW.submit_attempts > OLD.submit_attempts",
        "paper_entries_gate",
    ),
    (
        "paper_venue_orders_entries",
        "INSERT ON paper_venue_orders",
        "NEW.side = 'buy'",
        "paper_entries_gate",
    ),
    (
        "strategy_allocations_entries",
        "INSERT ON strategy_allocations",
        "true",
        "strategy_allocations_entries",
    ),
    (
        "strategy_holds_entries",
        "INSERT ON strategy_holds",
        "NEW.action = 'release'",
        "strategy_holds_entries",
    ),
    (
        "strategy_transitions_entries",
        "INSERT ON strategy_transitions",
        f"NEW.to_state IN ({PAPER_STATES}, 'live')",
        "strategy_transitions_entries",
    ),
    (
        "strategy_versions_state_entries",  # after the guard that asks for a transition record
        "UPDATE ON strategy_versions",
        f"NEW.state <> OLD.state AND NEW.state IN ({PAPER_STATES}, 'live')",
        "strategy_versions_entries",
    ),
    ("orders_inert", "INSERT ON orders", "true", "paper_inert_gate"),
    ("paper_venue_orders_inert", "INSERT ON paper_venue_orders", "true", "paper_inert_gate"),
)


def _states(allowed: str) -> None:
    op.drop_constraint("ck_paper_accounts_entries_state", "paper_accounts")
    op.create_check_constraint(
        "ck_paper_accounts_entries_state", "paper_accounts", f"entries_state IN ({allowed})"
    )


def _guarded(table: str) -> None:
    for name, events, scope in (
        (f"{table}_guard_rows", "INSERT OR UPDATE OR DELETE", "ROW"),
        (f"{table}_no_truncate", "TRUNCATE", "STATEMENT"),
    ):
        op.execute(
            f"CREATE TRIGGER {name} BEFORE {events} ON {table} "
            f"FOR EACH {scope} EXECUTE FUNCTION {table}_guard()"
        )


def upgrade() -> None:
    _states("'open', 'inert', 'engaged', 'draining', 'in_force'")
    op.create_table(
        "paper_account_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "account_id",
            sa.String(32),
            sa.ForeignKey("paper_accounts.account_id", name="fk_paper_account_events_account"),
            nullable=False,
        ),
        sa.Column("from_state", sa.String(12), nullable=False),
        sa.Column("to_state", sa.String(12), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_paper_account_events_principal"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        # Each step happens once.
        sa.UniqueConstraint("account_id", "to_state", name="uq_paper_account_events_step"),
        sa.CheckConstraint(
            "char_length(btrim(reason)) BETWEEN 1 AND 2000", name="ck_paper_account_events_reason"
        ),
    )
    op.create_table(
        "paper_account_enablements",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "account_id",
            sa.String(32),
            sa.ForeignKey("paper_accounts.account_id", name="fk_paper_account_enablements_account"),
            nullable=False,
        ),
        sa.Column(
            "risk_policy_id",
            sa.BigInteger(),
            sa.ForeignKey("risk_policies.id", name="fk_paper_account_enablements_policy"),
            nullable=False,
        ),
        sa.Column("opening_balance", sa.Numeric(), nullable=False),
        sa.Column("watchdog_ping_at", TZ, nullable=False),
        sa.Column("silence_alert_received", sa.Boolean(), nullable=False),
        sa.Column("reauthenticated_at", TZ, nullable=False),
        sa.Column(
            "principal_id",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_paper_account_enablements_principal"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("account_id", name="uq_paper_account_enablements_account"),
        sa.CheckConstraint("opening_balance > 0", name="ck_paper_account_enablements_balance"),
        sa.CheckConstraint("silence_alert_received", name="ck_paper_account_enablements_attested"),
    )
    for function in (
        REGISTER,
        EVENTS,
        APPLY,
        STATE,
        BUYS,
        ALLOCATIONS,
        HOLDS,
        PROMOTIONS,
        STATES,
        INERT_ORDERS,
        ENABLEMENTS,
    ):
        op.execute(function)
    _guarded("paper_account_events")
    _guarded("paper_account_enablements")
    op.execute(
        "CREATE TRIGGER paper_account_events_apply AFTER INSERT ON paper_account_events "
        "FOR EACH ROW EXECUTE FUNCTION paper_account_events_apply()"
    )
    for name, event, when, function in GATES:
        op.execute(
            f"CREATE TRIGGER {name} BEFORE {event} FOR EACH ROW "
            f"WHEN ({when}) EXECUTE FUNCTION {function}()"
        )


def _safe_to_drop() -> None:
    """M4: without the pause, only the freeze and the holds stop the account buying."""
    conn = op.get_bind()
    op.execute(
        "LOCK TABLE strategy_versions, strategy_holds, kill_switch_events, orders, "
        "paper_venue_orders, strategy_allocations, paper_account_events IN ACCESS EXCLUSIVE MODE"
    )
    if not conn.scalar(sa.text("SELECT count(*) FROM strategy_versions")):
        return
    others = conn.scalar(
        sa.text("SELECT count(*) FROM strategy_versions WHERE account_id <> 'legacy'")
    )
    if others:
        raise RuntimeError(
            f"{others} version(s) belong to another account than legacy, which only this "
            "revision keeps from trading"
        )
    frozen = conn.scalar(sa.text("SELECT action FROM kill_switch_events ORDER BY id DESC LIMIT 1"))
    if frozen != "engage":
        raise RuntimeError("engage Freeze Execution before dropping the entry pause")
    unheld = conn.scalar(sa.text(UNHELD.replace("v.account_id = NEW.account_id", "true")))
    if unheld:
        raise RuntimeError(
            f"{unheld} version(s) in a paper-trading state are not held; hold them before "
            "dropping the entry pause"
        )


def downgrade() -> None:
    _safe_to_drop()
    for name, event, _, _ in GATES:
        op.execute(f"DROP TRIGGER {name} ON {event.split()[-1]}")
    op.drop_table("paper_account_enablements")
    # The state goes back to what 0039 knows, with its guard put back afterwards.
    op.execute("DROP TRIGGER paper_accounts_guard_rows ON paper_accounts")
    op.execute("UPDATE paper_accounts SET entries_state = 'open' WHERE account_id = 'legacy'")
    _states("'open', 'inert'")
    op.execute(REGISTER_0039)
    op.execute(
        "CREATE TRIGGER paper_accounts_guard_rows BEFORE INSERT OR UPDATE OR DELETE "
        "ON paper_accounts FOR EACH ROW EXECUTE FUNCTION paper_accounts_guard()"
    )
    op.drop_table("paper_account_events")
    for function in (
        "paper_account_enablements_guard",
        "paper_inert_gate",
        "strategy_versions_entries",
        "strategy_transitions_entries",
        "strategy_holds_entries",
        "strategy_allocations_entries",
        "paper_entries_gate",
        "paper_account_events_apply",
        "paper_account_events_guard",
    ):
        op.execute(f"DROP FUNCTION {function}()")
    op.execute("DROP FUNCTION paper_entries_state(text)")
