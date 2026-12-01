"""Build an LLM client from settings (``AGENT_MODEL`` / ``FALLBACK_MODEL``)."""

from __future__ import annotations

from agent.config import Settings
from agent.llm.base import LLMClient, parse_model_spec


def _single(spec: str, settings: Settings, api_key_override: str | None = None) -> LLMClient:
    provider, model = parse_model_spec(spec)
    if provider == "anthropic":
        from agent.llm.anthropic_client import AnthropicClient

        return AnthropicClient(model, api_key=api_key_override or settings.anthropic_api_key)
    from agent.llm.openai_compat import OpenAICompatClient

    key = api_key_override or (
        settings.openrouter_api_key if provider == "openrouter" else settings.openai_api_key
    )
    return OpenAICompatClient(
        model, api_key=key, provider=provider, temperature=settings.temperature
    )


def make_llm(settings: Settings, *, api_key_override: str | None = None) -> LLMClient:
    primary = _single(settings.agent_model, settings, api_key_override)
    if settings.fallback_model:
        from agent.llm.router import RoutedLLMClient

        fallback = _single(settings.fallback_model, settings)
        return RoutedLLMClient(primary, fallback, settings.fallback_model)
    return primary
