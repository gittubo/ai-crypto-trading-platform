"""A strategy's research report (ADR 0006 §6.5): one read-only view of everything the
platform knows about it, as JSON and as Markdown for export.

The report states what has *not* been shown as plainly as what has: its results section
says outright that no backtest, paper or live result exists (none can before M4 and M7),
and each version lists the evidence its next lifecycle step still needs. Nothing in it is
evidence that a strategy works.

Cited text from the knowledge base (claim statements and quotes) is included only for a
reader who may read the knowledge base.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, Scope
from app.research import drafting, ledger, registry
from app.research.lifecycle import EXPLANATIONS, RULES, Refusal, decide

REPORT_VERSION: Final = "1"
NO_RESULTS: Final = (
    "No backtest, paper-trading or live result exists for this strategy. Backtests arrive "
    "with M4 and paper trading with M7. Nothing in this report is evidence that the "
    "strategy works."
)


def _next_steps(version: registry.Version, principal: Principal) -> list[dict[str, Any]]:
    """Every move this reader may make from the version's state, and what each still needs."""
    have = registry.satisfied_requirements(version.spec)
    steps = []
    for rule in RULES:
        if rule.source is not version.state:
            continue
        decision = decide(version.state, rule.target, principal.kind, have)
        if decision.refusal is Refusal.ACTOR_NOT_ALLOWED:
            continue
        steps.append(
            {
                "to_state": rule.target.value,
                "allowed": decision.allowed,
                "reduces_exposure": rule.reduces_exposure,
                "unmet": [
                    {"requirement": r.value, "explanation": EXPLANATIONS[r]} for r in decision.unmet
                ],
            }
        )
    return steps


def _evidence(e: ledger.Evidence, may_read_knowledge: bool) -> dict[str, Any]:
    out = asdict(e)
    if not may_read_knowledge:
        out["claim_statement"] = None
        out["quote"] = None
    return out


async def build_report(
    conn: AsyncConnection, principal: Principal, strategy_id: int
) -> dict[str, Any]:
    strategy = await registry.get_strategy(conn, strategy_id)  # NotFoundError
    versions = await registry.list_versions(conn, strategy_id)
    drafts = await drafting.list_drafts(conn, strategy_id)
    drafted = {d["version_number"]: d["id"] for d in drafts if d["version_number"] is not None}
    may_read = principal.has_scope(Scope.KNOWLEDGE_READ)
    summary = await ledger.ledger_summary(conn, strategy_id)
    experiments = await ledger.list_experiments(conn, strategy_id)

    version_out = []
    for v in versions:
        transitions = await registry.list_transitions(conn, strategy_id, v.number)
        version_out.append(
            {
                "number": v.number,
                "parent_number": v.parent_number,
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
                "next_steps": _next_steps(v, principal),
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
        "results": {"backtest": [], "paper": [], "live": [], "statement": NO_RESULTS},
        "versions": version_out,
        "hypotheses": [
            {
                **{k: v for k, v in asdict(h).items() if k != "evidence"},
                "evidence": [_evidence(e, may_read) for e in h.evidence],
            }
            for h in await ledger.list_hypotheses(conn, strategy_id)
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
        "",
        "## Versions",
    ]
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
            f"- Created by {v['created_by']} on {_when(v['created_at'])}"
            + (f", AI draft run {v['ai_draft_run']}" if v["ai_draft_run"] else ""),
            f"- Rationale: {_line(v['rationale'])}",
        ]
        if v["summary"]:
            out.append(f"- Summary: {_line(v['summary'])}")
        if v["open_questions"]:
            out.append("- Open questions:")
            out += [f"  - `{q['path']}`: {_line(q['question'])}" for q in v["open_questions"]]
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
