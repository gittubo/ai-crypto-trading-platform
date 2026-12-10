"""Database engine construction and connectivity checks."""

from __future__ import annotations

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import Settings


def create_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_size=settings.db_pool_size,
        pool_pre_ping=True,
        connect_args={"connect_timeout": int(max(1, settings.db_connect_timeout_seconds))},
    )


async def check_database(engine: AsyncEngine, timeout_seconds: float) -> None:
    """Raise if the database cannot answer a trivial query within ``timeout_seconds``."""
    async with asyncio.timeout(timeout_seconds), engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
