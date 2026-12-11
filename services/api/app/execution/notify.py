"""Alert notifications (ADR 0010 §12, D11): Telegram, after the alert is recorded.

The alert row is the record (``app.risk.alerts``); a notification only tells the owner it
is there. ``deliver_pending`` sends each open alert once per channel and records the
delivery after the channel accepts it. A send that fails is tried again on the next run,
so delivery is at least once. Nothing is sent unless the owner configured both
``TELEGRAM_BOT_TOKEN`` and ``TELEGRAM_CHAT_ID``.

The bot token is part of the request URL, so it never appears in an error, a log line or
a chained exception: failures are reported by HTTP status or exception type only.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final, Protocol

import httpx2
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.logging import get_logger
from app.risk.alerts import Alert, get_alert

TELEGRAM_API: Final = "https://api.telegram.org"
BATCH: Final = 20
log = get_logger(__name__)


class DeliveryError(Exception):
    """The channel did not accept the message. The message never carries a credential."""


class Notifier(Protocol):
    @property
    def channel(self) -> str: ...

    async def send(self, text: str) -> None: ...


class TelegramNotifier:
    def __init__(
        self,
        token: SecretStr,
        chat_id: str,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._token = token
        self._chat_id = chat_id
        self._transport = transport
        self._timeout = timeout

    @property
    def channel(self) -> str:
        return "telegram"

    def __repr__(self) -> str:
        return f"TelegramNotifier(chat_id={self._chat_id!r})"

    async def send(self, text: str) -> None:
        url = f"{TELEGRAM_API}/bot{self._token.get_secret_value()}/sendMessage"
        try:
            async with httpx2.AsyncClient(
                transport=self._transport, timeout=self._timeout
            ) as client:
                response = await client.post(
                    url,
                    json={
                        "chat_id": self._chat_id,
                        "text": text,
                        "disable_web_page_preview": True,
                    },
                )
        except httpx2.HTTPError as exc:
            # ``from None``: the original exception's text can include the URL.
            raise DeliveryError(f"telegram unreachable ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise DeliveryError(f"telegram answered HTTP {response.status_code}")
        try:
            ok = response.json().get("ok") is True
        except ValueError:
            ok = False
        if not ok:
            raise DeliveryError("telegram did not confirm the message")


def notifier_from(settings: Settings, **kw: Any) -> TelegramNotifier | None:
    """The configured notifier, or None when alerts are recorded only."""
    if settings.telegram_bot_token is None or settings.telegram_chat_id is None:
        return None
    return TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id, **kw)


def message(alert: Alert) -> str:
    """What the owner reads. The subject only: details stay in the app, behind login."""
    lines = [
        f"{alert.severity.upper()}: {alert.subject}",
        f"Alert {alert.id} ({alert.kind}), paper trading.",
    ]
    if alert.halts:
        lines.append("New orders are stopped until you acknowledge it in the app.")
    return "\n".join(lines)


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def deliver_pending(
    engine: AsyncEngine,
    notifier: Notifier,
    *,
    now: Callable[[], datetime] = _utcnow,
    limit: int = BATCH,
) -> int:
    """Send open alerts this channel has not sent, oldest first. Stops at the first failure
    (the channel is likely down; the rest wait for the next run). Returns how many were
    delivered."""
    async with engine.connect() as conn:
        ids = [
            r.id
            for r in await conn.execute(
                text(
                    "SELECT a.id FROM alerts a WHERE a.acknowledged_at IS NULL AND NOT EXISTS "
                    "(SELECT 1 FROM alert_deliveries d WHERE d.alert_id = a.id "
                    "AND d.channel = :ch) ORDER BY a.id LIMIT :n"
                ),
                {"ch": notifier.channel, "n": limit},
            )
        ]
    delivered = 0
    for alert_id in ids:
        async with engine.connect() as conn:
            alert = await get_alert(conn, alert_id)
        if alert is None or not alert.open:
            continue
        try:
            await notifier.send(message(alert))
        except DeliveryError as exc:
            log.warning("alert_delivery_failed", alert_id=alert_id, error=str(exc))
            break
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO alert_deliveries (alert_id, channel, delivered_at) "
                    "VALUES (:a, :ch, :at) ON CONFLICT (alert_id, channel) DO NOTHING"
                ),
                {"a": alert_id, "ch": notifier.channel, "at": now()},
            )
        delivered += 1
    return delivered
