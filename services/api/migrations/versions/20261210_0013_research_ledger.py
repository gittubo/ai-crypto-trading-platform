"""Research ledger: hypotheses, cited evidence, experiments with trial budgets, trials.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-10

What ADR 0006 §6 promises is enforced here, whatever code path writes:
- hypotheses and evidence are never edited or deleted; an evidence row keeps its snapshot
  when the cited claim is deleted (only the link is cleared);
- an experiment's trial budget is fixed when it is declared, and no trial can be added past
  it or to a closed experiment;
- a trial evaluates a version of the experiment's own strategy, is never deleted, and only
  moves once, from registered to a final outcome; only a completed trial carries a result.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")
MAX_JSON = 16_384


def _created(name: str) -> list[sa.Column[Any]]:
    return [
        sa.Column(
            "created_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name=f"fk_{name}_principal"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
    ]


def _text(column: str, table: str, limit: int) -> sa.CheckConstraint:
    return sa.CheckConstraint(
        f"length(btrim({column})) BETWEEN 1 AND {limit}", name=f"ck_{table}_{column}"
    )


def _fk(column: str, target: str, name: str, *, nullable: bool = False, **kw: Any) -> Any:
    return sa.Column(
        column, sa.BigInteger(), sa.ForeignKey(target, name=name, **kw), nullable=nullable
    )


def _trigger(table: str, when: str, function: str) -> None:
    op.execute(
        f"CREATE TRIGGER {table}_{when.lower()}_{function} BEFORE {when} ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {function}()"
    )


def upgrade() -> None:
    op.create_table(
        "strategy_hypotheses",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _fk("strategy_id", "strategies.id", "fk_strategy_hypotheses_strategy"),
        sa.Column("statement", sa.Text(), nullable=False),
        # What result would refute it, written before any test is run.
        sa.Column("falsification", sa.Text(), nullable=False),
        *_created("strategy_hypotheses"),
        _text("statement", "strategy_hypotheses", 2000),
        _text("falsification", "strategy_hypotheses", 2000),
    )
    op.create_index("ix_strategy_hypotheses_strategy", "strategy_hypotheses", ["strategy_id"])

    op.create_table(
        "hypothesis_evidence",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _fk("hypothesis_id", "strategy_hypotheses.id", "fk_hypothesis_evidence_hypothesis"),
        # The live link. Cleared when the claim (or its source) is deleted; the snapshot
        # below stays, so the record of what the hypothesis rested on survives.
        _fk(
            "claim_id",
            "knowledge_claims.id",
            "fk_hypothesis_evidence_claim",
            nullable=True,
            ondelete="SET NULL",
        ),
        sa.Column("stance", sa.String(20), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("claim_statement", sa.Text(), nullable=False),
        sa.Column("claim_kind", sa.String(30), nullable=False),
        sa.Column("quote", sa.String(300), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("source_title", sa.String(300), nullable=False),
        sa.Column("page_start", sa.Integer(), nullable=True),
        sa.Column("line_start", sa.Integer(), nullable=False),
        sa.Column("line_end", sa.Integer(), nullable=False),
        *_created("hypothesis_evidence"),
        sa.CheckConstraint(
            "stance IN ('supports', 'contradicts', 'context')", name="ck_hypothesis_evidence_stance"
        ),
        sa.CheckConstraint(
            "note IS NULL OR length(note) <= 1000", name="ck_hypothesis_evidence_note"
        ),
    )
    op.create_index("ix_hypothesis_evidence_hypothesis", "hypothesis_evidence", ["hypothesis_id"])
    op.create_index("ix_hypothesis_evidence_claim", "hypothesis_evidence", ["claim_id"])
    op.create_index(
        "uq_hypothesis_evidence_claim",
        "hypothesis_evidence",
        ["hypothesis_id", "claim_id"],
        unique=True,
        postgresql_where=sa.text("claim_id IS NOT NULL"),
    )

    op.create_table(
        "strategy_experiments",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _fk("strategy_id", "strategies.id", "fk_strategy_experiments_strategy"),
        _fk(
            "hypothesis_id",
            "strategy_hypotheses.id",
            "fk_strategy_experiments_hypothesis",
            nullable=True,
        ),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("search_space", postgresql.JSONB(), nullable=False),
        sa.Column("trial_budget", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="open"),
        sa.Column("closed_at", TZ, nullable=True),
        sa.Column("close_reason", sa.Text(), nullable=True),
        *_created("strategy_experiments"),
        _text("purpose", "strategy_experiments", 2000),
        sa.CheckConstraint(
            "trial_budget BETWEEN 1 AND 10000", name="ck_strategy_experiments_budget"
        ),
        sa.CheckConstraint(
            f"jsonb_typeof(search_space) = 'object' AND length(search_space::text) <= {MAX_JSON}",
            name="ck_strategy_experiments_search_space",
        ),
        sa.CheckConstraint(
            "(status = 'open' AND closed_at IS NULL AND close_reason IS NULL) OR "
            "(status = 'closed' AND closed_at IS NOT NULL AND length(btrim(close_reason)) > 0)",
            name="ck_strategy_experiments_status",
        ),
    )
    op.create_index("ix_strategy_experiments_strategy", "strategy_experiments", ["strategy_id"])

    op.create_table(
        "experiment_trials",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _fk("experiment_id", "strategy_experiments.id", "fk_experiment_trials_experiment"),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        _fk("version_id", "strategy_versions.id", "fk_experiment_trials_version"),
        sa.Column("parameters", postgresql.JSONB(), nullable=False),
        sa.Column("outcome", sa.String(20), nullable=False, server_default="registered"),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("finished_at", TZ, nullable=True),
        *_created("experiment_trials"),
        sa.UniqueConstraint("experiment_id", "ordinal", name="uq_experiment_trials_ordinal"),
        sa.CheckConstraint("ordinal > 0", name="ck_experiment_trials_ordinal"),
        sa.CheckConstraint(
            "outcome IN ('registered', 'completed', 'failed', 'abandoned')",
            name="ck_experiment_trials_outcome",
        ),
        sa.CheckConstraint(
            "(outcome = 'completed') = (result IS NOT NULL)", name="ck_experiment_trials_result"
        ),
        sa.CheckConstraint(
            "(outcome = 'registered') = (finished_at IS NULL)",
            name="ck_experiment_trials_finished",
        ),
        sa.CheckConstraint(
            f"jsonb_typeof(parameters) = 'object' AND length(parameters::text) <= {MAX_JSON}",
            name="ck_experiment_trials_parameters",
        ),
        sa.CheckConstraint(
            "note IS NULL OR length(note) <= 2000", name="ck_experiment_trials_note"
        ),
    )
    op.create_index("ix_experiment_trials_version", "experiment_trials", ["version_id"])

    op.execute(
        """
        CREATE FUNCTION research_ledger_reject() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$
        """
    )
    for table in (
        "strategy_hypotheses",
        "hypothesis_evidence",
        "strategy_experiments",
        "experiment_trials",
    ):
        _trigger(table, "DELETE", "research_ledger_reject")
    _trigger("strategy_hypotheses", "UPDATE", "research_ledger_reject")

    # Evidence: the only change ever allowed is the foreign key clearing claim_id.
    op.execute(
        """
        CREATE FUNCTION hypothesis_evidence_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.claim_id IS NOT NULL AND NEW.claim_id IS NULL
               AND (to_jsonb(NEW) - 'claim_id') = (to_jsonb(OLD) - 'claim_id') THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'hypothesis_evidence is append-only: UPDATE is not allowed'
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$
        """
    )
    _trigger("hypothesis_evidence", "UPDATE", "hypothesis_evidence_guard")

    # Experiments: the declaration is frozen; the only change is closing an open one.
    op.execute(
        """
        CREATE FUNCTION strategy_experiments_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status = 'open' AND NEW.status = 'closed'
               AND (to_jsonb(NEW) - 'status' - 'closed_at' - 'close_reason')
                 = (to_jsonb(OLD) - 'status' - 'closed_at' - 'close_reason') THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'an experiment declaration is immutable; it can only be closed'
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$
        """
    )
    _trigger("strategy_experiments", "UPDATE", "strategy_experiments_guard")

    # Trials: inserted only into an open experiment, within its budget, for a version of
    # its strategy; afterwards they move once from registered to a final outcome.
    op.execute(
        """
        CREATE FUNCTION experiment_trials_guard_insert() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            e strategy_experiments%ROWTYPE;
        BEGIN
            SELECT * INTO e FROM strategy_experiments WHERE id = NEW.experiment_id FOR UPDATE;
            IF e.status <> 'open' THEN
                RAISE EXCEPTION 'experiment % is closed', e.id
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF NEW.ordinal > e.trial_budget THEN
                RAISE EXCEPTION 'trial budget of % is used up', e.trial_budget
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF NEW.outcome <> 'registered' THEN
                RAISE EXCEPTION 'a trial is registered before it runs'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM strategy_versions
                           WHERE id = NEW.version_id AND strategy_id = e.strategy_id) THEN
                RAISE EXCEPTION 'the version is not of this experiment''s strategy'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    _trigger("experiment_trials", "INSERT", "experiment_trials_guard_insert")
    op.execute(
        """
        CREATE FUNCTION experiment_trials_guard_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.outcome = 'registered' AND NEW.outcome <> 'registered'
               AND (to_jsonb(NEW) - 'outcome' - 'result' - 'note' - 'finished_at')
                 = (to_jsonb(OLD) - 'outcome' - 'result' - 'note' - 'finished_at') THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'a trial is recorded once: registered, then one final outcome'
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$
        """
    )
    _trigger("experiment_trials", "UPDATE", "experiment_trials_guard_update")


def downgrade() -> None:
    op.drop_table("experiment_trials")
    op.drop_table("strategy_experiments")
    op.drop_table("hypothesis_evidence")
    op.drop_table("strategy_hypotheses")
    for function in (
        "experiment_trials_guard_update",
        "experiment_trials_guard_insert",
        "strategy_experiments_guard",
        "hypothesis_evidence_guard",
        "research_ledger_reject",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {function}()")
