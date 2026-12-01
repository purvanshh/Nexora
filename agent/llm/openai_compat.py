"""OpenAI Chat Completions client (also OpenRouter / Ollama via base_url)."""

from __future__ import annotations

import json
import time
from typing import Any

from openai import AsyncOpenAI

from agent.llm.pricing import cost_usd
from agent.models import LLMResponse, ToolCall

BASE_URLS = {
    "openai": None,
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://localhost:11434/v1",
}


def _supports_temperature(model: str) -> bool:
    # Reasoning-family models only accept the default temperature.
    name = model.split("/")[-1]
    return not (name.startswith(("o1", "o3", "o4", "gpt-5")))


class OpenAICompatClient:
    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        provider: str = "openai",
        temperature: float = 0.0,
        base_url: str | None = None,
    ) -> None:
        self.model = model
        self.provider = provider
        self.temperature = temperature
        self.client = AsyncOpenAI(
            api_key=api_key or ("ollama" if provider == "ollama" else None),
            base_url=base_url or BASE_URLS.get(provider),
        )

    async def chat(
        self,
        *,
        system: str,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        started = time.perf_counter()
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *messages],
        }
        if _supports_temperature(self.model):
            kwargs["temperature"] = self.temperature
        if tools:
            kwargs["tools"] = tools
            # Force a function call every turn; free-text replies stall the loop.
            kwargs["tool_choice"] = "required"
            kwargs["parallel_tool_calls"] = False

        response = await self.client.chat.completions.create(**kwargs)
        latency_ms = int((time.perf_counter() - started) * 1000)
        usage = response.usage
        p_tok = usage.prompt_tokens if usage else 0
        c_tok = usage.completion_tokens if usage else 0
        meta = {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "latency_ms": latency_ms,
            "model": f"{self.provider}:{self.model}",
            "cost_usd": cost_usd(self.model, p_tok, c_tok),
        }
        message = response.choices[0].message
        thought = message.content or ""

        if message.tool_calls:
            call = message.tool_calls[0]
            name = call.function.name
            try:
                args = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            return to_llm_response(name, args, thought, meta)

        return free_text_response(thought, meta)


def to_llm_response(
    name: str, args: dict[str, Any], thought: str, meta: dict[str, Any]
) -> LLMResponse:
    if name == "finish":
        return LLMResponse(
            thought=thought, is_finish=True, summary=str(args.get("summary", thought)), **meta
        )
    return LLMResponse(
        thought=thought,
        is_finish=False,
        tool_call=ToolCall(tool=name, args=args, reasoning=thought),
        **meta,
    )


def free_text_response(thought: str, meta: dict[str, Any]) -> LLMResponse:
    lowered = thought.lower()
    if "finish" in lowered or "task complete" in lowered:
        return LLMResponse(thought=thought, is_finish=True, summary=thought, **meta)
    return LLMResponse(thought=thought, is_finish=False, tool_call=None, **meta)
