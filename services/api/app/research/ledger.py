"""Hypotheses, cited evidence and the experiment ledger (ADR 0006 §6).

- A hypothesis says what a strategy should show and, before any test, what would refute it.
- Evidence cites a claim the owner reviewed (accepted or corrected). It snapshots the
  claim's statement, its quote (at most 300 characters) and the citation, so the record
  survives the claim's deletion; only the live link is cleared then.
- An experiment declares its trial budget before any trial. Every trial is registered
  before it runs and counts, whatever its outcome, so later multiple-testing corrections
  see every attempt. Trials are counted per strategy across experiments, so opening another
  experiment does not hide earlier attempts.
- Only the quant pipeline (a system principal) records results. No API client can.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, PrincipalKind, audit
from app.research.registry import ConflictError, NotFoundError, RegistryError

MAX_JSON: Final = 16_384
CITABLE_REVIEWS: Final = ("accepted", "corrected")


class ForbiddenError(RegistryError):
    pass


class Stance(StrEnum):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    CONTEXT = "context"


class Outcome(StrEnum):
    REGISTERED = "registered"
    COMPLETED = "completed"
    FAILED = "failed"
    ABANDONED = "abandoned"


@dataclass(frozen=True, slots=True)
class Evidence:
    id: int
    claim_id: int | None
    stance: Stance
    note: str | None
    claim_statement: str
    claim_kind: str
    quote: str
    source_id: int
    source_title: str
    page_start: int | None
    line_start: int
    line_end: int
    created_by: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Hypothesis:
    id: int
    strategy_id: int
    statement: str
    falsification: str
    created_by: str
    created_at: datetime
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True, slots=True)
class Experiment:
    id: int
    strategy_id: int
    hypothesis_id: int | None
    purpose: str
    search_space: dict[str, Any]
    trial_budget: int
    status: str
    close_reason: str | None
    closed_at: datetime | None
    created_by: str
    created_at: datetime
    trials: dict[str, int]

    @property
    def trials_used(self) -> int:
        return sum(self.trials.values())


@dataclass(frozen=True, slots=True)
class Trial:
    experiment_id: int
    ordinal: int
    version_number: int
    parameters: dict[str, Any]
    outcome: Outcome
    result: dict[str, Any] | None
    note: str | None
    finished_at: datetime | None
    created_by: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class LedgerSummary:
    strategy_id: int
    experiments: int
    trials: dict[str, int]

    @property
    def trials_total(self) -> int:
        return sum(self.trials.values())


def _text(value: str, field: str, limit: int) -> str:
    value = value.strip()
    if not 1 <= len(value) <= limit:
        raise ValueError(f"{field} must be 1 to {limit} characters")
    return value


def _json_object(value: dict[str, Any], field: str) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
    if len(encoded) > MAX_JSON:
        raise ValueError(f"{field} must be at most {MAX_JSON} characters of JSON")
    return encoded


async def _require_strategy(conn: AsyncConnection, strategy_id: int) -> None:
    found = (
        await conn.execute(text("SELECT 1 FROM strategies WHERE id = :s"), {"s": strategy_id})
    ).scalar_one_or_none()
    if found is None:
        raise NotFoundError("strategy not found")


async def _require_hypothesis(conn: AsyncConnection, strategy_id: int, hypothesis_id: int) -> None:
    found = (
        await conn.execute(
            text("SELECT 1 FROM strategy_hypotheses WHERE id = :h AND strategy_id = :s"),
            {"h": hypothesis_id, "s": strategy_id},
        )
    ).scalar_one_or_none()
    if found is None:
        raise NotFoundError("hypothesis not found")


# -- hypotheses and evidence ------------------------------------------------------------


async def create_hypothesis(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    statement: str,
    falsification: str,
) -> Hypothesis:
    await _require_strategy(conn, strategy_id)
    hypothesis_id = (
        await conn.execute(
            text(
                "INSERT INTO strategy_hypotheses (strategy_id, statement, falsification, "
                "created_by) VALUES (:s, :st, :f, :p) RETURNING id"
            ),
            {
                "s": strategy_id,
                "st": _text(statement, "statement", 2000),
                "f": _text(falsification, "falsification", 2000),
                "p": principal.id,
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor=principal.name,
        action="research.hypothesis_created",
        payload={"strategy_id": strategy_id, "hypothesis_id": hypothesis_id},
    )
    return next(h for h in await list_hypotheses(conn, strategy_id) if h.id == hypothesis_id)


async def list_hypotheses(conn: AsyncConnection, strategy_id: int) -> list[Hypothesis]:
    await _require_strategy(conn, strategy_id)
    evidence_rows = await conn.execute(
        text(
            """
            SELECT e.*, pr.name AS creator
            FROM hypothesis_evidence e
            JOIN strategy_hypotheses h ON h.id = e.hypothesis_id
            JOIN principals pr ON pr.id = e.created_by
            WHERE h.strategy_id = :s ORDER BY e.id
            """
        ),
        {"s": strategy_id},
    )
    evidence: dict[int, list[Evidence]] = {}
    for r in evidence_rows:
        evidence.setdefault(r.hypothesis_id, []).append(
            Evidence(
                id=r.id,
                claim_id=r.claim_id,
                stance=Stance(r.stance),
                note=r.note,
                claim_statement=r.claim_statement,
                claim_kind=r.claim_kind,
                quote=r.quote,
                source_id=r.source_id,
                source_title=r.source_title,
                page_start=r.page_start,
                line_start=r.line_start,
                line_end=r.line_end,
                created_by=r.creator,
                created_at=r.created_at,
            )
        )
    rows = await conn.execute(
        text(
            """
            SELECT h.id, h.strategy_id, h.statement, h.falsification, pr.name AS creator,
                   h.created_at
            FROM strategy_hypotheses h JOIN principals pr ON pr.id = h.created_by
            WHERE h.strategy_id = :s ORDER BY h.id
            """
        ),
        {"s": strategy_id},
    )
    return [
        Hypothesis(
            id=r.id,
            strategy_id=r.strategy_id,
            statement=r.statement,
            falsification=r.falsification,
            created_by=r.creator,
            created_at=r.created_at,
            evidence=tuple(evidence.get(r.id, ())),
        )
        for r in rows
    ]


async def cite_claim(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    hypothesis_id: int,
    claim_id: int,
    stance: Stance,
    note: str | None = None,
) -> Evidence:
    await _require_hypothesis(conn, strategy_id, hypothesis_id)
    claim = (
        await conn.execute(
            text(
                """
                SELECT k.id, k.review_status,
                       COALESCE(k.corrected_statement, k.statement) AS statement,
                       COALESCE(k.corrected_kind, k.kind) AS kind, k.quote,
                       s.id AS source_id, s.title, c.page_start, c.line_start, c.line_end
                FROM knowledge_claims k
                JOIN knowledge_sources s ON s.id = k.source_id
                JOIN knowledge_chunks c ON c.id = k.chunk_id
                WHERE k.id = :k
                FOR SHARE OF k
                """
            ),
            {"k": claim_id},
        )
    ).one_or_none()
    if claim is None:
        raise NotFoundError("claim not found")
    if claim.review_status not in CITABLE_REVIEWS:
        raise ConflictError(
            f"claim is {claim.review_status}: only accepted or corrected claims can be cited"
        )
    note = _text(note, "note", 1000) if note else None
    evidence_id = (
        await conn.execute(
            text(
                """
                INSERT INTO hypothesis_evidence
                    (hypothesis_id, claim_id, stance, note, claim_statement, claim_kind, quote,
                     source_id, source_title, page_start, line_start, line_end, created_by)
                VALUES (:h, :k, :stance, :note, :st, :kind, :q, :src, :title, :page,
                        :ls, :le, :p)
                ON CONFLICT (hypothesis_id, claim_id) WHERE claim_id IS NOT NULL DO NOTHING
                RETURNING id
                """
            ),
            {
                "h": hypothesis_id,
                "k": claim.id,
                "stance": stance.value,
                "note": note,
                "st": claim.statement,
                "kind": claim.kind,
                "q": claim.quote,
                "src": claim.source_id,
                "title": claim.title,
                "page": claim.page_start,
                "ls": claim.line_start,
                "le": claim.line_end,
                "p": principal.id,
            },
        )
    ).scalar_one_or_none()
    if evidence_id is None:
        raise ConflictError("this claim is already cited for this hypothesis")
    await audit(
        conn,
        actor=principal.name,
        action="research.evidence_cited",
        payload={
            "strategy_id": strategy_id,
            "hypothesis_id": hypothesis_id,
            "evidence_id": evidence_id,
            "claim_id": claim.id,
            "stance": stance.value,
        },
    )
    hypotheses = await list_hypotheses(conn, strategy_id)
    return next(e for h in hypotheses for e in h.evidence if e.id == evidence_id)


# -- experiments and trials -------------------------------------------------------------

_EXPERIMENT_SELECT: Final = """
    SELECT x.id, x.strategy_id, x.hypothesis_id, x.purpose, x.search_space, x.trial_budget,
           x.status, x.close_reason, x.closed_at, pr.name AS creator, x.created_at,
           COALESCE((SELECT jsonb_object_agg(outcome, n) FROM (
               SELECT outcome, count(*) AS n FROM experiment_trials
               WHERE experiment_id = x.id GROUP BY outcome) t), '{}'::jsonb) AS trials
    FROM strategy_experiments x JOIN principals pr ON pr.id = x.created_by
"""


def _experiment(r: Any) -> Experiment:
    return Experiment(
        id=r.id,
        strategy_id=r.strategy_id,
        hypothesis_id=r.hypothesis_id,
        purpose=r.purpose,
        search_space=r.search_space,
        trial_budget=r.trial_budget,
        status=r.status,
        close_reason=r.close_reason,
        closed_at=r.closed_at,
        created_by=r.creator,
        created_at=r.created_at,
        trials={str(k): int(v) for k, v in r.trials.items()},
    )


async def get_experiment(conn: AsyncConnection, strategy_id: int, experiment_id: int) -> Experiment:
    row = (
        await conn.execute(
            text(_EXPERIMENT_SELECT + " WHERE x.id = :x AND x.strategy_id = :s"),
            {"x": experiment_id, "s": strategy_id},
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("experiment not found")
    return _experiment(row)


async def list_experiments(conn: AsyncConnection, strategy_id: int) -> list[Experiment]:
    await _require_strategy(conn, strategy_id)
    rows = await conn.execute(
        text(_EXPERIMENT_SELECT + " WHERE x.strategy_id = :s ORDER BY x.id"), {"s": strategy_id}
    )
    return [_experiment(r) for r in rows]


async def declare_experiment(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    purpose: str,
    search_space: dict[str, Any],
    trial_budget: int,
    hypothesis_id: int | None = None,
) -> Experiment:
    await _require_strategy(conn, strategy_id)
    if hypothesis_id is not None:
        await _require_hypothesis(conn, strategy_id, hypothesis_id)
    if not 1 <= trial_budget <= 10_000:
        raise ValueError("trial_budget must be 1 to 10000")
    experiment_id = (
        await conn.execute(
            text(
                """
                INSERT INTO strategy_experiments
                    (strategy_id, hypothesis_id, purpose, search_space, trial_budget, created_by)
                VALUES (:s, :h, :purpose, CAST(:space AS jsonb), :budget, :p)
                RETURNING id
                """
            ),
            {
                "s": strategy_id,
                "h": hypothesis_id,
                "purpose": _text(purpose, "purpose", 2000),
                "space": _json_object(search_space, "search_space"),
                "budget": trial_budget,
                "p": principal.id,
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor=principal.name,
        action="research.experiment_declared",
        payload={
            "strategy_id": strategy_id,
            "experiment_id": experiment_id,
            "hypothesis_id": hypothesis_id,
            "trial_budget": trial_budget,
        },
    )
    return await get_experiment(conn, strategy_id, experiment_id)


async def close_experiment(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    experiment_id: int,
    reason: str,
) -> Experiment:
    experiment = await _lock_experiment(conn, strategy_id, experiment_id)
    if experiment.status != "open":
        raise ConflictError("experiment is already closed")
    await conn.execute(
        text(
            "UPDATE strategy_experiments SET status = 'closed', closed_at = now(), "
            "close_reason = :r WHERE id = :x"
        ),
        {"r": _text(reason, "reason", 2000), "x": experiment_id},
    )
    await audit(
        conn,
        actor=principal.name,
        action="research.experiment_closed",
        payload={
            "strategy_id": strategy_id,
            "experiment_id": experiment_id,
            "trials": experiment.trials,
        },
    )
    return await get_experiment(conn, strategy_id, experiment_id)


async def _lock_experiment(
    conn: AsyncConnection, strategy_id: int, experiment_id: int
) -> Experiment:
    locked = (
        await conn.execute(
            text(
                "SELECT id FROM strategy_experiments WHERE id = :x AND strategy_id = :s FOR UPDATE"
            ),
            {"x": experiment_id, "s": strategy_id},
        )
    ).scalar_one_or_none()
    if locked is None:
        raise NotFoundError("experiment not found")
    return await get_experiment(conn, strategy_id, experiment_id)


_TRIAL_SELECT: Final = """
    SELECT t.experiment_id, t.ordinal, v.number AS version_number, t.parameters, t.outcome,
           t.result, t.note, t.finished_at, pr.name AS creator, t.created_at
    FROM experiment_trials t
    JOIN strategy_versions v ON v.id = t.version_id
    JOIN principals pr ON pr.id = t.created_by
"""


def _trial(r: Any) -> Trial:
    return Trial(
        experiment_id=r.experiment_id,
        ordinal=r.ordinal,
        version_number=r.version_number,
        parameters=r.parameters,
        outcome=Outcome(r.outcome),
        result=r.result,
        note=r.note,
        finished_at=r.finished_at,
        created_by=r.creator,
        created_at=r.created_at,
    )


async def list_trials(conn: AsyncConnection, strategy_id: int, experiment_id: int) -> list[Trial]:
    await get_experiment(conn, strategy_id, experiment_id)
    rows = await conn.execute(
        text(_TRIAL_SELECT + " WHERE t.experiment_id = :x ORDER BY t.ordinal"),
        {"x": experiment_id},
    )
    return [_trial(r) for r in rows]


async def _get_trial(conn: AsyncConnection, experiment_id: int, ordinal: int) -> Trial:
    row = (
        await conn.execute(
            text(_TRIAL_SELECT + " WHERE t.experiment_id = :x AND t.ordinal = :o"),
            {"x": experiment_id, "o": ordinal},
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("trial not found")
    return _trial(row)


async def register_trial(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    experiment_id: int,
    version_number: int,
    parameters: dict[str, Any],
) -> Trial:
    """Record a trial before it runs. It counts towards the budget whatever happens next."""
    experiment = await _lock_experiment(conn, strategy_id, experiment_id)
    if experiment.status != "open":
        raise ConflictError("experiment is closed")
    if experiment.trials_used >= experiment.trial_budget:
        raise ConflictError(
            f"trial budget of {experiment.trial_budget} is used up; declare a new experiment "
            "(every trial still counts towards the strategy's total)"
        )
    version_id = (
        await conn.execute(
            text("SELECT id FROM strategy_versions WHERE strategy_id = :s AND number = :n"),
            {"s": strategy_id, "n": version_number},
        )
    ).scalar_one_or_none()
    if version_id is None:
        raise NotFoundError("strategy version not found")
    ordinal = experiment.trials_used + 1
    await conn.execute(
        text(
            "INSERT INTO experiment_trials (experiment_id, ordinal, version_id, parameters, "
            "created_by) VALUES (:x, :o, :v, CAST(:params AS jsonb), :p)"
        ),
        {
            "x": experiment_id,
            "o": ordinal,
            "v": version_id,
            "params": _json_object(parameters, "parameters"),
            "p": principal.id,
        },
    )
    await audit(
        conn,
        actor=principal.name,
        action="research.trial_registered",
        payload={
            "strategy_id": strategy_id,
            "experiment_id": experiment_id,
            "ordinal": ordinal,
            "version_number": version_number,
        },
    )
    return await _get_trial(conn, experiment_id, ordinal)


async def register_trials(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    experiment_id: int,
    version_number: int,
    parameters: Sequence[dict[str, Any]],
) -> list[int]:
    """Register several trials at once, all or none: a run that needs more trials than
    the budget has left is refused, never cut short. Returns their ordinals in order."""
    if not parameters:
        raise ValueError("register at least one trial")
    experiment = await _lock_experiment(conn, strategy_id, experiment_id)
    if experiment.status != "open":
        raise ConflictError("experiment is closed")
    left = experiment.trial_budget - experiment.trials_used
    if len(parameters) > left:
        raise ConflictError(
            f"this needs {len(parameters)} trials but only {left} of the experiment's "
            f"{experiment.trial_budget} remain; declare a new experiment with a larger budget"
        )
    version_id = (
        await conn.execute(
            text("SELECT id FROM strategy_versions WHERE strategy_id = :s AND number = :n"),
            {"s": strategy_id, "n": version_number},
        )
    ).scalar_one_or_none()
    if version_id is None:
        raise NotFoundError("strategy version not found")
    first = experiment.trials_used + 1
    ordinals = list(range(first, first + len(parameters)))
    await conn.execute(
        text(
            "INSERT INTO experiment_trials (experiment_id, ordinal, version_id, parameters, "
            "created_by) VALUES (:x, :o, :v, CAST(:params AS jsonb), :p)"
        ),
        [
            {
                "x": experiment_id,
                "o": ordinal,
                "v": version_id,
                "params": _json_object(params, "parameters"),
                "p": principal.id,
            }
            for ordinal, params in zip(ordinals, parameters, strict=True)
        ],
    )
    await audit(
        conn,
        actor=principal.name,
        action="research.trials_registered",
        payload={
            "strategy_id": strategy_id,
            "experiment_id": experiment_id,
            "first_ordinal": first,
            "count": len(ordinals),
            "version_number": version_number,
        },
    )
    return ordinals


@dataclass(frozen=True, slots=True)
class TrialResult:
    ordinal: int
    outcome: Outcome
    result: dict[str, Any] | None
    note: str | None = None


async def record_trial_results(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    experiment_id: int,
    results: Sequence[TrialResult],
) -> None:
    """The pipeline's batch form of ``record_trial_result``, all or none. A trial the
    pipeline registered but did not run (a holdout with nothing chosen) is abandoned,
    with the reason, and still counts."""
    if principal.kind is not PrincipalKind.SYSTEM:
        raise ForbiddenError("only the quant pipeline records trial results")
    for r in results:
        if r.outcome is Outcome.COMPLETED and r.result is None:
            raise ValueError("a completed trial needs a result")
        if r.outcome is not Outcome.COMPLETED and r.result is not None:
            raise ValueError(f"a {r.outcome.value} trial has no result")
        if r.outcome is Outcome.ABANDONED and not r.note:
            raise ValueError("an abandoned trial needs a reason")
        if r.outcome is Outcome.REGISTERED:
            raise ValueError("a result is a final outcome")
    ordinals = [r.ordinal for r in results]
    if not ordinals or len(set(ordinals)) != len(ordinals):
        raise ValueError("give each trial once")
    await _lock_experiment(conn, strategy_id, experiment_id)
    pending = (
        await conn.execute(
            text(
                "SELECT count(*) FROM experiment_trials WHERE experiment_id = :x "
                "AND ordinal = ANY(:o) AND outcome = 'registered'"
            ),
            {"x": experiment_id, "o": ordinals},
        )
    ).scalar_one()
    if pending != len(ordinals):
        raise ConflictError("every trial must exist and still be registered")
    await conn.execute(
        text(
            "UPDATE experiment_trials SET outcome = :o, result = CAST(:r AS jsonb), "
            "note = :n, finished_at = now() WHERE experiment_id = :x AND ordinal = :ord"
        ),
        [
            {
                "o": r.outcome.value,
                "r": _json_object(r.result, "result") if r.result is not None else None,
                "n": _text(r.note, "note", 2000) if r.note else None,
                "x": experiment_id,
                "ord": r.ordinal,
            }
            for r in results
        ],
    )
    counts: dict[str, int] = {}
    for r in results:
        counts[r.outcome.value] = counts.get(r.outcome.value, 0) + 1
    await audit(
        conn,
        actor=principal.name,
        action="research.trials_finished",
        payload={
            "strategy_id": strategy_id,
            "experiment_id": experiment_id,
            "ordinals": [min(ordinals), max(ordinals)],
            "outcomes": counts,
        },
    )


async def _finish(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    experiment_id: int,
    ordinal: int,
    outcome: Outcome,
    result: dict[str, Any] | None,
    note: str | None,
) -> Trial:
    await _lock_experiment(conn, strategy_id, experiment_id)
    trial = await _get_trial(conn, experiment_id, ordinal)
    if trial.outcome is not Outcome.REGISTERED:
        raise ConflictError(f"trial is already {trial.outcome.value}")
    await conn.execute(
        text(
            "UPDATE experiment_trials SET outcome = :o, result = CAST(:r AS jsonb), "
            "note = :n, finished_at = now() WHERE experiment_id = :x AND ordinal = :ord"
        ),
        {
            "o": outcome.value,
            "r": _json_object(result, "result") if result is not None else None,
            "n": _text(note, "note", 2000) if note else None,
            "x": experiment_id,
            "ord": ordinal,
        },
    )
    await audit(
        conn,
        actor=principal.name,
        action="research.trial_finished",
        payload={
            "strategy_id": strategy_id,
            "experiment_id": experiment_id,
            "ordinal": ordinal,
            "outcome": outcome.value,
        },
    )
    return await _get_trial(conn, experiment_id, ordinal)


async def abandon_trial(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    experiment_id: int,
    ordinal: int,
    reason: str,
) -> Trial:
    """Give up on a registered trial. It still counts."""
    return await _finish(
        conn,
        principal,
        strategy_id=strategy_id,
        experiment_id=experiment_id,
        ordinal=ordinal,
        outcome=Outcome.ABANDONED,
        result=None,
        note=reason,
    )


async def record_trial_result(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    experiment_id: int,
    ordinal: int,
    outcome: Outcome,
    result: dict[str, Any] | None,
    note: str | None = None,
) -> Trial:
    """For the quant pipeline only (M4): results are computed, never typed in."""
    if principal.kind is not PrincipalKind.SYSTEM:
        raise ForbiddenError("only the quant pipeline records trial results")
    if outcome is Outcome.COMPLETED and result is None:
        raise ValueError("a completed trial needs a result")
    if outcome is Outcome.FAILED and result is not None:
        raise ValueError("a failed trial has no result")
    if outcome not in (Outcome.COMPLETED, Outcome.FAILED):
        raise ValueError("the pipeline records completed or failed")
    return await _finish(
        conn,
        principal,
        strategy_id=strategy_id,
        experiment_id=experiment_id,
        ordinal=ordinal,
        outcome=outcome,
        result=result,
        note=note,
    )


async def ledger_summary(conn: AsyncConnection, strategy_id: int) -> LedgerSummary:
    await _require_strategy(conn, strategy_id)
    row = (
        await conn.execute(
            text(
                """
                SELECT (SELECT count(*) FROM strategy_experiments WHERE strategy_id = :s) AS n,
                       COALESCE((SELECT jsonb_object_agg(outcome, c) FROM (
                           SELECT t.outcome, count(*) AS c
                           FROM experiment_trials t
                           JOIN strategy_experiments x ON x.id = t.experiment_id
                           WHERE x.strategy_id = :s GROUP BY t.outcome) g),
                           '{}'::jsonb) AS by_outcome
                """
            ),
            {"s": strategy_id},
        )
    ).one()
    return LedgerSummary(
        strategy_id=strategy_id,
        experiments=row.n,
        trials={str(k): int(v) for k, v in row.by_outcome.items()},
    )
