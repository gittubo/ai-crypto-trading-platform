"""Owner login, sessions and agent tokens. Pure database + crypto; no HTTP here.

Security properties (each pinned by tests):

* One generic failure for every login problem (unknown user, wrong password, wrong or
  reused TOTP code, locked account); the reason goes to the audit log only.
* Unknown usernames still cost one argon2 verification, so timing does not reveal them.
* ``MAX_FAILED_ATTEMPTS`` consecutive failures lock the account for ``LOCKOUT``.
* A TOTP code is accepted at most once (``totp_last_step``).
* Session and agent tokens are 256-bit random values; only their SHA-256 is stored.
* Sessions end at ``SESSION_ABSOLUTE`` after login or ``SESSION_IDLE`` after last use.
"""

from __future__ import annotations

import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.crypto import SecretBox, derive_key, mac, token_digest

MAX_FAILED_ATTEMPTS: Final = 5
LOCKOUT: Final = timedelta(minutes=15)
SESSION_ABSOLUTE: Final = timedelta(hours=12)
SESSION_IDLE: Final = timedelta(hours=2)
MAX_AGENT_TOKEN_TTL: Final = timedelta(days=90)
MIN_PASSWORD_LENGTH: Final = 12
MAX_PASSWORD_LENGTH: Final = 256  # bounds hashing cost per request
TOTP_ISSUER: Final = "AI Crypto Trading Platform"
AGENT_TOKEN_PREFIX: Final = "tpa_"  # noqa: S105 - public token-type marker, not a secret

_hasher = PasswordHasher()  # argon2id, library defaults (RFC 9106 second recommendation)
_DUMMY_HASH: Final = _hasher.hash(secrets.token_urlsafe(16))


class PrincipalKind(StrEnum):
    OWNER = "owner"
    AGENT = "agent"
    SYSTEM = "system"


class Scope(StrEnum):
    """Permissions an agent token can carry. The owner implicitly holds all of them;
    owner-only operations are not scopes at all and can never be granted to an agent."""

    KNOWLEDGE_READ = "knowledge:read"
    KNOWLEDGE_WRITE = "knowledge:write"
    MARKET_DATA_READ = "market_data:read"
    STRATEGIES_READ = "strategies:read"
    STRATEGIES_WRITE = "strategies:write"


class AuthError(Exception):
    """Authentication failed. The message is for logs/audit, never for the client."""


class PasswordPolicyError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Principal:
    id: int
    kind: PrincipalKind
    name: str
    scopes: frozenset[Scope]
    session_id: int | None = None

    @property
    def is_owner(self) -> bool:
        return self.kind is PrincipalKind.OWNER

    def has_scope(self, scope: Scope) -> bool:
        return self.is_owner or scope in self.scopes


@dataclass(frozen=True, slots=True)
class NewSession:
    token: str
    csrf_token: str
    expires_at: datetime


class AuthKeys:
    """Purpose-specific keys derived from APP_SECRET_KEY."""

    def __init__(self, root_secret: str) -> None:
        self.totp_box = SecretBox(root_secret, "totp-secret")
        self._csrf_key = derive_key(root_secret, "csrf")

    def csrf_for(self, session_token: str) -> str:
        return mac(self._csrf_key, token_digest(session_token))

    def csrf_valid(self, session_token: str, presented: str | None) -> bool:
        return presented is not None and secrets.compare_digest(
            self.csrf_for(session_token), presented
        )


# -- audit -------------------------------------------------------------------------------


async def audit(conn: AsyncConnection, *, actor: str, action: str, payload: dict[str, Any]) -> None:
    await conn.execute(
        text(
            "INSERT INTO audit_events (id, actor, action, payload) "
            "VALUES (gen_random_uuid(), :actor, :action, CAST(:payload AS jsonb))"
        ),
        {"actor": actor, "action": action, "payload": json.dumps(payload, default=str)},
    )


# -- owner ---------------------------------------------------------------------------------


def check_password_policy(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"password must be at most {MAX_PASSWORD_LENGTH} characters")


async def create_owner(
    conn: AsyncConnection, keys: AuthKeys, *, name: str, password: str
) -> tuple[int, str]:
    """Create the single owner. Returns (principal id, TOTP provisioning URI).

    The URI contains the TOTP secret: show it once to the person enrolling, never log it.
    """
    check_password_policy(password)
    principal_id = int(
        (
            await conn.execute(
                text("INSERT INTO principals (kind, name) VALUES ('owner', :n) RETURNING id"),
                {"n": name},
            )
        ).scalar_one()
    )
    secret = pyotp.random_base32()
    await conn.execute(
        text(
            "INSERT INTO owner_credentials (principal_id, password_hash, totp_secret_enc) "
            "VALUES (:id, :pw, :totp)"
        ),
        {
            "id": principal_id,
            "pw": _hasher.hash(password),
            "totp": keys.totp_box.encrypt(secret, context=f"principal:{principal_id}"),
        },
    )
    await audit(
        conn, actor=name, action="auth.owner_created", payload={"principal_id": principal_id}
    )
    return principal_id, pyotp.TOTP(secret).provisioning_uri(name=name, issuer_name=TOTP_ISSUER)


async def reset_owner_mfa(conn: AsyncConnection, keys: AuthKeys, *, name: str) -> str:
    """Replace the owner's TOTP secret and end all their sessions. Operator CLI only."""
    row = (
        await conn.execute(
            text("SELECT id FROM principals WHERE kind = 'owner' AND name = :n"), {"n": name}
        )
    ).one_or_none()
    if row is None:
        raise AuthError("no such owner")
    secret = pyotp.random_base32()
    await conn.execute(
        text(
            "UPDATE owner_credentials SET totp_secret_enc = :t, totp_last_step = NULL, "
            "failed_attempts = 0, locked_until = NULL WHERE principal_id = :id"
        ),
        {"id": row.id, "t": keys.totp_box.encrypt(secret, context=f"principal:{row.id}")},
    )
    await revoke_all_sessions(conn, row.id)
    await audit(
        conn, actor="operator-cli", action="auth.owner_mfa_reset", payload={"principal_id": row.id}
    )
    return pyotp.TOTP(secret).provisioning_uri(name=name, issuer_name=TOTP_ISSUER)


async def change_owner_password(
    conn: AsyncConnection, principal: Principal, *, current_password: str, new_password: str
) -> None:
    """Replace the owner's password and end every other session. The caller has already
    re-authenticated the owner with ``current_password`` and a fresh TOTP code; it is
    passed here only to refuse reusing it. Neither password is logged or audited."""
    if principal.kind is not PrincipalKind.OWNER:
        raise AuthError("only the owner has a password")
    check_password_policy(new_password)
    if secrets.compare_digest(new_password.encode(), current_password.encode()):
        raise PasswordPolicyError("the new password must differ from the current one")
    await conn.execute(
        text("UPDATE owner_credentials SET password_hash = :h WHERE principal_id = :id"),
        {"h": _hasher.hash(new_password), "id": principal.id},
    )
    await conn.execute(
        text(
            "UPDATE sessions SET revoked_at = now() WHERE principal_id = :p "
            "AND revoked_at IS NULL AND id IS DISTINCT FROM :keep"
        ),
        {"p": principal.id, "keep": principal.session_id},
    )
    await audit(
        conn,
        actor=principal.name,
        action="auth.password_changed",
        payload={"principal_id": principal.id, "kept_session_id": principal.session_id},
    )


def _matching_totp_step(secret: str, code: str, now: datetime) -> int | None:
    """The time step whose code equals ``code`` within ±1 step of ``now``, else None."""
    # ASCII only: ``isdigit`` accepts other scripts, on which ``compare_digest`` raises. This
    # runs only once the password is right, so an error here would give the password away.
    if not (len(code) == 6 and code.isascii() and code.isdigit()):
        return None
    totp = pyotp.TOTP(secret)
    current = totp.timecode(now)
    for step in (current - 1, current, current + 1):
        candidate = totp.generate_otp(step)
        if secrets.compare_digest(candidate, code):
            return step
    return None


async def authenticate_owner(
    conn: AsyncConnection,
    keys: AuthKeys,
    *,
    name: str,
    password: str,
    totp_code: str,
    now: datetime,
    client: dict[str, Any],
    event: str = "login",
) -> int | AuthError:
    """Verify password + TOTP. Returns the principal id, or an AuthError describing the
    failure. It returns rather than raises so the caller commits the failure counters and
    audit rows written here; the caller then answers with one generic error.

    ``event`` names the audit actions (``auth.<event>_failed`` / ``_succeeded``): "login"
    for a sign-in, "reauth" for the fresh check an owner-only change requires.
    """
    row = (
        await conn.execute(
            text(
                """
                SELECT p.id, p.disabled_at, c.password_hash, c.totp_secret_enc,
                       c.totp_last_step, c.failed_attempts, c.locked_until
                FROM principals p JOIN owner_credentials c ON c.principal_id = p.id
                WHERE p.kind = 'owner' AND p.name = :n
                FOR UPDATE OF c
                """
            ),
            {"n": name},
        )
    ).one_or_none()

    async def fail(reason: str, principal_id: int | None = None) -> AuthError:
        await audit(
            conn,
            actor=name[:100] if principal_id else "anonymous",
            action=f"auth.{event}_failed",
            payload={"reason": reason, "principal_id": principal_id, **client},
        )
        return AuthError(reason)

    if row is None or len(password) > MAX_PASSWORD_LENGTH:
        _verify(_DUMMY_HASH, password[:MAX_PASSWORD_LENGTH])
        return await fail("unknown_user_or_oversized_password")
    if row.disabled_at is not None:
        _verify(_DUMMY_HASH, password)
        return await fail("disabled", row.id)
    if row.locked_until is not None and row.locked_until > now:
        _verify(_DUMMY_HASH, password)
        return await fail("locked", row.id)

    password_ok = _verify(row.password_hash, password)
    step = None
    if password_ok:
        secret = keys.totp_box.decrypt(row.totp_secret_enc, context=f"principal:{row.id}")
        step = _matching_totp_step(secret, totp_code, now)
    replayed = step is not None and row.totp_last_step is not None and step <= row.totp_last_step

    if not password_ok or step is None or replayed:
        attempts = row.failed_attempts + 1
        locked_until = now + LOCKOUT if attempts >= MAX_FAILED_ATTEMPTS else None
        await conn.execute(
            text(
                "UPDATE owner_credentials SET failed_attempts = :a, locked_until = :l "
                "WHERE principal_id = :id"
            ),
            {"a": 0 if locked_until else attempts, "l": locked_until, "id": row.id},
        )
        reason = "bad_password" if not password_ok else "totp_replayed" if replayed else "bad_totp"
        if locked_until:
            await audit(
                conn,
                actor=name,
                action="auth.owner_locked",
                payload={"principal_id": row.id, "until": locked_until},
            )
        return await fail(reason, row.id)

    await conn.execute(
        text(
            "UPDATE owner_credentials SET failed_attempts = 0, locked_until = NULL, "
            "totp_last_step = :s WHERE principal_id = :id"
        ),
        {"s": step, "id": row.id},
    )
    if _hasher.check_needs_rehash(row.password_hash):
        await conn.execute(
            text("UPDATE owner_credentials SET password_hash = :h WHERE principal_id = :id"),
            {"h": _hasher.hash(password), "id": row.id},
        )
    await audit(
        conn,
        actor=name,
        action=f"auth.{event}_succeeded",
        payload={"principal_id": row.id, **client},
    )
    return int(row.id)


async def reauthentication_event(conn: AsyncConnection, principal_id: int) -> uuid.UUID:
    """The audit event of the re-authentication that succeeded in this transaction."""
    found: uuid.UUID = (
        await conn.execute(
            text(
                "SELECT id FROM audit_events WHERE action = 'auth.reauth_succeeded' "
                "AND payload ->> 'principal_id' = CAST(:p AS text) "
                "AND xmin = CAST(pg_current_xact_id() AS xid)"
            ),
            {"p": str(principal_id)},
        )
    ).scalar_one()
    return found


def _verify(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError, UnicodeEncodeError):
        return False


# -- sessions --------------------------------------------------------------------------------


async def create_session(
    conn: AsyncConnection,
    keys: AuthKeys,
    principal_id: int,
    *,
    now: datetime,
    user_agent: str | None,
    client_ip: str | None,
) -> NewSession:
    token = secrets.token_urlsafe(32)
    expires_at = now + SESSION_ABSOLUTE
    await conn.execute(
        text(
            "INSERT INTO sessions (token_hash, principal_id, created_at, last_seen_at, "
            "expires_at, user_agent, client_ip) VALUES (:h, :p, :now, :now, :exp, :ua, :ip)"
        ),
        {
            "h": token_digest(token),
            "p": principal_id,
            "now": now,
            "exp": expires_at,
            "ua": (user_agent or "")[:300] or None,
            "ip": client_ip,
        },
    )
    return NewSession(token=token, csrf_token=keys.csrf_for(token), expires_at=expires_at)


async def resolve_session(conn: AsyncConnection, token: str, *, now: datetime) -> Principal | None:
    row = (
        await conn.execute(
            text(
                """
                SELECT s.id AS session_id, s.last_seen_at, p.id, p.kind, p.name
                FROM sessions s JOIN principals p ON p.id = s.principal_id
                WHERE s.token_hash = :h AND s.revoked_at IS NULL AND s.expires_at > :now
                  AND p.disabled_at IS NULL AND p.kind = 'owner'
                """
            ),
            {"h": token_digest(token), "now": now},
        )
    ).one_or_none()
    if row is None or row.last_seen_at + SESSION_IDLE <= now:
        return None
    if now - row.last_seen_at > timedelta(minutes=1):  # avoid a write on every request
        await conn.execute(
            text("UPDATE sessions SET last_seen_at = :now WHERE id = :id"),
            {"now": now, "id": row.session_id},
        )
    return Principal(row.id, PrincipalKind(row.kind), row.name, frozenset(), row.session_id)


async def revoke_session(conn: AsyncConnection, principal: Principal, *, now: datetime) -> None:
    await conn.execute(
        text("UPDATE sessions SET revoked_at = :now WHERE id = :id AND revoked_at IS NULL"),
        {"now": now, "id": principal.session_id},
    )
    await audit(
        conn,
        actor=principal.name,
        action="auth.logout",
        payload={"session_id": principal.session_id},
    )


async def revoke_all_sessions(conn: AsyncConnection, principal_id: int) -> None:
    await conn.execute(
        text(
            "UPDATE sessions SET revoked_at = now() WHERE principal_id = :p AND revoked_at IS NULL"
        ),
        {"p": principal_id},
    )


# -- agent tokens -----------------------------------------------------------------------------


async def create_agent_token(
    conn: AsyncConnection,
    *,
    agent_name: str,
    scopes: frozenset[Scope],
    ttl: timedelta,
    now: datetime,
) -> str:
    """Issue a token for an agent principal (created on first use). Shown once."""
    if not scopes:
        raise ValueError("an agent token needs at least one scope")
    if not timedelta(0) < ttl <= MAX_AGENT_TOKEN_TTL:
        raise ValueError(f"token lifetime must be within (0, {MAX_AGENT_TOKEN_TTL.days} days]")
    row = (
        await conn.execute(
            text(
                """
                INSERT INTO principals (kind, name) VALUES ('agent', :n)
                ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name
                RETURNING id, kind
                """
            ),
            {"n": agent_name},
        )
    ).one()
    if row.kind != PrincipalKind.AGENT:
        raise ValueError(f"principal {agent_name!r} exists and is not an agent")
    secret = secrets.token_urlsafe(32)
    token = f"{AGENT_TOKEN_PREFIX}{secret}"
    prefix = token[: len(AGENT_TOKEN_PREFIX) + 8]
    await conn.execute(
        text(
            "INSERT INTO agent_tokens (principal_id, token_hash, token_prefix, scopes, "
            "created_at, expires_at) VALUES (:p, :h, :pre, :s, :now, :exp)"
        ),
        {
            "p": row.id,
            "h": token_digest(token),
            "pre": prefix,
            "s": sorted(s.value for s in scopes),
            "now": now,
            "exp": now + ttl,
        },
    )
    await audit(
        conn,
        actor="operator-cli",
        action="auth.agent_token_created",
        payload={
            "agent": agent_name,
            "prefix": prefix,
            "scopes": sorted(scopes),
            "ttl_s": ttl.total_seconds(),
        },
    )
    return token


async def revoke_agent_token(conn: AsyncConnection, prefix: str, *, now: datetime) -> bool:
    result = await conn.execute(
        text(
            "UPDATE agent_tokens SET revoked_at = :now "
            "WHERE token_prefix = :p AND revoked_at IS NULL"
        ),
        {"now": now, "p": prefix},
    )
    if result.rowcount:
        await audit(
            conn,
            actor="operator-cli",
            action="auth.agent_token_revoked",
            payload={"prefix": prefix},
        )
    return result.rowcount == 1


async def resolve_agent_token(
    conn: AsyncConnection, token: str, *, now: datetime
) -> Principal | None:
    if not token.startswith(AGENT_TOKEN_PREFIX):
        return None
    row = (
        await conn.execute(
            text(
                """
                SELECT t.id AS token_id, t.scopes, t.last_used_at, p.id, p.name
                FROM agent_tokens t JOIN principals p ON p.id = t.principal_id
                WHERE t.token_hash = :h AND t.revoked_at IS NULL AND t.expires_at > :now
                  AND p.kind = 'agent' AND p.disabled_at IS NULL
                """
            ),
            {"h": token_digest(token), "now": now},
        )
    ).one_or_none()
    if row is None:
        return None
    if row.last_used_at is None or now - row.last_used_at > timedelta(minutes=1):
        await conn.execute(
            text("UPDATE agent_tokens SET last_used_at = :now WHERE id = :id"),
            {"now": now, "id": row.token_id},
        )
    scopes = frozenset(Scope(s) for s in row.scopes if s in Scope._value2member_map_)
    return Principal(row.id, PrincipalKind.AGENT, row.name, scopes)
