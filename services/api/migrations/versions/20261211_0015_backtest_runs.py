"""Backtest runs from hash-checked snapshots (ADR 0007 §5).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-11

A run binds one strategy version to one dataset snapshot, inside an experiment whose
trials it registered before running. It records what produced the result (engine
version, code revision, spec hash, snapshot hash, cost model, policy version) and, once
finished, the result and the policy's verdicts. A run is never deleted, and once finished
it never changes.

Also creates the quant pipeline's system principal: the only principal that records
trial results.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")
SYSTEM_PRINCIPAL = "quant-pipeline"


def _fk(column: str, target: str, name: str) -> sa.Column[int]:
    return sa.Column(
        column,
        sa.BigInteger(),
        sa.ForeignKey(target, name=f"fk_backtest_runs_{name}"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        "backtest_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _fk("strategy_id", "strategies.id", "strategy"),
        _fk("experiment_id", "strategy_experiments.id", "experiment"),
        _fk("version_id", "strategy_versions.id", "version"),
        _fk("snapshot_id", "dataset_snapshots.id", "snapshot"),
        # Provenance: what the result was computed from and by.
        sa.Column("snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("spec_hash", sa.String(64), nullable=False),
        sa.Column("engine_version", sa.String(20), nullable=False),
        sa.Column("code_revision", sa.String(64), nullable=True),
        sa.Column("costs", postgresql.JSONB(), nullable=False),
        sa.Column("policy_version", sa.String(20), nullable=False),
        sa.Column("search_space", postgresql.JSONB(), nullable=False),
        # The experiment's trials this run registered: ordinals [first, first + count).
        sa.Column("first_ordinal", sa.Integer(), nullable=False),
        sa.Column("trial_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("verdicts", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        _fk("requested_by", "principals.id", "principal"),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.Column("started_at", TZ, nullable=True),
        sa.Column("finished_at", TZ, nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name="ck_backtest_runs_status",
        ),
        sa.CheckConstraint(
            "(status IN ('succeeded', 'failed')) = (finished_at IS NOT NULL)",
            name="ck_backtest_runs_finished",
        ),
        sa.CheckConstraint(
            "(status = 'succeeded') = (result IS NOT NULL AND verdicts IS NOT NULL)",
            name="ck_backtest_runs_result",
        ),
        sa.CheckConstraint(
            "(status = 'failed') = (error IS NOT NULL)", name="ck_backtest_runs_error"
        ),
        sa.CheckConstraint(
            "first_ordinal >= 1 AND trial_count >= 1", name="ck_backtest_runs_trials"
        ),
        sa.UniqueConstraint("experiment_id", "first_ordinal", name="uq_backtest_runs_trials"),
    )
    op.create_index("ix_backtest_runs_version", "backtest_runs", ["version_id", "id"])
    op.create_index("ix_backtest_runs_strategy", "backtest_runs", ["strategy_id", "id"])

    # Inserted queued with no outcome, never deleted, and only an unfinished run changes,
    # only in its outcome columns: no result can be written in except by finishing a run.
    op.execute(
        """
        CREATE FUNCTION backtest_runs_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' AND NEW.status = 'queued' AND NEW.result IS NULL
               AND NEW.verdicts IS NULL AND NEW.error IS NULL AND NEW.started_at IS NULL
               AND NEW.finished_at IS NULL THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'UPDATE' AND OLD.status IN ('queued', 'running')
               AND (to_jsonb(NEW) - 'status' - 'result' - 'verdicts' - 'error'
                    - 'started_at' - 'finished_at')
                 = (to_jsonb(OLD) - 'status' - 'result' - 'verdicts' - 'error'
                    - 'started_at' - 'finished_at') THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'backtest runs start queued, then finish once; never deleted'
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$
        """
    )
    for when in ("INSERT", "UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER backtest_runs_{when.lower()}_guard BEFORE {when} ON backtest_runs "
            "FOR EACH ROW EXECUTE FUNCTION backtest_runs_guard()"
        )
    # TRUNCATE skips row triggers, so it gets its own statement-level guard.
    op.execute(
        """
        CREATE FUNCTION backtest_runs_no_truncate() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'backtest runs start queued, then finish once; never deleted'
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER backtest_runs_truncate_guard BEFORE TRUNCATE ON backtest_runs "
        "FOR EACH STATEMENT EXECUTE FUNCTION backtest_runs_no_truncate()"
    )

    op.execute(
        sa.text(
            "INSERT INTO principals (kind, name) VALUES ('system', :n) "
            "ON CONFLICT (name) DO NOTHING"
        ).bindparams(n=SYSTEM_PRINCIPAL)
    )


def downgrade() -> None:
    op.drop_table("backtest_runs")
    op.execute("DROP FUNCTION IF EXISTS backtest_runs_guard()")
    op.execute("DROP FUNCTION IF EXISTS backtest_runs_no_truncate()")
    # The system principal stays: audit events may name it.
