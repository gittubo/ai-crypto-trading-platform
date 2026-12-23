"""What a venue declares it can do (design §2.1, §2.4, §8.2, §11; plan PH-1).

The declaration must be true, versioned and immutable. Anything not known takes the
conservative value, and an adapter without a valid clock-skew limit does not start (T52).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from pydantic import ValidationError
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.execution import paper
from app.execution.adapter import OrderRefusedError
from app.execution.capabilities import (
    ATOMIC_OCO,
    CONSERVATIVE,
    LEGACY_PAPER,
    PAPER_PROFILES,
    AmendMode,
    BreachedStop,
    Capabilities,
    CapabilityVersionConflictError,
    CidDedupe,
    ClockSkewError,
    NativeOco,
    OcoOnPartialFill,
    RejectCategory,
    SellReservation,
    check_clock_skew,
    paper_capabilities,
    record_capabilities,
)
from tests.conftest import alembic_config, migrate_to_empty, requires_db

ZERO = timedelta(0)


def needs_db(test: Callable[..., None]) -> Callable[..., None]:
    for mark in requires_db:
        mark(test)
    return test


def declared(**over: Any) -> Capabilities:
    fields: dict[str, Any] = {
        "venue": "somewhere",
        "profile": "unproven",
        "version": 1,
        "reject_categories": {},
        "clock_skew_max": timedelta(milliseconds=250),
    } | over
    return Capabilities(**fields)


# -- unknown means the conservative value ------------------------------------------------


def test_everything_undeclared_takes_the_conservative_value() -> None:
    c = declared()
    assert c.sell_reservation is SellReservation.INDEPENDENT
    assert c.native_oco is NativeOco.NONE
    assert c.oco_on_partial_fill is OcoOnPartialFill.UNKNOWN
    assert c.amend is AmendMode.NONE
    assert c.breached_stop is BreachedStop.UNKNOWN
    assert c.cid_dedupe is CidDedupe.UNKNOWN
    assert c.lookup_settle is None  # unknown: "not found" is never taken as reliable
    assert c.transfers_readable is False
    assert c.consistent_snapshot is False


@pytest.mark.parametrize("missing", ["reject_categories", "clock_skew_max", "version", "profile"])
def test_what_has_no_safe_default_must_be_declared(missing: str) -> None:
    fields = declared().model_dump()
    del fields[missing]
    with pytest.raises(ValidationError, match=missing):
        Capabilities(**fields)


def test_a_declaration_cannot_be_changed_in_place() -> None:
    with pytest.raises(ValidationError):
        LEGACY_PAPER.version = 2  # type: ignore[misc]
    with pytest.raises(TypeError):
        LEGACY_PAPER.reject_categories["x"] = RejectCategory.TRANSIENT  # type: ignore[index]


# -- the legacy profile is described truthfully, and only there (M3) ----------------------


def test_the_legacy_paper_profile_says_what_the_venue_does_today() -> None:
    c = LEGACY_PAPER
    assert (c.venue, c.profile, c.version) == (paper.VENUE, "legacy_paper", 2)
    assert c.sell_reservation is SellReservation.SHARED
    assert c.native_oco is NativeOco.ATTACHED_TO_STOP
    assert c.oco_on_partial_fill is OcoOnPartialFill.CANCELS_OTHER
    assert c.amend is AmendMode.NONE
    assert c.breached_stop is BreachedStop.UNKNOWN
    assert c.cid_dedupe is CidDedupe.PERMANENT
    assert c.lookup_settle == ZERO
    assert c.transfers_readable is False
    assert c.consistent_snapshot is True
    assert c.clock_skew_max == ZERO


@pytest.mark.parametrize(
    "legacy_only",
    [
        {"sell_reservation": SellReservation.SHARED},
        {"native_oco": NativeOco.ATTACHED_TO_STOP},
    ],
)
@pytest.mark.parametrize("profile", ["conservative", "atomic_oco", "unproven"])
def test_legacy_only_values_are_refused_on_any_other_profile(
    profile: str, legacy_only: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError, match="legacy_paper"):
        declared(profile=profile, **legacy_only)


def test_the_new_profiles_declare_what_the_design_says() -> None:
    """T69, §11. What each declares is what ``test_profiles`` shows the venue doing."""
    for c in (CONSERVATIVE, ATOMIC_OCO):
        assert (c.venue, c.version) == (paper.VENUE, 1)
        assert c.sell_reservation is SellReservation.INDEPENDENT
        assert c.breached_stop is BreachedStop.REJECT
        assert c.cid_dedupe is CidDedupe.PERMANENT
        assert c.classify("insufficient_balance") is RejectCategory.INSUFFICIENT_BALANCE
        assert c.classify("price_breached") is RejectCategory.PRICE_BREACHED
        assert paper_capabilities(ZERO, c.profile) == c
    assert CONSERVATIVE.profile == "conservative"
    assert CONSERVATIVE.native_oco is NativeOco.NONE
    assert CONSERVATIVE.oco_on_partial_fill is OcoOnPartialFill.UNKNOWN
    assert ATOMIC_OCO.profile == "atomic_oco"
    assert ATOMIC_OCO.native_oco is NativeOco.ATOMIC_PAIR
    assert ATOMIC_OCO.oco_on_partial_fill is OcoOnPartialFill.CANCELS_OTHER


@needs_db
def test_the_database_labels_records_with_the_declared_versions(db_url: str) -> None:
    for name, declared_as in PAPER_PROFILES.items():

        async def labelled(conn: AsyncConnection, n: str = name) -> Any:
            return await conn.scalar(text("SELECT paper_profile_version(:p)"), {"p": n})

        assert on_db(db_url, labelled) == declared_as.version


# -- clock skew (T52) ----------------------------------------------------------------------


def test_a_missing_clock_skew_limit_is_refused() -> None:
    with pytest.raises(ClockSkewError, match="clock_skew_max"):
        check_clock_skew(None, lower=ZERO, upper=ZERO)


@pytest.mark.parametrize("millis", [-1, 99, 5001])
def test_a_clock_skew_limit_outside_its_bounds_is_refused(millis: int) -> None:
    with pytest.raises(ClockSkewError):
        check_clock_skew(
            timedelta(milliseconds=millis),
            lower=timedelta(milliseconds=100),
            upper=timedelta(seconds=5),
        )


@pytest.mark.parametrize("millis", [100, 5000])
def test_a_clock_skew_limit_on_a_bound_is_accepted(millis: int) -> None:
    value = timedelta(milliseconds=millis)
    assert (
        check_clock_skew(value, lower=timedelta(milliseconds=100), upper=timedelta(seconds=5))
        == value
    )


def test_paper_starts_only_with_a_skew_limit_of_zero() -> None:
    assert paper_capabilities(ZERO) == LEGACY_PAPER
    for wrong in (None, timedelta(microseconds=1), timedelta(microseconds=-1)):
        with pytest.raises(ClockSkewError):
            paper_capabilities(wrong)


# -- refusals -----------------------------------------------------------------------------


def test_a_refusal_with_no_mapping_is_unknown() -> None:
    c = declared(reject_categories={"busy": RejectCategory.TRANSIENT})
    assert c.classify("busy") is RejectCategory.TRANSIENT
    assert c.classify("something new") is RejectCategory.UNKNOWN
    assert c.classify(None) is RejectCategory.UNKNOWN


def test_every_refusal_the_paper_venue_makes_carries_a_mapped_code() -> None:
    never_legacy = {
        paper.PaperRefusal.INSUFFICIENT_BALANCE,
        paper.PaperRefusal.PRICE_BREACHED,
        paper.PaperRefusal.TAKE_PROFIT_REFUSED,
        paper.PaperRefusal.UNPRICED_BUY,
    }
    every = {str(c) for c in paper.PaperRefusal}
    assert set(LEGACY_PAPER.reject_categories) == every - never_legacy
    for profile in (CONSERVATIVE, ATOMIC_OCO):
        assert set(profile.reject_categories) == every
        assert RejectCategory.TRANSIENT not in profile.reject_categories.values()
    # None of today's refusals is a rule the platform could satisfy by trying again, so
    # none may be retried automatically.
    assert set(LEGACY_PAPER.reject_categories.values()) == {RejectCategory.UNKNOWN}
    source = Path(paper.__file__).read_text(encoding="utf-8")
    raised = source.count("raise OrderRefusedError(")
    assert raised > 0
    assert raised == source.count("code=PaperRefusal.")


def test_a_refusal_code_leaves_the_recorded_reason_unchanged() -> None:
    assert str(OrderRefusedError("no such order", code="no_such_order")) == "no such order"
    assert OrderRefusedError("busy").code is None


# -- the stored record --------------------------------------------------------------------


@pytest.fixture
def db_url(migrated_db_url: str) -> str:
    return migrated_db_url


def on_db(url: str, step: Callable[[AsyncConnection], Awaitable[Any]]) -> Any:
    async def go() -> Any:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                return await step(conn)
        finally:
            await engine.dispose()

    return asyncio.run(go())


@needs_db
def test_recording_is_idempotent_and_keeps_the_declaration(db_url: str) -> None:
    first = on_db(db_url, lambda c: record_capabilities(c, LEGACY_PAPER))
    assert on_db(db_url, lambda c: record_capabilities(c, LEGACY_PAPER)) == first

    async def stored(conn: AsyncConnection) -> Any:
        return (await conn.execute(text("SELECT * FROM venue_capabilities"))).one()

    row = on_db(db_url, stored)
    assert (row.id, row.venue, row.profile, row.version) == (first, "paper", "legacy_paper", 2)
    assert (
        Capabilities(venue=row.venue, profile=row.profile, version=row.version, **row.capabilities)
        == LEGACY_PAPER
    )


@needs_db
def test_changed_content_needs_a_new_version(db_url: str) -> None:
    on_db(db_url, lambda c: record_capabilities(c, declared()))
    changed = declared(transfers_readable=True)
    with pytest.raises(CapabilityVersionConflictError, match="version"):
        on_db(db_url, lambda c: record_capabilities(c, changed))
    newer = declared(transfers_readable=True, version=2)
    assert on_db(db_url, lambda c: record_capabilities(c, newer)) > 0


INSERT = (
    "INSERT INTO venue_capabilities (venue, profile, version, capabilities) "
    "VALUES ('paper', '{profile}', {version}, '{body}'::jsonb)"
)


@needs_db
@pytest.mark.parametrize(
    "statement",
    [
        INSERT.format(profile="conservative", version=1, body='{"sell_reservation": "shared"}'),
        INSERT.format(profile="atomic_oco", version=1, body='{"native_oco": "attached_to_stop"}'),
        INSERT.format(profile="conservative", version=1, body='{"sell_reservation": ["shared"]}'),
        INSERT.format(profile="conservative", version=1, body='{"native_oco": "ATTACHED_TO_STOP"}'),
        INSERT.format(profile="legacy_paper", version=0, body="{}"),
        INSERT.format(profile="legacy_paper", version=1, body="[]"),
    ],
)
def test_the_database_refuses_a_false_or_malformed_record(db_url: str, statement: str) -> None:
    engine = create_engine(db_url)
    try:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text(statement))
    finally:
        engine.dispose()


@needs_db
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE venue_capabilities SET version = 9",
        "DELETE FROM venue_capabilities",
        "TRUNCATE venue_capabilities",
    ],
)
def test_the_record_is_append_only(db_url: str, statement: str) -> None:
    on_db(db_url, lambda c: record_capabilities(c, LEGACY_PAPER))
    engine = create_engine(db_url)
    try:
        with pytest.raises(DBAPIError, match="append-only"), engine.begin() as conn:
            conn.execute(text(statement))
    finally:
        engine.dispose()


# -- migration 0038 (T98) -----------------------------------------------------------------

# Columns are numbered by their order: PostgreSQL never reuses the number of a dropped one.
SCHEMA = """
SELECT 'column', table_name || '.' || column_name || ' ' || data_type || ' ' || is_nullable
       || ' ' || coalesce(column_default, '') || ' ' || coalesce(identity_generation, '')
       || ' ' || coalesce(character_maximum_length::text, '')
       || ' ' || row_number() OVER (PARTITION BY table_name ORDER BY ordinal_position)
       || ' ' || udt_name || ' ' || coalesce(numeric_precision::text, '')
       || ' ' || coalesce(numeric_scale::text, '')
  FROM information_schema.columns WHERE table_schema = 'public'
UNION ALL
SELECT 'constraint', conrelid::regclass || ' ' || conname || ' ' || pg_get_constraintdef(oid)
       || ' ' || convalidated
  FROM pg_constraint WHERE connamespace = 'public'::regnamespace AND conrelid <> 0
UNION ALL
SELECT 'relation', relname || ' ' || relkind::text || ' ' || coalesce(relacl::text, '')
  FROM pg_class WHERE relnamespace = 'public'::regnamespace
UNION ALL
SELECT 'enum', enumtypid::regtype || ' ' || enumlabel || ' ' || enumsortorder FROM pg_enum
UNION ALL
SELECT 'index', indexdef FROM pg_indexes WHERE schemaname = 'public'
UNION ALL
SELECT 'trigger', pg_get_triggerdef(oid) || ' ' || tgenabled::text
  FROM pg_trigger WHERE NOT tgisinternal
UNION ALL
SELECT 'function', pg_get_functiondef(p.oid) FROM pg_proc p
 WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'f'
   AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
ORDER BY 1, 2
"""


def schema(engine: Engine) -> list[tuple[str, str]]:
    with engine.connect() as conn:
        return [(kind, definition) for kind, definition in conn.execute(text(SCHEMA))]


@needs_db
def test_the_migration_is_reversible_and_keeps_existing_rows(db_url: str) -> None:
    cfg, engine = alembic_config(db_url), create_engine(db_url)

    def events() -> list[Any]:
        with engine.connect() as conn:
            return list(conn.execute(text("SELECT * FROM audit_events ORDER BY id")))

    try:
        # From empty, not by a downgrade: a change 0038 failed to undo must show.
        migrate_to_empty(db_url)
        command.upgrade(cfg, "0037")
        before = schema(engine)
        assert not any("venue_capabilities" in d for _, d in before)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO audit_events (id, actor, action) "
                    "VALUES (gen_random_uuid(), 'test', 'test.event')"
                )
            )
        kept = events()
        command.upgrade(cfg, "0038")
        after = schema(engine)
        assert any("venue_capabilities" in d for _, d in after)
        command.downgrade(cfg, "0037")
        assert schema(engine) == before
        command.upgrade(cfg, "0038")
        assert schema(engine) == after
        assert events() == kept
    finally:
        engine.dispose()


@needs_db
def test_the_downgrade_refuses_to_drop_records(db_url: str) -> None:
    on_db(db_url, lambda c: record_capabilities(c, LEGACY_PAPER))
    cfg, engine = alembic_config(db_url), create_engine(db_url)
    try:
        command.downgrade(cfg, "0038")  # from whatever is head by then
        with pytest.raises(RuntimeError, match="venue_capabilities"):
            command.downgrade(cfg, "0037")
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM venue_capabilities")) == 1
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0038"
    finally:
        engine.dispose()


@needs_db
def test_rows_a_killed_run_left_behind_do_not_block_the_next_one(db_url: str) -> None:
    on_db(db_url, lambda c: record_capabilities(c, LEGACY_PAPER))
    migrate_to_empty(db_url)
    command.upgrade(alembic_config(db_url), "head")
    assert on_db(db_url, lambda c: record_capabilities(c, LEGACY_PAPER)) > 0
