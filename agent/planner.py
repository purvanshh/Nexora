"""Prompt builder + LLM chat for the ReAct planner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent.config import Settings, get_settings
from agent.llm.base import LLMClient, parse_model_spec
from agent.llm.openai_compat import OpenAICompatClient
from agent.memory import Memory
from agent.models import LLMResponse

__all__ = ["LLMClient", "OpenAILLMClient", "StubLLMClient", "build_prompt", "spotlight"]


PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


def load_prompt(name: str) -> str:
    path = PROMPTS_DIR / name
    return path.read_text(encoding="utf-8")


_UNTRUSTED_OPEN = "<untrusted_data>"
_UNTRUSTED_CLOSE = "</untrusted_data>"


def spotlight(raw: str) -> str:
    """Wrap tool output as inert data; neutralise attempts to close the wrapper early."""
    cleaned = raw.replace(_UNTRUSTED_CLOSE, "</untrusted-data>").replace(
        _UNTRUSTED_OPEN, "<untrusted-data>"
    )
    return f"{_UNTRUSTED_OPEN}{cleaned}{_UNTRUSTED_CLOSE}"


def build_prompt(
    memory: Memory,
    tools_schema: list[dict[str, Any]],
    system_template: str | None = None,
    *,
    prompt_version: str = "v2",
    defense: bool = False,
) -> tuple[str, list[dict[str, str]]]:
    template = system_template or load_prompt(f"system_{prompt_version}.md")
    facts_block = json.dumps(memory.facts_dict(), indent=2, default=str)
    tools_block = json.dumps(tools_schema, indent=2)
    untrusted = load_prompt("untrusted_policy.md") if defense else ""
    system = (
        template.replace("{tool_schemas}", tools_block)
        .replace("{facts}", facts_block)
        .replace("{untrusted_policy}", untrusted)
        .replace("{task}", memory.task)
    )

    if prompt_version == "v1":
        kickoff = (
            f"Task: {memory.task}\n\n"
            "Call exactly one tool now. Prefer `api` for mail/finance/HR. "
            "After you have amount + due_date, POST /api/invoices, then `finish`."
        )
    else:
        kickoff = f"Task: {memory.task}\n\nCall exactly one tool now."
    messages: list[dict[str, str]] = [{"role": "user", "content": kickoff}]

    for step in memory.steps:
        thought = step.thought or ""
        if step.tool_call:
            messages.append(
                {
                    "role": "assistant",
                    "content": (
                        f"Thought: {thought}\n"
                        f"Action: {step.tool_call.tool}\n"
                        f"Args: {json.dumps(step.tool_call.args)}"
                    ),
                }
            )
        elif thought:
            messages.append({"role": "assistant", "content": f"Thought: {thought}"})
        if step.observation:
            dump = step.observation.model_dump()
            # Keep prompts small so the model keeps using tool calls.
            raw = json.dumps(dump, default=str)
            if len(raw) > 6000:
                raw = raw[:6000] + "...(truncated)"
            if defense:
                raw = spotlight(raw)
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Observation(ok={step.observation.ok}): {raw}\n\n"
                        "Continue: call the next tool."
                    ),
                }
            )

    return system, messages


class OpenAILLMClient(OpenAICompatClient):
    """Backward-compatible constructor: OpenAILLMClient(settings)."""

    def __init__(self, settings: Settings | None = None) -> None:
        settings = settings or get_settings()
        _, model = parse_model_spec(settings.agent_model)
        super().__init__(
            model, api_key=settings.openai_api_key, temperature=settings.temperature
        )


class StubLLMClient:
    """Deterministic LLM for tests: yields a scripted sequence of responses."""

    def __init__(self, script: list[LLMResponse]) -> None:
        self.script = list(script)
        self.calls = 0

    async def chat(
        self,
        *,
        system: str,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        if self.calls >= len(self.script):
            return LLMResponse(
                thought="No more scripted actions",
                is_finish=True,
                summary="Stub LLM exhausted script",
            )
        resp = self.script[self.calls]
        self.calls += 1
        return resp
