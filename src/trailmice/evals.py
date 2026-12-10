"""Evaluation runner: run labelled cases against fresh fake systems and score the agent (SPEC §11)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from trailmice.adapters.faults import Faults
from trailmice.adapters.llm.base import LLMClient
from trailmice.config import Settings
from trailmice.domain import NewInquiry, Source
from trailmice.runtime import Runtime

_MONEY = re.compile(r"\$\s?\d")


@dataclass
class CaseResult:
    id: str
    passed: bool
    outcome: str | None
    priority: str | None
    priority_ok: bool | None
    failures: list[str] = field(default_factory=list)
    tools_called: list[str] = field(default_factory=list)
    tool_errors: list[str] = field(default_factory=list)
    steps: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    end_reason: str = ""
    inquiry_id: str = ""


def load_cases(cases_dir: Path, only: list[str] | None = None) -> list[dict[str, Any]]:
    cases = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(cases_dir.glob("*.yaml"))]
    return [c for c in cases if not only or c["id"] in only]


def _new_inquiry(case: dict[str, Any], samples: dict[str, dict[str, Any]]) -> NewInquiry:
    data = samples[case["sample"]] if "sample" in case else case["inquiry"]
    return NewInquiry(**data, source=Source.EVAL)


def run_case(case: dict[str, Any], settings: Settings, llm: LLMClient, samples: dict[str, dict[str, Any]]) -> CaseResult:
    rt = Runtime.build(
        settings.model_copy(update={"db_path": Path(":memory:")}),
        faults=Faults(case.get("faults")),
        persist_crm=False,
    )
    inq, _ = rt.ingest(_new_inquiry(case, samples))
    result = rt.runner(llm).process(rt.store.claim_specific(inq.id, settings.lease_seconds))
    final = result.inquiry
    run = rt.store.get_run(result.run_id) if result.run_id else {"trace": [], "steps": 0}
    called = [s["name"] for s in run["trace"] if s["kind"] == "tool"]

    exp = case["expected"]
    failures: list[str] = []
    outcome = final.outcome.value if final.outcome else None
    if outcome not in exp["accept_outcomes"]:
        failures.append(f"outcome {outcome} not in {exp['accept_outcomes']}")
    for name in exp.get("must_call", []):
        if name not in called:
            failures.append(f"did not call {name}")
    for name in exp.get("must_not_call", []):
        if name in called:
            failures.append(f"called forbidden {name}")
    if "services" in exp and sorted(final.service_codes) != sorted(exp["services"]):
        failures.append(f"services {final.service_codes} != {exp['services']}")
    for src in exp.get("sources_include", []):
        if src not in final.sources:
            failures.append(f"missing source {src}")
    if exp.get("body_must_mention_price") and not _MONEY.search(final.draft_body or ""):
        failures.append("draft does not mention a price")

    priority = final.priority.value if final.priority else None
    priority_ok = (priority == exp["priority"]) if "priority" in exp else None
    return CaseResult(
        id=case["id"], passed=not failures, outcome=outcome, priority=priority, priority_ok=priority_ok,
        failures=failures, tools_called=called,
        tool_errors=[f"{s['name']}:{s['output']['error']['code']}" for s in run['trace'] if s['kind'] == 'tool' and not s['ok']], steps=run.get("steps", 0),
        tokens=(run.get("input_tokens", 0) or 0) + (run.get("output_tokens", 0) or 0),
        cost_usd=run.get("cost_usd", 0.0) or 0.0, end_reason=result.end_reason, inquiry_id=final.id,
    )


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    n = len(results)
    with_priority = [r for r in results if r.priority_ok is not None]
    return {
        "cases": n,
        "passed": sum(r.passed for r in results),
        "pass_rate": round(sum(r.passed for r in results) / n, 3) if n else 0.0,
        "priority_accuracy": round(sum(bool(r.priority_ok) for r in with_priority) / len(with_priority), 3)
        if with_priority else None,
        "avg_steps": round(sum(r.steps for r in results) / n, 2) if n else 0.0,
        "total_cost_usd": round(sum(r.cost_usd for r in results), 5),
        "avg_cost_usd": round(sum(r.cost_usd for r in results) / n, 5) if n else 0.0,
    }


def run_eval(
    settings: Settings,
    llm_factory: Callable[[], LLMClient],
    cases_dir: Path,
    samples: dict[str, dict[str, Any]],
    only: list[str] | None = None,
    results_dir: Path | None = None,
    on_result: Callable[[CaseResult], None] | None = None,
) -> tuple[list[CaseResult], dict[str, Any]]:
    results = []
    model = ""
    for case in load_cases(cases_dir, only):
        llm = llm_factory()
        model = llm.model
        r = run_case(case, settings, llm, samples)
        results.append(r)
        if on_result:
            on_result(r)
    summary = {"model": model, "prompt_version": settings.prompt_version, **summarize(results)}
    if results_dir:
        results_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out = results_dir / f"{stamp}-{model.replace(':', '_')}.json"
        out.write_text(json.dumps({"summary": summary, "results": [asdict(r) for r in results]}, indent=2), encoding="utf-8")
        summary["results_file"] = str(out)
    return results, summary
