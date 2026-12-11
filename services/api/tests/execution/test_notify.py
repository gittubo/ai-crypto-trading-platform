"""Alert notifications by Telegram (ADR 0010 §12, D11). No request leaves the process:
every send goes to an ``httpx2.MockTransport``. The token is synthetic."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Settings
from app.execution.notify import (
    DeliveryError,
    TelegramNotifier,
    deliver_pending,
    message,
    notifier_from,
)
from app.risk import alerts
from tests.execution.test_accounting import db
from tests.research.conftest import REnv, renv  # noqa: F401  (fixture)
from tests.risk.test_alerts import _ack, _raise
from tests.risk.test_kill_switch import owner  # noqa: F401  (fixture)

TOKEN = "123456:TEST-not-a-real-token"
CHAT = "-1001234567890"


def notifier(handler: Callable[[httpx2.Request], httpx2.Response]) -> TelegramNotifier:
    return TelegramNotifier(SecretStr(TOKEN), CHAT, transport=httpx2.MockTransport(handler))


def send(n: TelegramNotifier, text: str = "hello") -> None:
    asyncio.run(n.send(text))


# -- configuration -----------------------------------------------------------------------------


def test_telegram_is_off_unless_configured(make_settings: Callable[..., Settings]) -> None:
    assert notifier_from(make_settings()) is None
    configured = notifier_from(make_settings(telegram_bot_token=TOKEN, telegram_chat_id=CHAT))
    assert configured is not None and configured.channel == "telegram"
    assert TOKEN not in repr(configured)
    assert TOKEN not in repr(make_settings(telegram_bot_token=TOKEN, telegram_chat_id=CHAT))
    # docker compose passes unset variables through as "".
    assert notifier_from(make_settings(telegram_bot_token="", telegram_chat_id="")) is None


@pytest.mark.parametrize(
    "values",
    [
        {"telegram_bot_token": TOKEN},
        {"telegram_chat_id": CHAT},
        {"telegram_bot_token": " ", "telegram_chat_id": CHAT},
        {"telegram_bot_token": TOKEN, "telegram_chat_id": "not a chat"},
    ],
)
def test_telegram_needs_both_a_token_and_a_chat(
    make_settings: Callable[..., Settings], values: dict[str, str]
) -> None:
    with pytest.raises(ValidationError) as caught:
        make_settings(**values)
    assert TOKEN not in str(caught.value)


# -- sending -------------------------------------------------------------------------------------


def test_a_message_is_posted_to_the_bot_api() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"ok": True, "result": {}})

    send(notifier(handler), "the text")
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    body = json.loads(request.content)
    assert body["chat_id"] == CHAT and body["text"] == "the text"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx2.Response(401, json={"ok": False}), "HTTP 401"),
        (httpx2.Response(200, json={"ok": False}), "did not confirm"),
        (httpx2.Response(200, text="not json"), "did not confirm"),
    ],
)
def test_a_refused_message_is_an_error_without_the_token(
    response: httpx2.Response, expected: str
) -> None:
    with pytest.raises(DeliveryError, match=expected) as caught:
        send(notifier(lambda _: response))
    assert TOKEN not in str(caught.value)


def test_an_unreachable_api_never_leaks_the_url() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"cannot reach {request.url}", request=request)

    with pytest.raises(DeliveryError, match="ConnectError") as caught:
        send(notifier(handler))
    assert TOKEN not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


# -- delivering ------------------------------------------------------------------------------------


@dataclass
class Recorder:
    fail: bool = False
    texts: list[str] = field(default_factory=list)

    @property
    def channel(self) -> str:
        return "telegram"

    async def send(self, text: str) -> None:
        if self.fail:
            raise DeliveryError("telegram answered HTTP 502")
        self.texts.append(text)


def deliver(env: REnv, recorder: Recorder) -> int:
    async def go() -> int:
        engine = create_async_engine(env.url)
        try:
            return await deliver_pending(engine, recorder, now=lambda: datetime.now(UTC))
        finally:
            await engine.dispose()

    return asyncio.run(go())


def deliveries(env: REnv) -> list[Any]:
    return list(env.sql("SELECT alert_id, channel FROM alert_deliveries ORDER BY id"))


@db
def test_each_open_alert_is_delivered_once(owner: REnv) -> None:  # noqa: F811
    halting = _raise(owner).alert
    warning = _raise(owner, kind="unprotected_position", key="position:BTC-USD").alert
    seen = _raise(owner, key="order:seen").alert
    assert _ack(owner, seen.id).status_code == 200  # the owner already looked

    recorder = Recorder()
    assert deliver(owner, recorder) == 2
    assert [(r.alert_id, r.channel) for r in deliveries(owner)] == [
        (halting.id, "telegram"),
        (warning.id, "telegram"),
    ]
    assert recorder.texts[0] == message(halting)
    assert "New orders are stopped" in recorder.texts[0]
    assert "New orders are stopped" not in recorder.texts[1]
    assert halting.detail not in recorder.texts[0]  # details stay behind login

    _raise(owner)  # seen again: the same alert, already delivered
    assert deliver(owner, recorder) == 0 and len(recorder.texts) == 2


@db
def test_a_failed_delivery_is_tried_again_and_loses_nothing(owner: REnv) -> None:  # noqa: F811
    _raise(owner)
    _raise(owner, key="order:other")
    down = Recorder(fail=True)
    assert deliver(owner, down) == 0
    assert deliveries(owner) == []
    assert owner.sql("SELECT count(*) FROM alerts WHERE acknowledged_at IS NULL").scalar() == 2
    assert deliver(owner, Recorder()) == 2


@db
def test_deliveries_are_append_only(owner: REnv) -> None:  # noqa: F811
    _raise(owner)
    deliver(owner, Recorder())
    for statement in (
        "UPDATE alert_deliveries SET channel = 'telegram'",
        "DELETE FROM alert_deliveries",
        "TRUNCATE alert_deliveries",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            owner.sql(statement)
    assert len(deliveries(owner)) == 1


def test_the_message_names_the_alert_and_what_it_stops() -> None:
    alert = alerts.Alert(
        id=7,
        kind="holdings_mismatch",
        severity="critical",
        halts=True,
        subject="BTC-USD holdings differ from the venue",
        detail="our fills hold 1; the venue holds 2",
        dedupe_key="holdings:paper:BTC-USD",
        raised_by="paper-execution",
        raised_at=datetime(2024, 1, 1, tzinfo=UTC),
        last_seen_at=datetime(2024, 1, 1, tzinfo=UTC),
        occurrences=1,
        acknowledged_at=None,
        acknowledged_by=None,
        ack_note=None,
    )
    assert message(alert) == (
        "CRITICAL: BTC-USD holdings differ from the venue\n"
        "Alert 7 (holdings_mismatch), paper trading.\n"
        "New orders are stopped until you acknowledge it in the app."
    )
