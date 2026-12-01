"""Pydantic contracts shared across agent layers."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class ToolCall(BaseModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    reasoning: str = ""


class Observation(BaseModel):
    ok: bool
    data: dict[str, Any] | None = None
    error: str | None = None
    duration_ms: int = 0
    evidence: list[str] = Field(default_factory=list)


class Step(BaseModel):
    index: int
    tool_call: ToolCall | None = None
    observation: Observation | None = None
    thought: str = ""


class Fact(BaseModel):
    key: str
    value: Any
    source_step: int


class VerificationResult(BaseModel):
    passed: bool
    checks: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)
    method: str = "api_requery"


class RunResult(BaseModel):
    task: str
    status: Literal["success", "partial", "failed"]
    steps: list[Step] = Field(default_factory=list)
    facts: list[Fact] = Field(default_factory=list)
    verification: VerificationResult | None = None
    summary: str = ""
    evidence_paths: list[str] = Field(default_factory=list)
    started_at: datetime
    ended_at: datetime
    user_aborted: bool = False
    """True when the human chose abort after escalation (expected failure path)."""
    usage: Usage = Field(default_factory=lambda: Usage())
    run_id: str = ""


class LLMResponse(BaseModel):
    """Parsed planner output: either a tool call or a finish signal."""

    thought: str = ""
    is_finish: bool = False
    tool_call: ToolCall | None = None
    summary: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    model: str = ""
    cost_usd: float | None = None


class Usage(BaseModel):
    """Token + cost accounting for one run (summed over planner calls)."""

    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float | None = 0.0
    llm_latency_ms: int = 0
    models: list[str] = Field(default_factory=list)
    model_escalated: bool = False
    policy_blocks: int = 0

    def add(self, resp: LLMResponse) -> None:
        self.llm_calls += 1
        self.prompt_tokens += resp.prompt_tokens
        self.completion_tokens += resp.completion_tokens
        self.llm_latency_ms += resp.latency_ms
        if resp.model and resp.model not in self.models:
            self.models.append(resp.model)
        if resp.cost_usd is None or self.cost_usd is None:
            # Unknown price for any call makes the total unknown, not understated.
            self.cost_usd = None if resp.model else self.cost_usd
        else:
            self.cost_usd += resp.cost_usd


class RememberArgs(BaseModel):
    key: str
    value: Any


class FinishArgs(BaseModel):
    summary: str


RunResult.model_rebuild()
