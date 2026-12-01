"""Native Anthropic Messages API client for the ReAct planner.

Differences from the OpenAI path, handled here:
- Tools use ``input_schema``; tool calls arrive as ``tool_use`` content blocks.
- Current models reject forced ``tool_choice`` and sampling params, so we use
  ``auto`` and steer with an instruction; a text-only turn is treated like any
  other no-tool response by the loop.
- Server-side refusal fallbacks are enabled on models that support them.
"""

from __future__ import annotations

import time
from typing import Any

from agent.llm.openai_compat import free_text_response, to_llm_response
from agent.llm.pricing import cost_usd
from agent.models import LLMResponse

# Models that accept server-side fallbacks="default" (beta).
_FALLBACK_MODELS = {
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
}
_FALLBACK_BETA = "server-side-fallback-2026-07-01"

_TOOL_INSTRUCTION = (
    "\n\nRespond with exactly one tool call per turn. Do not answer in plain text; "
    "use the `finish` tool to deliver the final answer."
)


def to_anthropic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in tools:
        fn = t.get("function", t)
        out.append(
            {
                "name": fn["name"],
                "description": fn.get("description", ""),
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return out


class AnthropicClient:
    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        effort: str | None = None,
        max_tokens: int = 16000,
    ) -> None:
        import anthropic  # optional dependency: `uv sync --extra providers`

        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.client = anthropic.AsyncAnthropic(api_key=api_key or None)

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
            "max_tokens": self.max_tokens,
            "system": system + (_TOOL_INSTRUCTION if tools else ""),
            "messages": _merge_roles(messages),
            # Cache the stable prefix (tools + system) across loop steps.
            "cache_control": {"type": "ephemeral"},
        }
        if tools:
            kwargs["tools"] = to_anthropic_tools(tools)
            kwargs["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
        if self.effort:
            kwargs["output_config"] = {"effort": self.effort}

        if self.model in _FALLBACK_MODELS:
            response = await self.client.beta.messages.create(
                betas=[_FALLBACK_BETA], fallbacks="default", **kwargs
            )
        else:
            response = await self.client.messages.create(**kwargs)

        latency_ms = int((time.perf_counter() - started) * 1000)
        usage = response.usage
        p_tok = (
            (usage.input_tokens or 0)
            + (getattr(usage, "cache_read_input_tokens", 0) or 0)
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
        )
        c_tok = usage.output_tokens or 0
        meta = {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "latency_ms": latency_ms,
            "model": f"anthropic:{response.model}",
            "cost_usd": cost_usd(response.model, p_tok, c_tok),
        }

        if response.stop_reason == "refusal":
            return LLMResponse(
                thought="Model declined this request.", is_finish=False, tool_call=None, **meta
            )

        thought = "".join(b.text for b in response.content if b.type == "text")
        for block in response.content:
            if block.type == "tool_use":
                args = block.input if isinstance(block.input, dict) else {}
                return to_llm_response(block.name, dict(args), thought, meta)
        return free_text_response(thought, meta)


def _merge_roles(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """Messages must start with a user turn; adjacent same-role turns are merged."""
    merged: list[dict[str, str]] = []
    for m in messages:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1] = {
                "role": m["role"],
                "content": merged[-1]["content"] + "\n\n" + m["content"],
            }
        else:
            merged.append(dict(m))
    if merged and merged[0]["role"] != "user":
        merged.insert(0, {"role": "user", "content": "Begin."})
    return merged
