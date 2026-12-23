"""What the paper venue holds and reserves for an account (design §11).

An account under the ``independent`` profiles has a cash record at the venue, and every
working order reserves what it could spend: a sell its unfilled base quantity, a buy its
worst price for all of it with the fee. An atomic pair is one reservation, held by its stop.
The legacy account has no cash record there, so the venue does not say what it holds of a
quote currency.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# Every order of the book, with what it reserves of the asset it would spend. The fee is
# rounded up as the fill model rounds it, so a fill never costs more than was reserved.
ORDERS: Final = """
    SELECT o.*, CASE
        WHEN o.status <> 'open' THEN 0
        WHEN o.side = 'buy' AND o.venue_profile = 'legacy_paper' THEN NULL
        WHEN o.side = 'buy' THEN (o.quantity - o.filled_quantity) * o.limit_price
            + ceil((o.quantity - o.filled_quantity) * o.limit_price
                   * CAST(o.costs ->> 'fee_bps' AS numeric) * 10000) * 0.00000001
        WHEN EXISTS (SELECT 1 FROM paper_venue_orders s WHERE s.status = 'open'
                     AND s.client_order_id = o.one_cancels_other) THEN 0
        ELSE o.quantity - o.filled_quantity END AS reserved
    FROM paper_venue_orders o
"""

# One statement, so every figure is of the same moment: an order's fills and its unfilled
# quantity change together.
INDEPENDENT: Final = f"""
    WITH legs AS (
        SELECT o.instrument, o.side, o.reserved, f.traded, f.paid, f.fees
        FROM ({ORDERS} WHERE o.account_id = :account) o
        CROSS JOIN LATERAL (
            SELECT coalesce(sum(quantity), 0) AS traded, coalesce(sum(quantity * price), 0) AS paid,
                   coalesce(sum(fee), 0) AS fees
            FROM paper_venue_fills WHERE client_order_id = o.client_order_id) f
    )
    SELECT asset, sum(total) AS total, sum(locked) AS locked FROM (
        SELECT asset, amount AS total, 0 AS locked FROM paper_venue_cash
            WHERE account_id = :account
        UNION ALL
        SELECT split_part(instrument, '-', 1),
               CASE WHEN side = 'buy' THEN traded ELSE -traded END,
               CASE WHEN side = 'sell' THEN reserved ELSE 0 END FROM legs
        UNION ALL
        SELECT split_part(instrument, '-', 2),
               CASE WHEN side = 'buy' THEN -paid - fees ELSE paid - fees END,
               CASE WHEN side = 'buy' THEN reserved ELSE 0 END FROM legs
    ) moved GROUP BY asset ORDER BY asset
"""  # noqa: S608 - built from constants only


async def free(conn: AsyncConnection, account_id: str, asset: str) -> Decimal:
    """What an account under an ``independent`` profile can still commit of ``asset``."""
    rows = await conn.execute(text(INDEPENDENT), {"account": account_id})
    return sum((r.total - r.locked for r in rows if r.asset == asset), Decimal(0))
