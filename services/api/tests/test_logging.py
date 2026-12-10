from __future__ import annotations

import json

import pytest

from app.core.config import LogFormat
from app.core.logging import REDACTED, configure_logging, get_logger, redact_mapping


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "api_key",
        "apiKey",
        "API-KEY",
        "secret",
        "access_token",
        "Authorization",
        "database_url",
        "private_key",
        "exchange_api_secret",
    ],
)
def test_sensitive_keys_are_redacted(key: str) -> None:
    assert redact_mapping({key: "hunter2"}) == {key: REDACTED}


def test_url_credentials_are_redacted_in_any_value() -> None:
    out = redact_mapping({"note": "connect postgresql+psycopg://bob:s3cr3t@db:5432/x failed"})
    assert "s3cr3t" not in out["note"]
    assert "bob" not in out["note"]
    assert "@db:5432/x" in out["note"]


def test_nested_structures_are_redacted() -> None:
    out = redact_mapping({"ctx": {"token": "abc", "items": [{"secret": "x"}, "ok"]}})
    assert out == {"ctx": {"token": REDACTED, "items": [{"secret": REDACTED}, "ok"]}}


def test_non_sensitive_values_untouched() -> None:
    assert redact_mapping({"symbol": "BTC/USDT", "qty": 1}) == {"symbol": "BTC/USDT", "qty": 1}


def test_emitted_json_log_contains_no_secret(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", LogFormat.JSON)
    get_logger("test").info(
        "exchange.connect", api_key="AKIA-DO-NOT-LOG", url="https://u:pw-do-not-log@x.io/"
    )
    line = capsys.readouterr().out.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["event"] == "exchange.connect"
    assert record["level"] == "info"
    assert record["timestamp"].endswith("Z")
    assert "AKIA-DO-NOT-LOG" not in line
    assert "pw-do-not-log" not in line
