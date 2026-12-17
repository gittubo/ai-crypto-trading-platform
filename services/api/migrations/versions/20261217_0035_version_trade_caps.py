"""A database backstop for per-version sizing (ADR 0009 §5c).

The risk gateway sizes each entry within the version's own capital base, the smaller of
its allocation and its equity. This trigger checks again, independently of the
application, that no approved entry is larger than the version's newest allocation and
the owner's policy allow for a single trade:

- the version has an allocation above zero;
- cash_required <= allocation;
- risk_amount <= allocation * max_risk_per_trade_pct / 100;
- notional <= allocation * max_position_notional_pct / 100;
- notional <= allocation * max_asset_exposure_pct / 100.

The allocation is never below the base the gateway uses, so a correct check always passes;
an application path that sized an entry on the whole account's equity fails here. Limits
that depend on marks and open positions (open risk and exposure net of holdings) stay in
the application, under the risk-check lock. Exits are not checked: they reduce risk.

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION risk_checks_version_caps() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            v_id bigint;
            alloc numeric;
            pol jsonb;
        BEGIN
            IF NEW.outcome <> 'approved' OR NEW.action <> 'open_long' THEN
                RETURN NEW;
            END IF;
            SELECT version_id INTO v_id FROM trade_decisions WHERE id = NEW.decision_id;
            SELECT amount INTO alloc FROM strategy_allocations
                WHERE version_id = v_id ORDER BY id DESC LIMIT 1;
            IF alloc IS NULL OR alloc <= 0 THEN
                RAISE EXCEPTION 'risk_checks: version % has no allocation for an entry', v_id
                    USING ERRCODE = 'check_violation';
            END IF;
            SELECT body INTO pol FROM risk_policies WHERE id = NEW.policy_id;
            IF pol IS NULL THEN
                RAISE EXCEPTION 'risk_checks: an approved entry needs its policy'
                    USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.cash_required > alloc
               OR NEW.risk_amount > alloc * (pol->>'max_risk_per_trade_pct')::numeric / 100
               OR NEW.notional > alloc * (pol->>'max_position_notional_pct')::numeric / 100
               OR NEW.notional > alloc * (pol->>'max_asset_exposure_pct')::numeric / 100
            THEN
                RAISE EXCEPTION 'risk_checks: the entry exceeds what version % may risk on '
                    'its allocation of %', v_id, alloc
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER risk_checks_version_caps BEFORE INSERT ON risk_checks "
        "FOR EACH ROW EXECUTE FUNCTION risk_checks_version_caps()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS risk_checks_version_caps ON risk_checks")
    op.execute("DROP FUNCTION IF EXISTS risk_checks_version_caps()")
