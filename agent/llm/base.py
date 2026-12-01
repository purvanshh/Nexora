"""Provider-neutral client contract."""

from __future__ import annotations

from typing import Any, Protocol

from agent.models import LLMResponse

PROVIDERS = ("openai", "anthropic", "openrouter", "ollama")


class LLMClient(Protocol):
    async def chat(
        self,
        *,
        system: str,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse: ...


def parse_model_spec(spec: str) -> tuple[str, str]:
    """``"anthropic:claude-sonnet-5-5"`` -> ("anthropic", "claude-sonnet-5-5").

    A bare model name is inferred: ``claude-*`` -> anthropic, otherwise openai.
    """
    spec = spec.strip()
    if ":" in spec:
        provider, model = spec.split(":", 1)
        provider = provider.lower()
        if provider not in PROVIDERS:
            raise ValueError(f"Unknown provider {provider!r}; expected one of {PROVIDERS}")
        return provider, model
    if spec.startswith("claude-"):
        return "anthropic", spec
    return "openai", spec
