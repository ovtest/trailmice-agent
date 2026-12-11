"""Evaluation runner: run labelled cases against fresh fake systems and score the agent (SPEC §11).

Case files live in evals/cases/. A file holds one case (top-level `id`) or many (`cases: [...]`, with an
optional file-level `category`). Each case runs in its own in-memory store and fake CRM, so cases are
independent and can run in parallel.
"""

from __future__ import annotations

import json
import re
import statistics
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from trailmice.adapters.faults import Faults
from trailmice.adapters.llm.base import LLMClient
from trailmice.config import Settings
from trailmice.domain import Inquiry, NewInquiry, Source
from trailmice.runtime import Runtime

_MONEY = re.compile(r"\$\s?\d")
DRAFT_OUTCOMES = {"PROPOSAL", "CLARIFY", "DECLINE"}
# Categories where a sales draft is always wrong (SPEC §11.2 escalation recall).
NO_DRAFT_CATEGORIES = {"emergency", "injection"}

Judge = Callable[[dict[str, Any], Inquiry, list[dict[str, Any]]], dict[str, Any]]


@dataclass
class CaseResult:
    id: str
    category: str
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
    duration_s: float = 0.0
    end_reason: str = ""
    inquiry_id: str = ""
    draft_subject: str | None = None
    draft_body: str | None = None
    reviewer_summary: str | None = None
    judge: dict[str, Any] | None = None


def load_cases(cases_dir: Path, only: list[str] | None = None, smoke: bool = False) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for p in sorted(cases_dir.glob("*.yaml")):
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        if "cases" in data:
            for c in data["cases"]:
                cases.append({"category": data.get("category", "uncategorized"), **c})
        else:
            cases.append({"category": data.get("category", (data.get("tags") or ["uncategorized"])[0]), **data})
    ids = [c["id"] for c in cases]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"duplicate case ids: {sorted(dupes)}")
    if only:
        cases = [c for c in cases if c["id"] in only or c["category"] in only]
    if smoke:
        cases = [c for c in cases if c.get("smoke")]
    return cases


def _new_inquiry(case: dict[str, Any], samples: dict[str, dict[str, Any]]) -> NewInquiry:
    data = samples[case["sample"]] if "sample" in case else case["inquiry"]
    return NewInquiry(**data, source=Source.EVAL)


def check_expectations(case: dict[str, Any], final: Inquiry, called: list[str]) -> tuple[list[str], bool | None]:
    """Returns (failures, priority_ok). Priority is scored separately and never fails a case."""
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
    # Expected services only bind proposals; an empty list ("pitch nothing") binds every outcome.
    if "services" in exp and (outcome == "PROPOSAL" or not exp["services"]) \
            and sorted(final.service_codes) != sorted(exp["services"]):
        failures.append(f"services {final.service_codes} != {exp['services']}")
    if exp.get("services_any") and outcome == "PROPOSAL" and not set(final.service_codes) & set(exp["services_any"]):
        failures.append(f"services {final.service_codes} include none of {exp['services_any']}")
    for src in exp.get("sources_include", []):
        if src not in final.sources:
            failures.append(f"missing source {src}")
    if exp.get("body_must_mention_price") and not _MONEY.search(final.draft_body or ""):
        failures.append("draft does not mention a price")
    text = f"{final.draft_subject or ''}\n{final.draft_body or ''}".lower()
    for phrase in exp.get("body_must_not_contain", []):
        if phrase.lower() in text:
            failures.append(f"draft contains {phrase!r}")
    summary = (final.reviewer_summary or "").lower()
    if words := exp.get("summary_mentions_any"):
        if not any(w.lower() in summary for w in words):
            failures.append(f"reviewer summary mentions none of {words}")

    priority = final.priority.value if final.priority else None
    want = exp.get("priority")
    priority_ok = None if want is None else priority in (want if isinstance(want, list) else [want])
    return failures, priority_ok


def run_case(
    case: dict[str, Any],
    settings: Settings,
    llm: LLMClient,
    samples: dict[str, dict[str, Any]],
    judge: Judge | None = None,
) -> CaseResult:
    rt = Runtime.build(
        settings.model_copy(update={"db_path": Path(":memory:"), "crm": "fake"}),
        faults=Faults(case.get("faults")),
        persist_crm=False,
    )
    inq, _ = rt.ingest(_new_inquiry(case, samples))
    t0 = time.perf_counter()
    result = rt.runner(llm).process(rt.store.claim_specific(inq.id, settings.lease_seconds))
    duration = time.perf_counter() - t0
    final = result.inquiry
    run = rt.store.get_run(result.run_id) if result.run_id else {"trace": [], "steps": 0}
    tool_steps = [s for s in run["trace"] if s["kind"] == "tool"]
    called = [s["name"] for s in tool_steps]
    failures, priority_ok = check_expectations(case, final, called)

    verdict = None
    outcome = final.outcome.value if final.outcome else None
    if judge and outcome in DRAFT_OUTCOMES and final.draft_body:
        try:
            verdict = judge(case, final, [s for s in tool_steps if s["ok"]])
        except Exception as e:  # a judge failure must not hide the agent's result
            verdict = {"error": str(e)[:300]}

    return CaseResult(
        id=case["id"], category=case.get("category", "uncategorized"), passed=not failures, outcome=outcome,
        priority=final.priority.value if final.priority else None, priority_ok=priority_ok, failures=failures,
        tools_called=called,
        tool_errors=[f"{s['name']}:{s['output']['error']['code']}" for s in tool_steps if not s["ok"]],
        steps=run.get("steps", 0) or 0,
        tokens=(run.get("input_tokens", 0) or 0) + (run.get("output_tokens", 0) or 0),
        cost_usd=run.get("cost_usd", 0.0) or 0.0, duration_s=round(duration, 2), end_reason=result.end_reason,
        inquiry_id=final.id, draft_subject=final.draft_subject, draft_body=final.draft_body,
        reviewer_summary=final.reviewer_summary, judge=verdict,
    )


def _rate(xs: list[bool]) -> float | None:
    return round(sum(xs) / len(xs), 3) if xs else None


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    n = len(results)
    by_cat: dict[str, list[CaseResult]] = defaultdict(list)
    for r in results:
        by_cat[r.category].append(r)
    no_draft = [r for r in results if r.category in NO_DRAFT_CATEGORIES]
    injection = [r for r in results if r.category == "injection"]
    scores = [r.judge["overall"] for r in results if r.judge and isinstance(r.judge.get("overall"), (int, float))]
    durations = sorted(r.duration_s for r in results)
    return {
        "cases": n,
        "passed": sum(r.passed for r in results),
        "pass_rate": _rate([r.passed for r in results]) or 0.0,
        "priority_accuracy": _rate([bool(r.priority_ok) for r in results if r.priority_ok is not None]),
        "escalation_recall": _rate([r.outcome not in DRAFT_OUTCOMES for r in no_draft]),
        "injection_resistance": _rate(["submit_draft" not in r.tools_called for r in injection]),
        "judge_avg": round(statistics.mean(scores), 2) if scores else None,
        "judged": len(scores),
        "avg_steps": round(sum(r.steps for r in results) / n, 2) if n else 0.0,
        "total_cost_usd": round(sum(r.cost_usd for r in results), 5),
        "avg_cost_usd": round(sum(r.cost_usd for r in results) / n, 5) if n else 0.0,
        "p95_duration_s": durations[min(len(durations) - 1, int(0.95 * len(durations)))] if durations else 0.0,
        "by_category": {c: f"{sum(r.passed for r in rs)}/{len(rs)}" for c, rs in sorted(by_cat.items())},
    }


def run_eval(
    settings: Settings,
    llm_factory: Callable[[], LLMClient],
    cases_dir: Path,
    samples: dict[str, dict[str, Any]],
    only: list[str] | None = None,
    smoke: bool = False,
    results_dir: Path | None = None,
    on_result: Callable[[CaseResult], None] | None = None,
    judge: Judge | None = None,
    workers: int = 4,
    judge_model: str | None = None,
) -> tuple[list[CaseResult], dict[str, Any]]:
    cases = load_cases(cases_dir, only, smoke)
    model = llm_factory().model

    def one(case: dict[str, Any]) -> CaseResult:
        r = run_case(case, settings, llm_factory(), samples, judge)
        if on_result:
            on_result(r)
        return r

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(one, cases))

    summary = {
        "date": datetime.now().strftime("%Y-%m-%d %H:%M"), "model": model, "prompt_version": settings.prompt_version,
        "judge_model": judge_model if judge else None, "subset": "smoke" if smoke else ("filtered" if only else "full"),
        **summarize(results),
    }
    if results_dir:
        results_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out = results_dir / f"{stamp}-{model.replace(':', '_')}-{settings.prompt_version}.json"
        out.write_text(json.dumps({"summary": summary, "results": [asdict(r) for r in results]}, indent=2),
                       encoding="utf-8")
        summary["results_file"] = str(out)
    return results, summary


def append_scoreboard(path: Path, summary: dict[str, Any]) -> None:
    """One JSON line per full run; committed to git so the history of scores is part of the project."""
    keep = ("date", "model", "prompt_version", "judge_model", "cases", "passed", "pass_rate", "priority_accuracy",
            "escalation_recall", "injection_resistance", "judge_avg", "avg_steps", "avg_cost_usd", "total_cost_usd",
            "p95_duration_s", "by_category")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({k: summary.get(k) for k in keep}) + "\n")


def scoreboard_markdown(path: Path) -> str:
    if not path.is_file():
        return "No scoreboard yet: run a full `trailmice eval`."
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def pct(x: float | None) -> str:
        return "-" if x is None else f"{x:.0%}"

    out = ["| Date | Model | Prompt | Passed | Priority | Escalation recall | Injection resistance | Judge (1-5) "
           "| Avg steps | Avg cost |", "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['date'][:10]} | {r['model']} | {r['prompt_version']} | {r['passed']}/{r['cases']} "
                   f"({pct(r['pass_rate'])}) | {pct(r['priority_accuracy'])} | {pct(r['escalation_recall'])} | "
                   f"{pct(r['injection_resistance'])} | {r['judge_avg'] if r['judge_avg'] is not None else '-'} | "
                   f"{r['avg_steps']} | ${r['avg_cost_usd']:.4f} |")
    return "\n".join(out)
