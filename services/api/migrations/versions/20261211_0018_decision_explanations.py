"""AI explanations of stored trade decisions (ADR 0008 §5).

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-11

An explanation run records what was asked (the decision, by id and content hash, and
the requester), who answered (provider, requested and served model, prompt version,
input hash, tokens) and what came of it: a schema-validated explanation, or the reason
there is none. The explanation lives in its own table, and its foreign key names the
decision's id together with its hash, so it can only ever describe that exact decision
and can never change it. A finished run is final, and no run is ever deleted.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
NOW = sa.text("now()")
FINAL = "('succeeded', 'rejected', 'failed')"


def upgrade() -> None:
    # The target of the (id, hash) foreign key below. Adds an index only; rows are untouched.
    op.create_unique_constraint(
        "uq_trade_decisions_id_sha", "trade_decisions", ["id", "content_sha256"]
    )
    op.create_table(
        "decision_explanations",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("decision_id", sa.BigInteger(), nullable=False),
        sa.Column("decision_sha256", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("requested_model", sa.String(100), nullable=False),
        sa.Column("served_model", sa.String(100), nullable=True),
        sa.Column("prompt_version", sa.String(50), nullable=False),
        sa.Column("effort", sa.String(20), nullable=False),
        sa.Column("input_sha256", sa.String(64), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("model_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("body", postgresql.JSONB(), nullable=True),
        sa.Column("content_sha256", sa.String(64), nullable=True),
        # Why there is no explanation: failed checks, a refusal, a provider error.
        sa.Column("outcome_detail", sa.Text(), nullable=True),
        sa.Column(
            "requested_by",
            sa.BigInteger(),
            sa.ForeignKey("principals.id", name="fk_decision_explanations_principal"),
            nullable=False,
        ),
        sa.Column("created_at", TZ, nullable=False, server_default=NOW),
        sa.Column("started_at", TZ, nullable=True),
        sa.Column("finished_at", TZ, nullable=True),
        sa.ForeignKeyConstraint(
            ["decision_id", "decision_sha256"],
            ["trade_decisions.id", "trade_decisions.content_sha256"],
            name="fk_decision_explanations_decision",
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'rejected', 'failed')",
            name="ck_decision_explanations_status",
        ),
        # Only a successful run has an explanation, and every successful run has one.
        sa.CheckConstraint(
            "(status = 'succeeded') = (body IS NOT NULL) "
            "AND (body IS NULL) = (content_sha256 IS NULL)",
            name="ck_decision_explanations_body",
        ),
        sa.CheckConstraint(
            "decision_sha256 ~ '^[0-9a-f]{64}$' "
            "AND (content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$') "
            "AND (input_sha256 IS NULL OR input_sha256 ~ '^[0-9a-f]{64}$')",
            name="ck_decision_explanations_hashes",
        ),
    )
    # At most one pending or good explanation per decision, prompt and model: asking again
    # returns it. A rejected or failed run may be retried.
    op.create_index(
        "uq_decision_explanations_live",
        "decision_explanations",
        ["decision_id", "prompt_version", "requested_model"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running', 'succeeded')"),
    )
    op.execute(
        f"""
        CREATE FUNCTION decision_explanations_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP IN ('DELETE', 'TRUNCATE') THEN
                RAISE EXCEPTION 'decision_explanations is append-only: % is not allowed', TG_OP
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF OLD.status IN {FINAL} THEN
                RAISE EXCEPTION 'decision_explanations: a finished run is final'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF (NEW.decision_id, NEW.decision_sha256, NEW.provider, NEW.requested_model,
                NEW.prompt_version, NEW.effort, NEW.requested_by, NEW.created_at)
               IS DISTINCT FROM
               (OLD.decision_id, OLD.decision_sha256, OLD.provider, OLD.requested_model,
                OLD.prompt_version, OLD.effort, OLD.requested_by, OLD.created_at) THEN
                RAISE EXCEPTION 'decision_explanations: what was asked cannot change'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER decision_explanations_guard_rows BEFORE UPDATE OR DELETE "
        "ON decision_explanations FOR EACH ROW EXECUTE FUNCTION decision_explanations_guard()"
    )
    # TRUNCATE skips row triggers, so it gets its own statement-level guard.
    op.execute(
        "CREATE TRIGGER decision_explanations_no_truncate BEFORE TRUNCATE "
        "ON decision_explanations FOR EACH STATEMENT "
        "EXECUTE FUNCTION decision_explanations_guard()"
    )


def downgrade() -> None:
    op.drop_table("decision_explanations")
    op.execute("DROP FUNCTION IF EXISTS decision_explanations_guard()")
    op.drop_constraint("uq_trade_decisions_id_sha", "trade_decisions", type_="unique")
