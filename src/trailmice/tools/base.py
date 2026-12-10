"""Tool plumbing: run context, tool definition, registry and structured results."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from trailmice.adapters.calendar import Calendar
from trailmice.adapters.crm import CRM
from trailmice.adapters.faults import AdapterError
from trailmice.adapters.kb import KnowledgeBase
from trailmice.domain import Inquiry, Outcome, Priority


@dataclass
class Decision:
    """What a terminal tool decided. The runner turns this into a state change."""

    outcome: Outcome
    reviewer_summary: str
    priority: Priority | None = None
    service_codes: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    draft_subject: str | None = None
    draft_body: str | None = None


@dataclass
class RunContext:
    """Everything a tool may touch during one agent run, plus what the run has seen so far.

    The `seen_*` sets are the grounding evidence: a draft may only cite what tools returned.
    """

    inquiry: Inquiry
    crm: CRM
    kb: KnowledgeBase
    calendar: Calendar
    seen_services: set[str] = field(default_factory=set)
    seen_case_studies: set[str] = field(default_factory=set)
    seen_history: set[str] = field(default_factory=set)
    seen_slots: set[str] = field(default_factory=set)
    availability_failed: bool = False
    decision: Decision | None = None

    @property
    def seen_sources(self) -> set[str]:
        return self.seen_services | self.seen_case_studies | self.seen_history


class ToolError(Exception):
    """A tool refused the call (bad input, policy violation). Returned to the model, not raised."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


Handler = Callable[[RunContext, Any], dict[str, Any]]


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Handler
    terminal: bool = False
    writes: bool = False

    def schema(self) -> dict[str, Any]:
        params = self.args_model.model_json_schema()
        params.pop("title", None)
        return {"type": "function", "function": {"name": self.name, "description": self.description, "parameters": params}}


# Error codes that mean "the model called a tool wrongly" (count toward the invalid-call limit).
INVALID_CALL_CODES = {"unknown_tool", "invalid_arguments"}


class ToolRegistry:
    def __init__(self, tools: list[Tool]) -> None:
        self.tools = {t.name: t for t in tools}

    def schemas(self) -> list[dict[str, Any]]:
        return [t.schema() for t in self.tools.values()]

    def execute(self, ctx: RunContext, name: str, raw_args: str) -> dict[str, Any]:
        """Run a tool. Always returns {"ok": True, "result": ...} or {"ok": False, "error": {...}}."""
        tool = self.tools.get(name)
        if tool is None:
            return _err("unknown_tool", f"No tool named {name!r}. Available: {', '.join(self.tools)}")
        if ctx.decision is not None:
            return _err("already_decided", "A final decision was already made for this inquiry.")
        try:
            data = json.loads(raw_args or "{}")
            args = tool.args_model.model_validate(data)
        except (json.JSONDecodeError, ValidationError) as e:
            return _err("invalid_arguments", _short(str(e)))
        try:
            return {"ok": True, "result": tool.handler(ctx, args)}
        except ToolError as e:
            return _err(e.code, e.message)
        except AdapterError as e:
            return _err(f"{e.system}_unavailable", f"{e.system} is unavailable right now ({e.kind}).")


def _err(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _short(text: str, limit: int = 600) -> str:
    return text if len(text) <= limit else text[:limit] + "..."
