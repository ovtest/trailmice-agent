"""OpenAI chat-completions client implementing LLMClient."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from trailmice.adapters.llm.base import LLMError, LLMResponse, Message, ToolCall, Usage


def load_prices(path: Path) -> dict[str, dict[str, float]]:
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")).get("models", {})


def price_for(model: str, prices: dict[str, dict[str, float]]) -> dict[str, float] | None:
    """Exact match first, then the longest known prefix (so dated snapshots share their family's price)."""
    if model in prices:
        return prices[model]
    matches = [k for k in prices if model.startswith(k)]
    return prices[max(matches, key=len)] if matches else None


class OpenAIClient:
    def __init__(
        self,
        model: str,
        prices: dict[str, dict[str, float]] | None = None,
        timeout_s: float = 60.0,
        max_retries: int = 3,
        client: Any = None,
    ) -> None:
        from openai import OpenAI  # imported lazily so offline tests don't need the SDK configured

        self.model = model
        self._price = price_for(model, prices or {})
        self._client = client or OpenAI(timeout=timeout_s, max_retries=max_retries)

    @property
    def has_price(self) -> bool:
        return self._price is not None

    def complete(self, messages: list[Message], tools: list[dict[str, Any]]) -> LLMResponse:
        import openai

        try:
            resp = self._client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=tools,
                tool_choice="required",  # the agent must act through tools every turn
                parallel_tool_calls=True,
            )
        except openai.APIError as e:  # covers connection, timeout, auth, rate limit, server errors
            raise LLMError(f"{type(e).__name__}: {e}") from e

        msg = resp.choices[0].message
        calls = [
            ToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments or "{}")
            for tc in (msg.tool_calls or [])
            if tc.type == "function"
        ]
        usage = Usage(
            input_tokens=getattr(resp.usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(resp.usage, "completion_tokens", 0) or 0,
        )
        cost = 0.0
        if self._price:
            cost = (usage.input_tokens * self._price["input"] + usage.output_tokens * self._price["output"]) / 1_000_000
        return LLMResponse(text=msg.content, tool_calls=calls, usage=usage, model=resp.model, cost_usd=cost)
