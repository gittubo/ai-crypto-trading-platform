"""Pure unit tests for auth primitives (no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pyotp
import pytest
from cryptography.exceptions import InvalidTag

from app.auth.service import (
    AuthKeys,
    PasswordPolicyError,
    Principal,
    PrincipalKind,
    Scope,
    _matching_totp_step,
    check_password_policy,
)
from app.core.crypto import SecretBox

ROOT = "r" * 48
NOW = datetime(2026, 12, 10, 12, 0, 15, tzinfo=UTC)


def test_secretbox_round_trip_and_context_binding() -> None:
    box = SecretBox(ROOT, "totp-secret")
    ct = box.encrypt("JBSWY3DPEHPK3PXP", context="principal:1")
    assert "JBSWY3DP" not in ct and ct.startswith("v1:")
    assert box.decrypt(ct, context="principal:1") == "JBSWY3DPEHPK3PXP"
    with pytest.raises(InvalidTag):  # copied onto another row
        box.decrypt(ct, context="principal:2")
    with pytest.raises(InvalidTag):  # different purpose key
        SecretBox(ROOT, "other").decrypt(ct, context="principal:1")
    with pytest.raises(InvalidTag):  # different root key
        SecretBox("x" * 48, "totp-secret").decrypt(ct, context="principal:1")


def test_csrf_is_bound_to_session_and_key() -> None:
    keys = AuthKeys(ROOT)
    token = keys.csrf_for("session-a")
    assert keys.csrf_valid("session-a", token)
    assert not keys.csrf_valid("session-b", token)
    assert not keys.csrf_valid("session-a", None)
    assert not keys.csrf_valid("session-a", "")
    assert not AuthKeys("x" * 48).csrf_valid("session-a", token)


def test_totp_window_is_plus_minus_one_step() -> None:
    secret = pyotp.random_base32()
    totp = pyotp.TOTP(secret)
    current = totp.timecode(NOW)
    for offset in (-1, 0, 1):
        code = totp.generate_otp(current + offset)
        assert _matching_totp_step(secret, code, NOW) == current + offset
    assert _matching_totp_step(secret, totp.generate_otp(current + 2), NOW) is None
    assert _matching_totp_step(secret, totp.at(NOW - timedelta(minutes=2)), NOW) is None
    for bad in ("", "12345", "1234567", "abcdef", " 12345"):
        assert _matching_totp_step(secret, bad, NOW) is None


@pytest.mark.parametrize("password", ["short", "x" * 11, "x" * 257])
def test_password_policy_rejects(password: str) -> None:
    with pytest.raises(PasswordPolicyError):
        check_password_policy(password)


def test_owner_has_every_scope_agent_only_granted_ones() -> None:
    owner = Principal(1, PrincipalKind.OWNER, "o", frozenset())
    agent = Principal(2, PrincipalKind.AGENT, "a", frozenset({Scope.KNOWLEDGE_READ}))
    assert all(owner.has_scope(s) for s in Scope)
    assert agent.has_scope(Scope.KNOWLEDGE_READ)
    assert not agent.has_scope(Scope.KNOWLEDGE_WRITE)
    assert not agent.is_owner
