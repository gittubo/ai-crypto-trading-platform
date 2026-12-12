"""Monitoring findings and the research tasks they open (ADR 0011 §7).

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-12

- ``monitoring_findings``: what the monitor found when it held a version. Append-only,
  written by a system principal only.
- ``research_tasks``: one per finding, linking it to the research hypothesis opened for
  it. Written by a system principal; the owner alone closes one, once, with an outcome.
  Never deleted.
- ``strategy_draft_runs`` gains the task a draft was requested from and the version it is
  drafted as a child of.
- The ``research-desk`` system principal opens the hypotheses.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PRINCIPAL: Final = "research-desk"
TZ: Final = sa.DateTime(timezone=True)
NOW: Final = sa.text("now()")

FINDINGS_GUARD: Final = """
CREATE FUNCTION monitoring_findings_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'monitoring_findings is append-only: % is not allowed', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM principals WHERE id = NEW.created_by AND kind = 'system'
                   AND disabled_at IS NULL) THEN
        RAISE EXCEPTION 'monitoring_findings: only the system monitor records a finding'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;
"""

TASKS_GUARD: Final = """
CREATE FUNCTION research_tasks_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'open' OR NOT EXISTS (
            SELECT 1 FROM principals WHERE id = NEW.created_by AND kind = 'system'
            AND disabled_at IS NULL) THEN
            RAISE EXCEPTION 'research_tasks: only the system opens a task, and it opens'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION 'research_tasks: % is not allowed', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status <> 'open' OR NEW.status <> 'closed'
       OR (NEW.id, NEW.finding_id, NEW.strategy_id, NEW.version_id, NEW.hypothesis_id,
           NEW.created_by, NEW.created_at)
          IS DISTINCT FROM
          (OLD.id, OLD.finding_id, OLD.strategy_id, OLD.version_id, OLD.hypothesis_id,
           OLD.created_by, OLD.created_at) THEN
        RAISE EXCEPTION 'research_tasks: a task is closed once, and nothing else changes'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM principals WHERE id = NEW.closed_by AND kind = 'owner'
                   AND disabled_at IS NULL) THEN
        RAISE EXCEPTION 'research_tasks: only the owner closes a task'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;
"""


def _fk(column: str, target: str, name: str, *, nullable: bool = False) -> sa.Column[int]:
    return sa.Column(column, sa.BigInteger(), sa.ForeignKey(target, name=name), nullable=nullable)


def _guard(table: str, function: str) -> None:
    op.execute(
        f"CREATE TRIGGER {table}_guard_rows BEFORE INSERT OR UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {function}()"
    )
    # TRUNCATE skips row triggers, so it gets its own statement-level guard.
    op.execute(
        f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {function}()"
    )


def upgrade() -> None:
    op.execute(
        sa.text(
            "INSERT INTO principals (kind, name) VALUES ('system', :n) "
            "ON CONFLICT (name) DO NOTHING"
        ).bindparams(n=PRINCIPAL)
    )
    op.create_table(
        "monitoring_findings",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _fk("strategy_id", "strategies.id", "fk_monitoring_findings_strategy"),
        _fk("version_id", "strategy_versions.id", "fk_monitoring_findings_version"),
        _fk("hold_id", "strategy_holds.id", "fk_monitoring_findings_hold"),
        sa.Column("condition", sa.String(64), nullable=False),
        sa.Column("breaches", postgresql.JSONB(), nullable=False),
        sa.Column("basis", sa.String(100), nullable=False),
        sa.Column("measured_since", TZ, nullable=True),
        _fk("created_by", "principals.id", "fk_monitoring_findings_principal"),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.UniqueConstraint("hold_id", name="uq_monitoring_findings_hold"),
        sa.CheckConstraint(
            "jsonb_typeof(breaches) = 'array' AND jsonb_array_length(breaches) >= 1",
            name="ck_monitoring_findings_breaches",
        ),
    )
    op.create_index("ix_monitoring_findings_version", "monitoring_findings", ["version_id"])
    op.execute(FINDINGS_GUARD)
    _guard("monitoring_findings", "monitoring_findings_guard")

    op.create_table(
        "research_tasks",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _fk("finding_id", "monitoring_findings.id", "fk_research_tasks_finding"),
        _fk("strategy_id", "strategies.id", "fk_research_tasks_strategy"),
        _fk("version_id", "strategy_versions.id", "fk_research_tasks_version"),
        _fk("hypothesis_id", "strategy_hypotheses.id", "fk_research_tasks_hypothesis"),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("outcome", sa.String(20), nullable=True),
        sa.Column("close_reason", sa.Text(), nullable=True),
        _fk("closed_by", "principals.id", "fk_research_tasks_closed_by", nullable=True),
        sa.Column("closed_at", TZ, nullable=True),
        _fk("created_by", "principals.id", "fk_research_tasks_created_by"),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.UniqueConstraint("finding_id", name="uq_research_tasks_finding"),
        sa.CheckConstraint("status IN ('open', 'closed')", name="ck_research_tasks_status"),
        sa.CheckConstraint(
            "(status = 'open' AND outcome IS NULL AND close_reason IS NULL "
            "AND closed_by IS NULL AND closed_at IS NULL) OR "
            "(status = 'closed' AND outcome IN ('confirmed', 'refuted', 'inconclusive') "
            "AND char_length(btrim(close_reason)) BETWEEN 1 AND 2000 "
            "AND closed_by IS NOT NULL AND closed_at IS NOT NULL)",
            name="ck_research_tasks_closed",
        ),
    )
    op.create_index("ix_research_tasks_strategy", "research_tasks", ["strategy_id", "id"])
    op.execute(TASKS_GUARD)
    _guard("research_tasks", "research_tasks_guard")

    op.add_column(
        "strategy_draft_runs",
        _fk("research_task_id", "research_tasks.id", "fk_strategy_draft_runs_task", nullable=True),
    )
    op.add_column("strategy_draft_runs", sa.Column("parent_number", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_strategy_draft_runs_task",
        "strategy_draft_runs",
        "(research_task_id IS NULL) = (parent_number IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_strategy_draft_runs_task", "strategy_draft_runs")
    op.drop_column("strategy_draft_runs", "parent_number")
    op.drop_column("strategy_draft_runs", "research_task_id")
    op.drop_table("research_tasks")
    op.execute("DROP FUNCTION IF EXISTS research_tasks_guard()")
    op.drop_table("monitoring_findings")
    op.execute("DROP FUNCTION IF EXISTS monitoring_findings_guard()")
