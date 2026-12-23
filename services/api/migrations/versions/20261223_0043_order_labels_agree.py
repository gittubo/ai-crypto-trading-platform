"""An order agrees with the records it belongs with (plan PH-2B, migration review).

Revision ID: 0043
Revises: 0042

0042 labels an order from its strategy version alone. Labels never change, so an order that
disagreed when it was written would disagree for good. A new order is refused when:

* the paper venue already has its client order id under another profile or profile version; or
* it protects or exits an entry of another strategy version: one position's sale would count
  for another version, and perhaps another profile.

Nothing in the application writes either. Existing rows are not checked.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from alembic import op

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AGREES: Final = """
CREATE FUNCTION orders_profile_agrees() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM paper_venue_orders v WHERE v.client_order_id = NEW.client_order_id
               AND (v.venue_profile, v.profile_version)
                   IS DISTINCT FROM (NEW.venue_profile, NEW.profile_version)) THEN
        RAISE EXCEPTION 'orders: the venue has order % under another profile than % version %',
            NEW.client_order_id, NEW.venue_profile, NEW.profile_version
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM orders p WHERE p.id = NEW.parent_order_id
               AND p.version_id <> NEW.version_id) THEN
        RAISE EXCEPTION 'orders: order % belongs to an entry of another strategy version',
            NEW.client_order_id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    op.execute(AGREES)
    # Triggers of one event fire in name order: this one after ``orders_profile``, which labels.
    op.execute(
        "CREATE TRIGGER orders_profile_agrees BEFORE INSERT ON orders "
        "FOR EACH ROW EXECUTE FUNCTION orders_profile_agrees()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER orders_profile_agrees ON orders")
    op.execute("DROP FUNCTION orders_profile_agrees()")
