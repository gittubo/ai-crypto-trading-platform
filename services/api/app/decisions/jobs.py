"""The scheduled paper decision job (ADR 0008 §4).

Every worker tick enqueues one ``decide`` job per bar for each version in a paper state
and each of its spec's instruments. A bar's job becomes due once the bar has closed,
settled at the provider and had a poll's slack to be stored, so a decision is not
recorded as stale merely because ingestion had not caught up. The job key names the bar,
and ``make_decision`` stores one answer per bar, so retries and duplicate ticks are safe.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.logging import get_logger
from app.decisions.service import PAPER_STATES, make_decision, newest_closed_bar
from app.jobs import queue
from app.jobs.worker import Handler
from app.market_data.quality import POLL_SLACK
from app.market_data.types import Interval

KIND_DECIDE: Final = "decide"
log = get_logger(__name__)
Now = Callable[[], datetime]


def _utcnow() -> datetime:
    return datetime.now(UTC)


class DecisionScheduler:
    def __init__(self, *, provider: str, settle_delay: timedelta, now: Now = _utcnow) -> None:
        self.provider = provider
        self.settle_delay = settle_delay
        self.now = now

    def handlers(self) -> dict[str, Handler]:
        return {KIND_DECIDE: self.handle}

    def servable(self, interval: Interval) -> bool:
        """Whether a bar of ``interval`` can be stored before the next one closes."""
        return self.settle_delay + POLL_SLACK < interval.delta

    async def schedule_due(self, engine: AsyncEngine) -> int:
        now = self.now()
        enqueued = 0
        async with engine.begin() as conn:
            rows = await conn.execute(
                text(
                    "SELECT strategy_id, number, spec -> 'market' AS market "
                    "FROM strategy_versions WHERE state = ANY(:states) ORDER BY id"
                ),
                {"states": sorted(s.value for s in PAPER_STATES)},
            )
            for row in rows:
                interval = Interval(row.market["timeframe"])
                if not self.servable(interval):
                    log.warning(
                        "decision_timeframe_unservable",
                        strategy_id=row.strategy_id,
                        version_number=row.number,
                        timeframe=interval.value,
                        settle_seconds=self.settle_delay.total_seconds(),
                    )
                    continue
                bar = newest_closed_bar(now, interval)
                if now < bar + interval.delta + self.settle_delay + POLL_SLACK:
                    continue
                for instrument in row.market["instruments"]:
                    enqueued += await queue.enqueue(
                        conn,
                        kind=KIND_DECIDE,
                        key=f"decide:{row.strategy_id}:{row.number}:{instrument}:{bar:%Y%m%dT%H%M}",
                        payload={
                            "strategy_id": row.strategy_id,
                            "version_number": row.number,
                            "instrument": instrument,
                        },
                        max_attempts=3,
                    )
        return enqueued

    async def handle(self, engine: AsyncEngine, payload: Mapping[str, Any]) -> None:
        async with engine.begin() as conn:
            stored = await make_decision(
                conn,
                strategy_id=int(payload["strategy_id"]),
                version_number=int(payload["version_number"]),
                instrument=str(payload["instrument"]),
                mode="paper",
                now=self.now(),
                settle_delay=self.settle_delay,
                provider=self.provider,
            )
        d = stored.decision
        log.info(
            "paper_decision",
            decision_id=stored.id,
            created=stored.created,
            kind=d.kind,
            detail=getattr(d, "action", None) or getattr(d, "reason", None),
            instrument=d.instrument,
            bar_open_time=d.bar_open_time.isoformat(),
        )
