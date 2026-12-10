"""The agent loop (SPEC §4.1): model chooses tools until a final decision, within hard limits."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from trailmice.adapters.calendar import Calendar
from trailmice.adapters.crm import CRM
from trailmice.adapters.faults import AdapterError
from trailmice.adapters.kb import KnowledgeBase
from trailmice.adapters.llm.base import LLMClient, LLMError, Message
from trailmice.agent.prompt import load_system_prompt, render_inquiry
from trailmice.config import Settings
from trailmice.domain import Inquiry, Priority
from trailmice.store.sqlite_store import InquiryStore
from trailmice.tools.base import INVALID_CALL_CODES, RunContext, ToolRegistry
from trailmice.tools.builtin import EscalateArgs, EscalationReason, default_registry, escalate

NUDGE = "You must call a tool. Finish with exactly one of: submit_draft, escalate, mark_spam."


@dataclass
class RunResult:
    inquiry: Inquiry
    run_id: str | None
    end_reason: str  # decided | max_steps | invalid_tool_calls | budget_exceeded | error | idle


class AgentRunner:
    def __init__(
        self,
        settings: Settings,
        store: InquiryStore,
        crm: CRM,
        kb: KnowledgeBase,
        calendar: Calendar,
        llm: LLMClient,
        registry: ToolRegistry | None = None,
    ) -> None:
        self.s = settings
        self.store = store
        self.crm = crm
        self.kb = kb
        self.calendar = calendar
        self.llm = llm
        self.registry = registry or default_registry()
        self.system_prompt = load_system_prompt(settings.prompts_dir, settings.prompt_version)

    def run_next(self) -> RunResult | None:
        """Claim the next workable inquiry and process it. None if the queue is empty."""
        inq = self.store.claim_next(self.s.lease_seconds, self.s.max_attempts)
        if inq is None:
            return None
        return self.process(inq)

    def process(self, inq: Inquiry) -> RunResult:
        # Resolve the CRM contact first; if the CRM is down, retry later.
        if inq.contact_id is None:
            try:
                contact_id = self.crm.find_or_create_contact(inq.contact_email, inq.contact_name, inq.company)
            except AdapterError as e:
                return RunResult(self.store.fail(inq.id, f"contact lookup failed: {e}"), None, "error")
            self.store.set_contact(inq.id, contact_id)
            inq = self.store.get(inq.id)
        if inq.external_ref is None:
            # Inquiries from the CLI or web form are logged on the CRM timeline; polled ones already are.
            try:
                ref = self.crm.record_inquiry(inq.contact_id, inq.id, inq.subject, inq.body, inq.received_at.isoformat())
            except AdapterError as e:
                return RunResult(self.store.fail(inq.id, f"recording inquiry in CRM failed: {e}"), None, "error")
            self.store.set_external_ref(inq.id, ref)
            inq = self.store.get(inq.id)

        run_id = self.store.start_run(inq.id, self.llm.model, self.s.prompt_version)
        ctx = RunContext(inquiry=inq, crm=self.crm, kb=self.kb, calendar=self.calendar)
        messages: list[Message] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": render_inquiry(inq)},
        ]
        tools = self.registry.schemas()
        tokens_in = tokens_out = 0
        cost = 0.0
        step = 0
        invalid_streak = 0
        end_reason = "max_steps"

        try:
            while step < self.s.max_steps:
                step += 1
                t0 = time.perf_counter()
                resp = self.llm.complete(messages, tools)
                tokens_in += resp.usage.input_tokens
                tokens_out += resp.usage.output_tokens
                cost += resp.cost_usd
                self.store.add_step(
                    run_id, step, "llm", resp.model,
                    {"messages": len(messages)},
                    {"text": resp.text, "tool_calls": [{"name": c.name, "arguments": c.arguments} for c in resp.tool_calls]},
                    True, _ms(t0), resp.usage.input_tokens, resp.usage.output_tokens,
                )
                assistant: Message = {"role": "assistant", "content": resp.text}
                if resp.tool_calls:
                    assistant["tool_calls"] = [
                        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                        for c in resp.tool_calls
                    ]
                messages.append(assistant)

                if not resp.tool_calls:
                    invalid_streak += 1
                    messages.append({"role": "user", "content": NUDGE})
                else:
                    for call in resp.tool_calls:
                        t0 = time.perf_counter()
                        result = self.registry.execute(ctx, call.name, call.arguments)
                        self.store.add_step(run_id, step, "tool", call.name, _safe_json(call.arguments), result,
                                            result["ok"], _ms(t0))
                        messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result, default=str)})
                        code = None if result["ok"] else result["error"]["code"]
                        invalid_streak = invalid_streak + 1 if code in INVALID_CALL_CODES else 0

                if ctx.decision:
                    end_reason = "decided"
                    break
                if invalid_streak >= self.s.max_consecutive_invalid_calls:
                    end_reason = "invalid_tool_calls"
                    break
                if cost > self.s.max_cost_usd or tokens_in + tokens_out > self.s.max_tokens_per_run:
                    end_reason = "budget_exceeded"
                    break
        except LLMError as e:
            self.store.end_run(run_id, end_reason="error", steps=step, input_tokens=tokens_in,
                               output_tokens=tokens_out, cost_usd=cost)
            return RunResult(self.store.fail(inq.id, f"model error: {e}", run_id), run_id, "error")

        if ctx.decision is None:
            # The agent did not decide: a human takes over.
            forced = EscalateArgs(
                reason_code=EscalationReason.UNCERTAIN,
                priority=Priority.MEDIUM,
                reviewer_summary=f"The agent stopped without a decision ({end_reason}) after {step} steps. "
                                 "Please handle this inquiry manually.",
            )
            try:
                escalate(ctx, forced)
            except AdapterError as e:
                self.store.end_run(run_id, end_reason=end_reason, steps=step, input_tokens=tokens_in,
                                   output_tokens=tokens_out, cost_usd=cost)
                return RunResult(self.store.fail(inq.id, f"forced escalation failed: {e}", run_id), run_id, "error")
            self.store.add_step(run_id, step, "system", "forced_escalate", {"reason": end_reason}, {"ok": True}, True)

        d = ctx.decision
        self.store.end_run(run_id, end_reason=end_reason, steps=step, input_tokens=tokens_in,
                           output_tokens=tokens_out, cost_usd=cost)
        final = self.store.complete(
            inq.id, outcome=d.outcome, run_id=run_id, reviewer_summary=d.reviewer_summary, priority=d.priority,
            service_codes=d.service_codes, sources=d.sources, draft_subject=d.draft_subject, draft_body=d.draft_body,
        )
        return RunResult(final, run_id, end_reason)


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def _safe_json(raw: str) -> object:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {"_raw": raw}
