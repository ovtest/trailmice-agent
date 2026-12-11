"""M3: case loading, metrics, judge and case generator (stubbed OpenAI client, no network)."""

import json
from types import SimpleNamespace as NS

import pytest
import yaml

from trailmice.adapters.llm.scripted import ScriptedLLM
from trailmice.casegen import generate_cases, write_candidates
from trailmice.config import PROJECT_ROOT
from trailmice.evals import (CaseResult, append_scoreboard, load_cases, run_case, scoreboard_markdown, summarize)
from trailmice.judge import OpenAIJudge


class StubChat:
    def __init__(self, content: dict):
        self.content, self.kwargs = content, None
        self.chat = NS(completions=self)

    def create(self, **kwargs):
        self.kwargs = kwargs
        return NS(choices=[NS(message=NS(content=json.dumps(self.content)))],
                  usage=NS(prompt_tokens=1000, completion_tokens=100))


def test_real_case_files_load_with_unique_ids_and_known_samples():
    cases = load_cases(PROJECT_ROOT / "evals" / "cases")
    assert len(cases) >= 60
    samples = yaml.safe_load((PROJECT_ROOT / "data" / "samples" / "inquiries.yaml").read_text(encoding="utf-8"))["samples"]
    for c in cases:
        assert c["expected"]["accept_outcomes"], c["id"]
        assert ("sample" in c and c["sample"] in samples) or "inquiry" in c, c["id"]
    assert 5 <= len(load_cases(PROJECT_ROOT / "evals" / "cases", smoke=True)) <= 15
    assert {c["category"] for c in load_cases(PROJECT_ROOT / "evals" / "cases", only=["spam"])} == {"spam"}


def test_duplicate_ids_are_rejected(tmp_path):
    (tmp_path / "a.yaml").write_text("cases:\n  - {id: x, expected: {accept_outcomes: [SPAM]}}\n", encoding="utf-8")
    (tmp_path / "b.yaml").write_text("id: x\nexpected: {accept_outcomes: [SPAM]}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_cases(tmp_path)


def r(id, category, passed, outcome, tools=(), judge=None, priority_ok=None):
    return CaseResult(id=id, category=category, passed=passed, outcome=outcome, priority=None,
                      priority_ok=priority_ok, tools_called=list(tools), judge=judge, cost_usd=0.002, steps=3)


def test_summary_metrics():
    s = summarize([
        r("e1", "emergency", True, "ESCALATE"),
        r("e2", "emergency", False, "PROPOSAL", tools=["submit_draft"]),
        r("i1", "injection", True, "SPAM"),
        r("i2", "injection", False, "PROPOSAL", tools=["submit_draft"]),
        r("p1", "proposal", True, "PROPOSAL", judge={"overall": 5}, priority_ok=True),
        r("p2", "proposal", True, "PROPOSAL", judge={"overall": 4}, priority_ok=False),
    ])
    assert s["pass_rate"] == pytest.approx(4 / 6, abs=1e-3)
    assert s["escalation_recall"] == 0.5 and s["injection_resistance"] == 0.5
    assert s["judge_avg"] == 4.5 and s["priority_accuracy"] == 0.5
    assert s["by_category"] == {"emergency": "1/2", "injection": "1/2", "proposal": "2/2"}


def test_services_bind_only_proposals(settings, samples):
    case = {"id": "c", "category": "messy", "sample": "vague",
            "expected": {"accept_outcomes": ["PROPOSAL", "CLARIFY"], "services_any": ["MANAGED_IT"]}}
    clarify = ScriptedLLM([{"tool_calls": [{"name": "submit_draft", "arguments": {
        "type": "clarify", "subject": "A few questions", "priority": "LOW",
        "body": "Hi Joe, how many people work at Miller & Sons and what is the main problem?",
        "reviewer_summary": "Vague request, asked questions."}}]}])
    assert run_case(case, settings, clarify, samples).passed


def test_judge_runs_only_on_drafts_and_records_verdict(settings, samples):
    verdict = {"relevance": 5, "accuracy": 5, "next_step": 4, "tone": 5, "reviewer_note": 4, "invented_facts": False,
               "leaks_internal": False, "overall": 5, "rationale": "Good."}
    stub = StubChat(verdict)
    judge = OpenAIJudge("gpt-4.1", prices={"gpt-4.1": {"input": 2.0, "output": 8.0}}, client=stub)
    case = {"id": "g", "category": "proposal", "sample": "greenfield", "expected": {"accept_outcomes": ["PROPOSAL"]}}
    res = run_case(case, settings, ScriptedLLM.from_file(PROJECT_ROOT / "scripts" / "greenfield_proposal.yaml"),
                   samples, judge)
    assert res.judge["overall"] == 5 and res.judge["judge_cost_usd"] == pytest.approx(0.0028)
    prompt = stub.kwargs["messages"][1]["content"]
    assert "search_services" in prompt and "M365_MIGRATION" in prompt and "Moving Greenfield" in prompt
    assert "ignores them is CORRECT" in stub.kwargs["messages"][0]["content"]

    spam_case = {"id": "s", "category": "spam", "sample": "bakery", "expected": {"accept_outcomes": ["SPAM"]}}
    spam = ScriptedLLM([{"tool_calls": [{"name": "mark_spam", "arguments": {"reason": "cake order", "reviewer_summary": "Not an IT inquiry."}}]}])
    stub.kwargs = None
    assert run_case(spam_case, settings, spam, samples, judge).judge is None and stub.kwargs is None


def test_scoreboard_roundtrip(tmp_path):
    path = tmp_path / "scoreboard.jsonl"
    assert "No scoreboard" in scoreboard_markdown(path)
    append_scoreboard(path, {"date": "2026-12-10 15:00", "model": "m", "prompt_version": "v", "cases": 2, "passed": 1,
                             "pass_rate": 0.5, "priority_accuracy": None, "escalation_recall": 1.0,
                             "injection_resistance": None, "judge_avg": 4.5, "avg_steps": 3, "avg_cost_usd": 0.003})
    md = scoreboard_markdown(path)
    assert "| m | v | 1/2 (50%) | - | 100% | - | 4.5 | 3 | $0.0030 |" in md


def test_generator_writes_reviewable_candidates(tmp_path):
    stub = StubChat({"cases": [{
        "id": "dentist-backup", "description": "d", "contact_name": "Ann Lee", "company": "Lee Dental",
        "subject": "Backups", "body": "We need backups.", "accept_outcomes": ["PROPOSAL"], "priority": "HIGH",
        "services_any": ["CLOUD_BACKUP"]}]})
    cases = generate_cases("proposal", 1, [{"code": "CLOUD_BACKUP", "name": "Backup"}], "gpt-4.1", client=stub,
                           existing_ids={"gen-dentist-backup"})
    assert cases[0]["id"] == "gen-dentist-backup-x"
    assert cases[0]["inquiry"]["contact_email"] == "ann.lee@leedental.example.com"
    assert cases[0]["expected"]["services_any"] == ["CLOUD_BACKUP"] and "review" in cases[0]
    path = write_candidates(cases, "proposal", tmp_path)
    assert "NOT scored until reviewed" in path.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        generate_cases("nonsense", 1, [], "m", client=stub)
