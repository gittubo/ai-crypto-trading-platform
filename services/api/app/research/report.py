"""A strategy's research report (ADR 0006 §6.5): one read-only view of everything the
platform knows about it, as JSON and as Markdown for export.

The report states what has *not* been shown as plainly as what has: its results section
labels every result by kind and says outright which kinds do not exist, and each version
lists the evidence its next lifecycle step still needs, with the paper evidence verdict
that the API passes in for versions in paper trading or eligible for review, the two
states whose next step needs it (ADR 0011 §9a). A backtest is a
simulation: nothing in the report shows that a strategy works.

Cited text from the knowledge base (claim statements and quotes) is included only for a
reader who may read the knowledge base.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, PrincipalKind, Scope
from app.core import accounts
from app.research import backtests, drafting, ledger, registry, tasks
from app.research.lifecycle import (
    EXPLANATIONS,
    RULES,
    Refusal,
    Requirement,
    decide,
    needs_open_entries,
)

REPORT_VERSION: Final = "5"  # 5: paper accounts and the entry pause
NO_RESULTS: Final = (
    "No backtest, paper-trading or live result exists for this strategy. Paper trading "
    "arrives with M7. Nothing in this report is evidence that the strategy works."
)
BACKTESTS_ONLY: Final = (
    "The results below are backtests: simulations on historical data under modelled costs, "
    "not trading. No paper-trading or live result exists for this strategy. A backtest "
    "alone does not show that a strategy works."
)


def _next_steps(
    version: registry.Version,
    principal: Principal,
    evidence: frozenset[Requirement],
    paper_met: bool = False,
    entries: str = accounts.OPEN,
) -> list[dict[str, Any]]:
    """Every move this reader may make from the version's state, and what each still needs.
    A step whose only unmet requirement is the owner's re-authentication is marked
    ``reauthenticate``: the owner can take it by giving the password and a TOTP code."""
    have = registry.satisfied_requirements(version.spec, evidence)
    if paper_met and version.spec.is_executable:
        have |= {Requirement.PAPER_EVIDENCE}
    steps = []
    for rule in RULES:
        if rule.source is not version.state:
            continue
        decision = decide(version.state, rule.target, principal.kind, have)
        if decision.refusal is Refusal.ACTOR_NOT_ALLOWED:
            continue
        unmet = [{"requirement": r.value, "explanation": EXPLANATIONS[r]} for r in decision.unmet]
        # The account is no requirement of the lifecycle: nothing the reader does meets it.
        closed = entries != accounts.OPEN and needs_open_entries(
            rule.source, rule.target, paused=entries in accounts.PAUSED
        )
        if closed:
            unmet.append(
                {
                    "requirement": "account_entries",
                    "explanation": f"account {version.account_id} opens no positions ({entries})",
                }
            )
        steps.append(
            {
                "to_state": rule.target.value,
                "allowed": decision.allowed and not closed,
                "reauthenticate": (
                    principal.kind is PrincipalKind.OWNER
                    and not closed
                    and set(decision.unmet) == {Requirement.OWNER_REAUTHENTICATION}
                ),
                "reduces_exposure": rule.reduces_exposure,
                "unmet": unmet,
            }
        )
    return steps


def _evidence(e: ledger.Evidence, may_read_knowledge: bool) -> dict[str, Any]:
    out = asdict(e)
    if not may_read_knowledge:
        out["claim_statement"] = None
        out["quote"] = None
    return out


def _backtest(run: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "id",
        "label",
        "version_number",
        "experiment_id",
        "snapshot",
        "snapshot_sha256",
        "spec_hash",
        "engine_version",
        "code_revision",
        "costs",
        "policy_version",
        "search_space",
        "first_ordinal",
        "trial_count",
        "status",
        "result",
        "verdicts",
        "error",
        "requested_by",
        "created_at",
        "finished_at",
    )
    return {k: run[k] for k in keys}


async def build_report(
    conn: AsyncConnection,
    principal: Principal,
    strategy_id: int,
    *,
    paper: Mapping[int, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """``paper`` maps a version id to its paper evidence verdict (with ``met``), computed
    by the caller, which may read monitoring; this layer may not."""
    paper = paper or {}
    strategy = await registry.get_strategy(conn, strategy_id)  # NotFoundError
    versions = await registry.list_versions(conn, strategy_id)
    drafts = await drafting.list_drafts(conn, strategy_id)
    drafted = {d["version_number"]: d["id"] for d in drafts if d["version_number"] is not None}
    may_read = principal.has_scope(Scope.KNOWLEDGE_READ)
    summary = await ledger.ledger_summary(conn, strategy_id)
    experiments = await ledger.list_experiments(conn, strategy_id)
    runs = await backtests.list_runs(conn, strategy_id)

    paused = await accounts.paused_since(conn)
    states = await accounts.entries_states(conn)
    version_out = []
    for v in versions:
        source = v.derived_from
        derived = None
        if source is not None:
            # How often the same idea was tried before, beside this strategy's backtests.
            # Only the count: nothing the source version achieved is shown as evidence here.
            tried = await ledger.ledger_summary(conn, source.strategy_id)
            derived = {
                "strategy_id": source.strategy_id,
                "number": source.number,
                "trials_total": tried.trials_total,
            }
        transitions = await registry.list_transitions(conn, strategy_id, v.number)
        version_out.append(
            {
                "number": v.number,
                "parent_number": v.parent_number,
                "derived_from": derived,
                "account_id": v.account_id,
                "accounting_model": v.accounting_model,
                "venue_profile": v.venue_profile,
                "entries_paused": accounts.pause_label(paused.get(v.account_id)),
                "state": v.state.value,
                "state_changed_at": v.state_changed_at,
                "executable": v.spec.is_executable,
                "name": v.spec.name,
                "summary": v.spec.summary,
                "market": v.spec.market.model_dump(mode="json"),
                "open_questions": [q.model_dump() for q in v.spec.open_questions],
                "warmup_bars": v.spec.warmup_bars,
                "spec_hash": v.spec_hash,
                "rationale": v.rationale,
                "ai_draft_run": drafted.get(v.number),
                "diff": v.diff,
                "created_by": v.created_by,
                "created_at": v.created_at,
                "transitions": [asdict(t) for t in transitions],
                "next_steps": _next_steps(
                    v,
                    principal,
                    await registry.backtest_evidence(conn, v.id),
                    bool(paper.get(v.id, {}).get("met")),
                    states[v.account_id],
                ),
                "paper_evidence": paper.get(v.id),
                "spec": v.spec.model_dump(mode="json"),
            }
        )
    return {
        "report_version": REPORT_VERSION,
        "generated_at": datetime.now(UTC),
        "strategy": {
            "id": strategy.id,
            "name": strategy.name,
            "created_by": strategy.created_by,
            "created_at": strategy.created_at,
        },
        "results": {
            "backtest": [_backtest(r) for r in runs],
            "paper": [],
            "live": [],
            "statement": BACKTESTS_ONLY
            if any(r["status"] == "succeeded" for r in runs)
            else NO_RESULTS,
        },
        "versions": version_out,
        "hypotheses": [
            {
                **{k: v for k, v in asdict(h).items() if k != "evidence"},
                "evidence": [_evidence(e, may_read) for e in h.evidence],
            }
            for h in await ledger.list_hypotheses(conn, strategy_id)
        ],
        "research_tasks": [
            {
                "id": t.id,
                "version_number": t.version_number,
                "hypothesis_id": t.hypothesis_id,
                "condition": t.condition,
                "breaches": list(t.breaches),
                "basis": t.basis,
                "status": t.status,
                "outcome": t.outcome,
                "close_reason": t.close_reason,
                "created_at": t.created_at,
                "closed_at": t.closed_at,
                "caveat": tasks.CAVEAT,
            }
            for t in await tasks.list_tasks(conn, strategy_id)
        ],
        "knowledge_text_included": may_read,
        "ledger": {
            "experiments": summary.experiments,
            "trials_total": summary.trials_total,
            "trials": summary.trials,
            "items": [
                {
                    "id": x.id,
                    "hypothesis_id": x.hypothesis_id,
                    "purpose": x.purpose,
                    "trial_budget": x.trial_budget,
                    "trials_used": x.trials_used,
                    "trials": x.trials,
                    "status": x.status,
                    "close_reason": x.close_reason,
                }
                for x in experiments
            ],
        },
        "drafts": [
            {
                k: d[k]
                for k in (
                    "id",
                    "status",
                    "version_number",
                    "claim_ids",
                    "cited_claim_ids",
                    "served_model",
                    "prompt_version",
                    "outcome_detail",
                    "requested_by",
                    "created_at",
                )
            }
            for d in drafts
        ],
    }


# -- Markdown --------------------------------------------------------------------------------


def _when(value: Any) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if isinstance(value, datetime) else str(value)


def _line(text: str | None) -> str:
    """One line of report text: newlines folded, so content cannot start a heading."""
    return " ".join((text or "").split())


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}%"


def _segment_line(name: str, e: dict[str, Any] | None) -> str:
    if e is None:
        return f"- {name}: not run"
    s = e["strategy"]
    return (
        f"- {name} ({e['from'][:10]} to {e['to'][:10]}): net {_pct(s['net_return_pct'])}, "
        f"max drawdown {_pct(s['max_drawdown_pct'])}, {s['trade_count']} trades, "
        f"buy-and-hold {_pct(e['buy_and_hold_net_return_pct'])}"
    )


def _backtest_lines(run: dict[str, Any]) -> list[str]:
    head = (
        f"### Backtest {run['id']} (simulated): version {run['version_number']}, "
        f"snapshot {_line(run['snapshot'])}"
    )
    costs = run["costs"]
    lines = [
        head,
        "",
        f"- Status: {run['status']}; {run['trial_count']} trials counted in experiment "
        f"{run['experiment_id']}",
        f"- Snapshot hash `{run['snapshot_sha256'][:16]}`, spec hash `{run['spec_hash'][:16]}`, "
        f"engine {run['engine_version']}, code {run['code_revision'] or 'unknown'}, "
        f"policy {run['policy_version']}",
        f"- Costs per side: fee {costs['fee_bps']:g} bps, half-spread "
        f"{costs['half_spread_bps']:g} bps, slippage {costs['slippage_bps']:g} bps",
    ]
    if run["status"] == "failed":
        return [*lines, f"- Failed: {_line(run['error'])}"]
    result = run["result"]
    if result is None:
        return lines
    split, walk = result["split"], result["walk_forward"]
    lines += [
        _segment_line("In sample, chosen configuration", split["in_sample"]),
        _segment_line("Out of sample", split["out_of_sample"]),
        f"- Walk-forward: {len(walk['folds'])} windows compounded "
        f"{_pct(walk['stitched_return_pct'])}, {walk['test_trades']} trades, "
        f"{walk['profitable_fold_fraction']:.0%} of windows profitable",
    ]
    lines += [f"- Caveat: {_line(c)}" for c in split["caveats"]]
    for v in run["verdicts"]:
        if v["satisfied"]:
            lines.append(f"- {v['requirement']}: met")
        else:
            lines.append(f"- {v['requirement']}: not met ({_line('; '.join(v['reasons']))})")
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    s = report["strategy"]
    out = [
        f"# Research report: {_line(s['name'])}",
        "",
        f"Strategy {s['id']}, created by {s['created_by']} on {_when(s['created_at'])}. "
        f"Report generated {_when(report['generated_at'])} (format {report['report_version']}).",
        "",
        "## Results",
        "",
        f"**{report['results']['statement']}**",
    ]
    for run in report["results"]["backtest"]:
        out += ["", *_backtest_lines(run)]
    out += ["", "## Versions"]
    for v in report["versions"]:
        out += [
            "",
            f"### Version {v['number']}: {_line(v['name'])}",
            "",
            f"- State: **{v['state']}** since {_when(v['state_changed_at'])}",
            f"- Executable: {'yes' if v['executable'] else 'no (open questions)'}",
            f"- Market: {', '.join(v['market']['instruments'])}, {v['market']['timeframe']}, "
            f"{v['market']['market_type']}",
            f"- Parent: {v['parent_number'] or 'none'}; spec hash `{v['spec_hash'][:16]}`",
            f"- Paper account: {v['account_id']} ({v['accounting_model']} accounting), "
            f"venue profile {v['venue_profile']}"
            + (f"; {v['entries_paused']}" if v["entries_paused"] else ""),
            f"- Created by {v['created_by']} on {_when(v['created_at'])}"
            + (f", AI draft run {v['ai_draft_run']}" if v["ai_draft_run"] else ""),
            f"- Rationale: {_line(v['rationale'])}",
        ]
        if v["derived_from"]:
            source = v["derived_from"]
            out.append(
                f"- Copied from strategy {source['strategy_id']} version {source['number']}, "
                f"which had {source['trials_total']} recorded trials. Its results are not "
                "evidence for this version."
            )
        if v["summary"]:
            out.append(f"- Summary: {_line(v['summary'])}")
        if v["open_questions"]:
            out.append("- Open questions:")
            out += [f"  - `{q['path']}`: {_line(q['question'])}" for q in v["open_questions"]]
        paper = v.get("paper_evidence")
        if paper:
            met = "met" if paper["met"] else "not met"
            out.append(
                f"- Paper evidence, policy {paper['policy_version']} (paper results are "
                f"simulated, not live), account {paper['account_id']} "
                f"({paper['accounting_model']} accounting, {paper['venue_profile']} venue): {met}"
                + (f"; {paper['entries_paused']}" if paper["entries_paused"] else "")
                + (f"; {paper['profile_note']}" if paper["profile_note"] else "")
            )
            out += [f"  - {_line(r)}" for r in paper["reasons"]]
        if v["next_steps"]:
            out.append("- Next steps for this reader:")
            for step in v["next_steps"]:
                if step["allowed"]:
                    out.append(f"  - to {step['to_state']}: allowed")
                else:
                    needs = "; ".join(u["explanation"] for u in step["unmet"])
                    out.append(f"  - to {step['to_state']}: blocked, {needs}")
        if v["transitions"]:
            out.append("- History:")
            out += [
                f"  - {_when(t['created_at'])}: {t['from_state']} to {t['to_state']} by "
                f"{t['created_by']} ({_line(t['reason'])})"
                for t in v["transitions"]
            ]
    out += ["", "## Hypotheses"]
    if not report["hypotheses"]:
        out += ["", "None recorded."]
    for h in report["hypotheses"]:
        out += [
            "",
            f"### Hypothesis {h['id']}",
            "",
            f"- Claim: {_line(h['statement'])}",
            f"- Falsified if: {_line(h['falsification'])}",
            f"- Recorded by {h['created_by']} on {_when(h['created_at'])}",
        ]
        for e in h["evidence"]:
            where = f"{_line(e['source_title'])}, lines {e['line_start']}-{e['line_end']}"
            out.append(f"- Evidence ({e['stance']}), {where}:")
            if e["quote"] is not None:
                out.append(f"  > {_line(e['quote'])}")
            else:
                out.append("  (cited text withheld: this reader may not read the knowledge base)")
    out += ["", "## Research tasks from monitoring"]
    if not report["research_tasks"]:
        out += ["", "None opened."]
    else:
        out += ["", f"_{tasks.CAVEAT} Measured in simulated (paper) trading._"]
    for t in report["research_tasks"]:
        state = t["status"] if t["outcome"] is None else f"closed, {t['outcome']}"
        out += [
            "",
            f"### Task {t['id']}: version {t['version_number']}, {t['condition']}",
            "",
            f"- Status: {state}; hypothesis {t['hypothesis_id']}; opened {_when(t['created_at'])}",
            *(
                f"- {_line(b['condition'])}: {_line(b['detail'])} (threshold "
                f"{_line(b['threshold'])})"
                for b in t["breaches"]
            ),
        ]
        if t["close_reason"]:
            out.append(f"- Closed {_when(t['closed_at'])}: {_line(t['close_reason'])}")
    ledger_part = report["ledger"]
    out += [
        "",
        "## Experiment ledger",
        "",
        f"{ledger_part['experiments']} experiments, {ledger_part['trials_total']} trials "
        "(every trial counts, including abandoned and failed ones).",
    ]
    for x in ledger_part["items"]:
        out.append(
            f"- Experiment {x['id']} ({x['status']}): {_line(x['purpose'])}; "
            f"{x['trials_used']} of {x['trial_budget']} trials used"
        )
    out += ["", "## AI drafts", ""]
    if not report["drafts"]:
        out.append("None.")
    for d in report["drafts"]:
        result = f"version {d['version_number']}" if d["version_number"] else d["status"]
        out.append(
            f"- Run {d['id']} by {d['requested_by']}: {result}; model "
            f"{d['served_model'] or 'none'}, prompt {d['prompt_version']}, claims "
            f"{', '.join(map(str, d['claim_ids']))}"
        )
    return "\n".join(out) + "\n"
