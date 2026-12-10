"""Provider-neutral LLM interface. Messages and tool schemas use the OpenAI chat format."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

Message = dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON string, exactly as the model produced it


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class LLMResponse:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    cost_usd: float = 0.0


class LLMError(Exception):
    """The model provider failed (network, auth, rate limit after retries)."""


class LLMClient(Protocol):
    model: str

    def complete(self, messages: list[Message], tools: list[dict[str, Any]]) -> LLMResponse: ...
