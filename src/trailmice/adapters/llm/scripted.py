"""ScriptedLLM: replays pre-written model turns. Deterministic, offline, free.

A script is a list of turns. Each turn is either a dict:

    {"text": "optional words", "tool_calls": [{"name": "search_services", "arguments": {...}}]}

(`arguments` may be a dict or a raw string, so tests can feed malformed JSON), or a callable
`(messages) -> dict` for turns that depend on earlier tool results.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from trailmice.adapters.llm.base import LLMResponse, Message, ToolCall, Usage

Turn = dict[str, Any] | Callable[[list[Message]], dict[str, Any]]


class ScriptedLLM:
    def __init__(self, turns: list[Turn], model: str = "scripted") -> None:
        self.turns = list(turns)
        self.model = model
        self.calls: list[list[Message]] = []

    @classmethod
    def from_file(cls, path: Path) -> "ScriptedLLM":
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return cls(data["turns"], model=f"scripted:{path.stem}")

    def complete(self, messages: list[Message], tools: list[dict[str, Any]]) -> LLMResponse:
        self.calls.append([dict(m) for m in messages])
        idx = len(self.calls) - 1
        if idx >= len(self.turns):
            return LLMResponse(text="(script exhausted)", model=self.model)
        turn = self.turns[idx]
        if callable(turn):
            turn = turn(messages)
        calls = []
        for n, tc in enumerate(turn.get("tool_calls", [])):
            args = tc.get("arguments", {})
            raw = args if isinstance(args, str) else json.dumps(args)
            calls.append(ToolCall(id=f"call_{idx}_{n}", name=tc["name"], arguments=raw))
        return LLMResponse(
            text=turn.get("text"),
            tool_calls=calls,
            usage=Usage(input_tokens=sum(len(str(m.get("content") or "")) for m in messages) // 4, output_tokens=50),
            model=self.model,
        )
