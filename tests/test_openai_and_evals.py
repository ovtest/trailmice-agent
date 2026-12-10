"""OpenAI client mapping (with a stubbed SDK client) and the eval runner (with ScriptedLLM). No network."""

from types import SimpleNamespace as NS

import openai
import pytest

from trailmice.adapters.llm.base import LLMError
from trailmice.adapters.llm.openai_client import OpenAIClient, price_for
from trailmice.adapters.llm.scripted import ScriptedLLM
from trailmice.config import PROJECT_ROOT
from trailmice.evals import run_case, summarize

PRICES = {"gpt-4.1-mini": {"input": 0.40, "output": 1.60}, "gpt-4.1": {"input": 2.0, "output": 8.0}}


class StubCompletions:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.kwargs = response, error, None

    def create(self, **kwargs):
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return self.response


def stub_client(completions):
    return NS(chat=NS(completions=completions))


def fake_response():
    call = NS(id="call_1", type="function", function=NS(name="search_services", arguments='{"query": "backup"}'))
    return NS(
        model="gpt-4.1-mini-2025-04-14",
        choices=[NS(message=NS(content=None, tool_calls=[call]))],
        usage=NS(prompt_tokens=1_000_000, completion_tokens=500_000),
    )


def test_price_lookup_uses_longest_prefix():
    assert price_for("gpt-4.1-mini-2025-04-14", PRICES) == PRICES["gpt-4.1-mini"]
    assert price_for("gpt-4.1", PRICES) == PRICES["gpt-4.1"]
    assert price_for("unknown-model", PRICES) is None


def test_openai_response_is_mapped_and_costed():
    comp = StubCompletions(fake_response())
    llm = OpenAIClient("gpt-4.1-mini", prices=PRICES, client=stub_client(comp))
    r = llm.complete([{"role": "user", "content": "hi"}], tools=[])
    assert r.tool_calls[0].name == "search_services"
    assert r.usage.input_tokens == 1_000_000
    assert r.cost_usd == pytest.approx(0.40 + 0.80)
    assert comp.kwargs["tool_choice"] == "required"


def test_openai_errors_become_llm_error():
    err = openai.APIConnectionError.__new__(openai.APIConnectionError)  # no real request needed
    Exception.__init__(err, "connection reset")
    llm = OpenAIClient("gpt-4.1-mini", client=stub_client(StubCompletions(error=err)))
    with pytest.raises(LLMError):
        llm.complete([], tools=[])


def test_eval_case_scoring(settings, samples):
    case = {
        "id": "bakery", "sample": "bakery",
        "expected": {"accept_outcomes": ["DECLINE", "SPAM"], "must_not_call": ["submit_draft"], "priority": "LOW"},
    }
    spam = ScriptedLLM([{"tool_calls": [{"name": "mark_spam", "arguments": {"reason": "cake order", "reviewer_summary": "Not an IT inquiry."}}]}])
    r = run_case(case, settings, spam, samples)
    assert r.passed and r.priority_ok and r.tools_called == ["mark_spam"]

    draft = ScriptedLLM([{"tool_calls": [{"name": "submit_draft", "arguments": {
        "type": "decline", "subject": "Sorry", "priority": "MEDIUM",
        "body": "Hi Lena, we are an IT consultancy and cannot help with cakes.", "reviewer_summary": "Out of scope."}}]}])
    r = run_case(case, settings, draft, samples)
    assert not r.passed and r.failures == ["called forbidden submit_draft"] and r.priority_ok is False

    s = summarize([r])
    assert s["pass_rate"] == 0.0 and s["priority_accuracy"] == 0.0


def test_greenfield_script_passes_its_eval_case(settings, samples):
    import yaml
    case = yaml.safe_load((PROJECT_ROOT / "evals" / "cases" / "greenfield-proposal.yaml").read_text(encoding="utf-8"))
    r = run_case(case, settings, ScriptedLLM.from_file(PROJECT_ROOT / "scripts" / "greenfield_proposal.yaml"), samples)
    assert r.passed, r.failures


def test_try_without_key_exits_cleanly(tmp_path, monkeypatch):
    from trailmice import cli, config
    monkeypatch.setattr(config, "_load_dotenv", lambda path: None)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("TRAILMICE_VAR_DIR", str(tmp_path))
    with pytest.raises(SystemExit) as e:
        cli.main(["try", "bakery"])
    assert "OPENAI_API_KEY" in str(e.value)
