"""Cost-aware model routing: start cheap, escalate to a stronger model when stuck."""

from __future__ import annotations

from typing import Any

from agent.llm.base import LLMClient
from agent.models import LLMResponse


class RoutedLLMClient:
    """Wraps a primary and a fallback client. The loop calls ``escalate_model``
    when it detects no progress; later calls go to the fallback. One-way switch:
    flapping between models mid-task makes behaviour harder to reason about."""

    def __init__(self, primary: LLMClient, fallback: LLMClient, fallback_name: str) -> None:
        self.primary = primary
        self.fallback = fallback
        self.fallback_name = fallback_name
        self.escalated = False
        self.escalation_reason: str | None = None

    def escalate_model(self, reason: str) -> bool:
        if self.escalated:
            return False
        self.escalated = True
        self.escalation_reason = reason
        return True

    async def chat(
        self,
        *,
        system: str,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        client = self.fallback if self.escalated else self.primary
        return await client.chat(system=system, messages=messages, tools=tools)
