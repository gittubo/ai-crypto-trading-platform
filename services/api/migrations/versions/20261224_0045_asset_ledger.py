"""The asset ledger of ``protective_halt`` accounts (plan PH-4; design §3, D-A2, D-A9, A17-f).

* ``asset_ledger_entries``: every movement of every asset, append-only. A balance is their
  sum and is stored nowhere. A fill's entries are written by the database when the fill is
  recorded, and no entry that names a fill may say anything else. Every other entry belongs
  to an owner's action.
* ``asset_ledger_actions``: what the owner did, and why. Each names one successful
  re-authentication of that owner, at most five minutes old and used by no other action of
  the ledger (T99). That it was given for this action is the service's rule: this guard stops
  mistakes, not a process that can write audit events of its own.
  Entries and releases must be written in the action's own transaction, so nothing can be
  added to it afterwards.
* ``asset_ledger_freezes``: an asset, or the account, whose balance is not explained (design
  §5, rows 11 to 14). Never deleted; ended once, by the owner. These are the inputs of the
  entry gate (PH-7) and of the halt matrix (PH-9). Nothing acts on them yet.
* ``asset_ledger_checks``: when each account was last checked, and with what result.

The model is part of a foreign key in each table, so no row can belong to a ``legacy``
account. ``paper_venue_cash`` takes a second source, ``enrolment``: the money of an opening
balance the ledger records. An ``inert`` account still takes neither, nor any entry of the
owner's.

The downgrade refuses while there is an entry, an action or a freeze, or an open alert of a
new kind. The older constraint on alert kinds comes back unvalidated if closed ones are kept.

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "0045"
down_revision: str | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENTRIES: Final = "asset_ledger_entries"
ACTIONS: Final = "asset_ledger_actions"
FREEZES: Final = "asset_ledger_freezes"
CHECKS: Final = "asset_ledger_checks"
CASH: Final = "paper_venue_cash"
MODEL_KEY: Final = "uq_paper_accounts_model"
FINITE: Final = "> '-Infinity' AND {0} < 'Infinity'"  # NaN sorts above Infinity

ALERTS_0037: Final = (
    "('order_mismatch', 'critical', true), ('unknown_venue_order', 'critical', true), "
    "('holdings_mismatch', 'critical', true), ('reconciliation_failed', 'critical', true), "
    "('unprotected_position', 'warning', false), ('strategy_held', 'warning', false), "
    "('monitoring_unconfigured', 'warning', false), ('stale_valuation', 'critical', true), "
    "('protection_failed', 'critical', true), ('stop_gapped', 'warning', false)"
)
ALERTS: Final = (
    ALERTS_0037 + ", ('ledger_freeze', 'critical', false), "
    "('ledger_unchecked', 'critical', false), "
    "('snapshot_inconclusive', 'warning', false)"
)

APPEND_ONLY: Final = """
CREATE FUNCTION asset_ledger_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""

ACTIONS_GUARD: Final = """
CREATE FUNCTION asset_ledger_actions_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    proof audit_events%ROWTYPE;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM principals WHERE id = NEW.principal_id
                   AND kind = 'owner' AND disabled_at IS NULL) THEN
        RAISE EXCEPTION 'asset_ledger_actions: only the owner may act on the ledger'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO proof FROM audit_events WHERE id = NEW.reauth_id;
    IF proof.action IS DISTINCT FROM 'auth.reauth_succeeded'
       OR proof.payload ->> 'principal_id' IS DISTINCT FROM NEW.principal_id::text THEN
        RAISE EXCEPTION 'asset_ledger_actions: % is not a re-authentication of this owner',
            NEW.reauth_id USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF proof.occurred_at NOT BETWEEN clock_timestamp() - interval '5 minutes'
                             AND clock_timestamp() THEN
        RAISE EXCEPTION 'asset_ledger_actions: the re-authentication has expired'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.created_at := clock_timestamp();
    NEW.made_in := txid_current();
    RETURN NEW;
END;
$$;
"""

# What a fill moves (design §3.2, §3.6). A product of two numerics is exact.
LEGS: Final = """
CREATE FUNCTION asset_ledger_legs(fill bigint)
RETURNS TABLE (account_id varchar, source text, cause text, asset text, amount numeric)
LANGUAGE sql STABLE AS $$
    WITH f AS (
        SELECT f.account_id, f.quantity, f.quantity * f.price AS notional, f.fee,
               f.fee_currency, split_part(o.instrument, '-', 1) AS base,
               split_part(o.instrument, '-', 2) AS quote,
               CASE o.side WHEN 'buy' THEN 1 ELSE -1 END AS sign
        FROM fills f JOIN orders o ON o.id = f.order_id WHERE f.id = fill
    )
    SELECT account_id, 'fill', 'trade', base, sign * quantity FROM f
    UNION ALL
    SELECT account_id, 'fill', 'trade', quote, -sign * notional FROM f
    UNION ALL
    SELECT account_id, 'fee', CASE fee_currency WHEN quote THEN 'quote_fee'
               WHEN base THEN 'base_fee' ELSE 'third_asset_fee' END, fee_currency, -fee
    FROM f WHERE fee <> 0
$$;
"""

BOOK: Final = f"""
CREATE FUNCTION asset_ledger_book_fill() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO {ENTRIES} (account_id, source, cause, asset, amount, standing, fill_id)
        SELECT l.account_id, l.source, l.cause, l.asset, l.amount, 'platform', NEW.id
        FROM asset_ledger_legs(NEW.id) l JOIN paper_accounts a ON a.account_id = l.account_id
        WHERE a.accounting_model = 'protective_halt';
    RETURN NULL;
END;
$$;
"""  # noqa: S608 - fixed text, no input

ENTRIES_GUARD: Final = f"""
CREATE FUNCTION asset_ledger_entries_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    act {ACTIONS}%ROWTYPE;
    owner paper_accounts%ROWTYPE;
    wanted text;
BEGIN
    NEW.created_at := clock_timestamp();
    IF NEW.source IN ('fill', 'fee') THEN
        IF NOT EXISTS (
            SELECT 1 FROM asset_ledger_legs(NEW.fill_id) l
            WHERE (l.account_id, l.source, l.cause, l.asset, l.amount)
                = (NEW.account_id, NEW.source, NEW.cause, NEW.asset, NEW.amount)
        ) THEN
            RAISE EXCEPTION '{ENTRIES}: the entry is not what fill % moved', NEW.fill_id
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    SELECT * INTO act FROM {ACTIONS} WHERE id = NEW.action_id;
    wanted := CASE WHEN NEW.source = 'enrolment' THEN 'enrolment'
                   WHEN NEW.cause = 'reclassified' THEN 'reclassification'
                   WHEN NEW.cause IN ('external_trade', 'external_fee') THEN 'external_fill'
                   ELSE 'movement' END;
    IF act.account_id IS DISTINCT FROM NEW.account_id OR act.kind IS DISTINCT FROM wanted
       OR act.made_in IS DISTINCT FROM txid_current() THEN
        RAISE EXCEPTION '{ENTRIES}: the entry needs the owner''s own % action, made with it',
            wanted USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF wanted = 'external_fill' AND (NEW.standing <> 'unmanaged'
            OR coalesce(btrim(NEW.venue_ref), '') = '') THEN
        RAISE EXCEPTION '{ENTRIES}: what another trader did is unmanaged'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO owner FROM paper_accounts WHERE account_id = NEW.account_id;
    IF owner.entries_state = 'inert' THEN
        RAISE EXCEPTION '{ENTRIES}: account % takes no balance until it is enabled',
            NEW.account_id USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.source = 'enrolment' THEN
        IF NEW.asset IS DISTINCT FROM owner.quote_currency OR NEW.asset IS DISTINCT FROM (
            SELECT p.body ->> 'quote_currency' FROM risk_policies p
            WHERE p.account_id = NEW.account_id AND p.environment = 'paper'
            ORDER BY p.version DESC LIMIT 1
        ) THEN
            RAISE EXCEPTION '{ENTRIES}: account % is enrolled in the currency of its register '
                'and of its risk policy, not %', NEW.account_id, NEW.asset
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
"""  # noqa: S608 - fixed text, no input

# Reclassifying says whose a balance is: what is unmanaged, or part of it, becomes the
# platform's. It never changes how much there is.
RECLASSIFIED: Final = f"""
CREATE FUNCTION asset_ledger_reclassified() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    moved numeric;
    rest numeric;
BEGIN
    IF EXISTS (SELECT 1 FROM {ENTRIES} WHERE action_id = NEW.action_id
               GROUP BY asset HAVING sum(amount) <> 0) THEN
        RAISE EXCEPTION '{ENTRIES}: a reclassification may not change a balance'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT coalesce(sum(amount) FILTER (WHERE action_id = NEW.action_id), 0),
           coalesce(sum(amount), 0) INTO moved, rest
        FROM {ENTRIES} WHERE account_id = NEW.account_id AND asset = NEW.asset
        AND standing = 'unmanaged';
    IF NOT (moved < 0 AND rest >= 0 OR moved > 0 AND rest <= 0) THEN
        RAISE EXCEPTION '{ENTRIES}: only what is unmanaged can be reclassified'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$;
"""  # noqa: S608 - fixed text, no input

FREEZES_GUARD: Final = f"""
CREATE FUNCTION asset_ledger_freezes_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    ending CONSTANT text[] := '{{release_action_id, released_at, accounting_model}}';
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.release_action_id IS NOT NULL OR NEW.released_at IS NOT NULL THEN
            RAISE EXCEPTION '{FREEZES}: a freeze starts in force'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    -- A generated column is not computed yet in NEW.
    IF OLD.released_at IS NOT NULL OR to_jsonb(NEW) - ending IS DISTINCT FROM
           to_jsonb(OLD) - ending THEN
        RAISE EXCEPTION '{FREEZES}: a freeze never changes; it is released, once'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM {ACTIONS} WHERE id = NEW.release_action_id
                   AND account_id = NEW.account_id AND kind = 'release'
                   AND made_in = txid_current()) THEN
        RAISE EXCEPTION '{FREEZES}: only the owner''s own release action ends a freeze'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.released_at := clock_timestamp();
    RETURN NEW;
END;
$$;
"""  # noqa: S608 - fixed text, no input

CASH_EDIT: Final = (
    "    RETURN NEW;\n",
    f"""    IF NEW.source = 'enrolment' AND NOT EXISTS (
        SELECT 1 FROM {ENTRIES} e WHERE e.id = NEW.ledger_entry_id AND e.source = 'enrolment'
        AND (e.account_id, e.asset, e.amount) = (NEW.account_id, NEW.asset, NEW.amount)
    ) THEN
        RAISE EXCEPTION 'paper_venue_cash: no enrolment in the ledger says so'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
""",  # noqa: S608 - fixed text, no input
)

FUNCTIONS: Final = (
    "asset_ledger_freezes_guard()",
    "asset_ledger_reclassified()",
    "asset_ledger_entries_guard()",
    "asset_ledger_book_fill()",
    "asset_ledger_legs(bigint)",
    "asset_ledger_actions_guard()",
    "asset_ledger_append_only()",
)


def _account(table: str) -> tuple[sa.schema.SchemaItem, ...]:
    """The account, which must be a ``protective_halt`` one (D-A9)."""
    return (
        sa.Column("account_id", sa.String(32), nullable=False),
        sa.Column(
            "accounting_model",
            sa.String(20),
            sa.Computed("'protective_halt'", persisted=True),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "accounting_model"],
            ["paper_accounts.account_id", "paper_accounts.accounting_model"],
            name=f"fk_{table}_account_model",
        ),
    )


def _now(name: str) -> sa.Column[object]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=sa.text("clock_timestamp()"),
        nullable=False,
    )


def _trigger(name: str, when: str, table: str, function: str, each: str = "ROW") -> None:
    op.execute(
        f"CREATE TRIGGER {name} {when} ON {table} FOR EACH {each} EXECUTE FUNCTION {function}()"
    )


def _edit_cash_guard(old: str, new: str) -> None:
    body = op.get_bind().scalar(
        sa.text("SELECT pg_get_functiondef(CAST('paper_venue_cash_guard' AS regproc))")
    )
    if body.count(old) != 1:
        raise RuntimeError("paper_venue_cash_guard() is not the function this migration knows")
    op.execute(body.replace(old, new))


def _alert_kinds(kinds: str, *, validate: bool) -> None:
    op.drop_constraint("ck_alerts_kind", "alerts", type_="check")
    op.execute(
        f"ALTER TABLE alerts ADD CONSTRAINT ck_alerts_kind CHECK ((kind, severity, halts) "
        f"IN ({kinds})){'' if validate else ' NOT VALID'}"
    )


def _create_tables() -> None:
    op.create_table(
        ACTIONS,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        *_account(ACTIONS),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("principal_id", sa.BigInteger(), sa.ForeignKey("principals.id"), nullable=False),
        sa.Column("reauth_id", sa.Uuid(), sa.ForeignKey("audit_events.id"), nullable=False),
        sa.Column("made_in", sa.BigInteger(), nullable=False),
        _now("created_at"),
        sa.UniqueConstraint("reauth_id", name=f"uq_{ACTIONS}_reauth"),
        sa.CheckConstraint(
            "kind IN ('enrolment', 'movement', 'external_fill', 'reclassification', 'release')",
            name=f"ck_{ACTIONS}_kind",
        ),
        sa.CheckConstraint(
            "length(btrim(reason)) BETWEEN 1 AND 2000 AND length(evidence) <= 500 "
            "AND (kind <> 'movement' OR btrim(evidence) <> '')",
            name=f"ck_{ACTIONS}_text",
        ),
    )
    op.create_table(
        ENTRIES,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        *_account(ENTRIES),
        sa.Column("asset", sa.String(64), nullable=False),
        # No scale: a price times a quantity keeps every digit.
        sa.Column("amount", sa.Numeric(), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("cause", sa.String(20), nullable=False),
        sa.Column("standing", sa.String(10), nullable=False),
        sa.Column("fill_id", sa.BigInteger(), sa.ForeignKey("fills.id"), nullable=True),
        sa.Column("action_id", sa.BigInteger(), sa.ForeignKey(f"{ACTIONS}.id"), nullable=True),
        sa.Column("venue_ref", sa.String(200), nullable=True),
        _now("created_at"),
        sa.CheckConstraint(
            f"amount <> 0 AND amount {FINITE.format('amount')}", name=f"ck_{ENTRIES}_amount"
        ),
        # Whatever a venue may call an asset: one that no entry could name would stay frozen.
        sa.CheckConstraint("asset ~ '^[A-Za-z0-9._-]{1,64}$'", name=f"ck_{ENTRIES}_asset"),
        sa.CheckConstraint(
            "(source, cause) IN (('enrolment', 'opening_balance'), ('fill', 'trade'), "
            "('fee', 'quote_fee'), ('fee', 'base_fee'), ('fee', 'third_asset_fee'), "
            "('transfer', 'deposit'), ('transfer', 'withdrawal'), "
            "('adjustment', 'external_trade'), ('adjustment', 'external_fee'), "
            "('adjustment', 'venue_correction'), ('adjustment', 'fee_correction'), "
            "('adjustment', 'reclassified'), ('adjustment', 'other'))",
            name=f"ck_{ENTRIES}_cause",
        ),
        sa.CheckConstraint(
            "CASE WHEN cause IN ('opening_balance', 'deposit') THEN amount > 0 "
            "WHEN cause = 'withdrawal' THEN amount < 0 ELSE true END",
            name=f"ck_{ENTRIES}_sign",
        ),
        sa.CheckConstraint(
            "standing = 'platform' OR (standing = 'unmanaged' "
            "AND source IN ('transfer', 'adjustment'))",
            name=f"ck_{ENTRIES}_standing",
        ),
        sa.CheckConstraint(
            "(source IN ('fill', 'fee')) = (fill_id IS NOT NULL) "
            "AND (fill_id IS NULL) = (action_id IS NOT NULL)",
            name=f"ck_{ENTRIES}_origin",
        ),
        sa.UniqueConstraint("fill_id", "source", "asset", name=f"uq_{ENTRIES}_fill"),
    )
    op.create_index(f"ix_{ENTRIES}_account", ENTRIES, ["account_id", "asset"])
    op.create_index(f"ix_{ENTRIES}_action", ENTRIES, ["action_id"])
    op.create_index(
        f"uq_{ENTRIES}_enrolment",
        ENTRIES,
        ["account_id"],
        unique=True,
        postgresql_where=sa.text("source = 'enrolment'"),
    )
    op.create_index(
        f"uq_{ENTRIES}_venue_ref",
        ENTRIES,
        ["account_id", "venue_ref", "asset", "cause"],
        unique=True,
        postgresql_where=sa.text("venue_ref IS NOT NULL"),
    )
    op.create_index(  # one movement explains one amount of one asset
        f"uq_{ENTRIES}_movement",
        ENTRIES,
        ["action_id"],
        unique=True,
        postgresql_where=sa.text(
            "cause IN ('deposit', 'withdrawal', 'venue_correction', 'fee_correction', 'other')"
        ),
    )
    op.create_table(
        FREEZES,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        *_account(FREEZES),
        sa.Column("scope", sa.String(10), nullable=False),
        sa.Column("reason", sa.String(30), nullable=False),
        sa.Column("asset", sa.String(64), nullable=True),
        sa.Column("key", sa.String(200), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        _now("opened_at"),
        sa.Column(
            "release_action_id", sa.BigInteger(), sa.ForeignKey(f"{ACTIONS}.id"), nullable=True
        ),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "scope = 'account' OR (scope = 'asset' AND asset IS NOT NULL)",
            name=f"ck_{FREEZES}_scope",
        ),
        sa.CheckConstraint(
            "reason IN ('unexplained_difference', 'unmanaged_balance', 'unknown_fill', "
            "'unknown_venue_order', 'unmatched_transfer')",
            name=f"ck_{FREEZES}_reason",
        ),
        sa.CheckConstraint(
            "(release_action_id IS NULL) = (released_at IS NULL)", name=f"ck_{FREEZES}_release"
        ),
        sa.UniqueConstraint("release_action_id", name=f"uq_{FREEZES}_release_action"),
    )
    op.create_index(
        f"uq_{FREEZES}_open",
        FREEZES,
        # An asset that becomes cash gets an account freeze beside its own.
        ["account_id", "reason", "key", "scope"],
        unique=True,
        postgresql_where=sa.text("released_at IS NULL"),
    )
    op.create_table(
        CHECKS,
        *_account(CHECKS),
        sa.Column("result", sa.String(20), nullable=False),
        sa.Column("inconclusive_in_a_row", sa.Integer(), nullable=False),
        _now("checked_at"),
        sa.PrimaryKeyConstraint("account_id"),
        sa.CheckConstraint(
            "result IN ('exact', 'frozen', 'inconclusive') AND inconclusive_in_a_row >= 0 "
            "AND (result = 'inconclusive') = (inconclusive_in_a_row > 0)",
            name=f"ck_{CHECKS}_result",
        ),
    )


def upgrade() -> None:
    op.create_unique_constraint(MODEL_KEY, "paper_accounts", ["account_id", "accounting_model"])
    _create_tables()
    for function in (
        APPEND_ONLY,
        ACTIONS_GUARD,
        LEGS,
        BOOK,
        ENTRIES_GUARD,
        RECLASSIFIED,
        FREEZES_GUARD,
    ):
        op.execute(function)
    for table in (ACTIONS, ENTRIES):
        _trigger(f"{table}_guard_rows", "BEFORE INSERT", table, f"{table}_guard")
        _trigger(f"{table}_no_change", "BEFORE UPDATE OR DELETE", table, "asset_ledger_append_only")
    _trigger(
        f"{FREEZES}_guard_rows", "BEFORE INSERT OR UPDATE", FREEZES, "asset_ledger_freezes_guard"
    )
    _trigger(f"{FREEZES}_no_delete", "BEFORE DELETE", FREEZES, "asset_ledger_append_only")
    for table in (ACTIONS, ENTRIES, FREEZES):
        _trigger(
            f"{table}_no_truncate",
            "BEFORE TRUNCATE",
            table,
            "asset_ledger_append_only",
            "STATEMENT",
        )
    op.execute(
        f"CREATE CONSTRAINT TRIGGER {ENTRIES}_reclassified AFTER INSERT ON {ENTRIES} "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.cause = 'reclassified') "
        "EXECUTE FUNCTION asset_ledger_reclassified()"
    )
    # A fill recorded before this migration in such an account has its entries too. None
    # exists: the only such account is inert.
    op.execute(
        f"INSERT INTO {ENTRIES} (account_id, source, cause, asset, amount, standing, fill_id) "  # noqa: S608
        "SELECT l.account_id, l.source, l.cause, l.asset, l.amount, 'platform', f.id "
        "FROM fills f JOIN paper_accounts a ON a.account_id = f.account_id "
        "CROSS JOIN LATERAL asset_ledger_legs(f.id) l "
        "WHERE a.accounting_model = 'protective_halt' ORDER BY f.id"
    )
    _trigger("fills_asset_ledger", "AFTER INSERT", "fills", "asset_ledger_book_fill")

    op.add_column(
        CASH,
        sa.Column(
            "ledger_entry_id",
            sa.BigInteger(),
            sa.ForeignKey(f"{ENTRIES}.id", name=f"fk_{CASH}_ledger_entry"),
            nullable=True,
        ),
    )
    op.create_unique_constraint(f"uq_{CASH}_ledger_entry", CASH, ["ledger_entry_id"])
    op.drop_constraint(f"ck_{CASH}_source", CASH, type_="check")
    op.create_check_constraint(
        f"ck_{CASH}_source",
        CASH,
        "source IN ('fixture', 'enrolment') "
        "AND (source = 'enrolment') = (ledger_entry_id IS NOT NULL)",
    )
    _edit_cash_guard(*CASH_EDIT)
    _alert_kinds(ALERTS, validate=True)


def downgrade() -> None:
    # Locked first, so no row can arrive between the check and the change.
    op.execute(
        f"LOCK TABLE alerts, fills, {CASH}, {ACTIONS}, {ENTRIES}, {FREEZES} "
        "IN ACCESS EXCLUSIVE MODE"
    )
    for table in (ACTIONS, ENTRIES, FREEZES):
        found = op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {table}"))  # noqa: S608
        if found:
            raise RuntimeError(f"{table} holds {found} row(s) that this downgrade would lose")
    # Closed alerts of the new kinds stay as records. An open one could not be closed any more:
    # the older constraint would refuse the change.
    kinds = "('ledger_freeze', 'ledger_unchecked', 'snapshot_inconclusive')"
    kept, still_open = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*), count(*) FILTER (WHERE acknowledged_at IS NULL) "  # noqa: S608
                f"FROM alerts WHERE kind IN {kinds}"
            )
        )
        .one()
    )
    if still_open:
        raise RuntimeError(f"alerts holds {still_open} open one(s) to acknowledge first")
    _alert_kinds(ALERTS_0037, validate=not kept)
    _edit_cash_guard(*reversed(CASH_EDIT))
    op.drop_constraint(f"ck_{CASH}_source", CASH, type_="check")
    op.create_check_constraint(f"ck_{CASH}_source", CASH, "source = 'fixture'")
    op.drop_column(CASH, "ledger_entry_id")
    op.execute("DROP TRIGGER fills_asset_ledger ON fills")
    for table in (CHECKS, FREEZES, ENTRIES, ACTIONS):
        op.drop_table(table)
    for function in FUNCTIONS:
        op.execute(f"DROP FUNCTION {function}")
    op.drop_constraint(MODEL_KEY, "paper_accounts", type_="unique")
