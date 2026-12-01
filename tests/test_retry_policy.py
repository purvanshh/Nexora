"""Retry policy: 4xx is semantic (no retry); 5xx is transient."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from agent.loop import execute_with_retry, is_retryable
from agent.models import Observation, ToolCall
from agent.tools.base import Tool
from agent.tools.registry import ToolRegistry


def test_is_retryable_distinguishes_status_classes() -> None:
    assert is_retryable(Observation(ok=False, data={"status_code": 500}, error="HTTP 500"))
    assert is_retryable(Observation(ok=False, data={"status_code": 503}, error="HTTP 503"))
    assert not is_retryable(
        Observation(ok=False, data={"status_code": 422}, error="HTTP 422: missing sender")
    )
    assert not is_retryable(Observation(ok=False, data={"status_code": 409}, error="HTTP 409"))
    assert is_retryable(Observation(ok=False, error="All connection attempts failed"))


class _Args(BaseModel):
    x: int = 1


class _Always422(Tool):
    name = "api"
    description = "returns 422"
    args_schema = _Args

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, args: BaseModel) -> Observation:
        self.calls += 1
        return Observation(
            ok=False,
            error="HTTP 422: [{'loc': ['body', 'sender'], 'msg': 'Field required'}]",
            data={
                "status_code": 422,
                "body": {"detail": [{"loc": ["body", "sender"], "msg": "Field required"}]},
            },
        )


@pytest.mark.asyncio
async def test_execute_with_retry_does_not_repeat_422() -> None:
    tool = _Always422()
    registry = ToolRegistry()
    registry.register(tool)
    obs = await execute_with_retry(
        registry,
        ToolCall(tool="api", args={"x": 1}),
        retries=2,
    )
    assert not obs.ok
    assert obs.data is not None
    assert obs.data["status_code"] == 422
    assert obs.data.get("retries_exhausted") is False
    assert tool.calls == 1


class _Flaky500ThenOk(Tool):
    name = "api"
    description = "500 then 200"
    args_schema = _Args

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, args: BaseModel) -> Observation:
        self.calls += 1
        if self.calls == 1:
            return Observation(
                ok=False,
                error="HTTP 500",
                data={"status_code": 500, "body": {"detail": "boom"}},
            )
        return Observation(ok=True, data={"status_code": 200, "body": {"ok": True}})


@pytest.mark.asyncio
async def test_execute_with_retry_retries_500() -> None:
    tool = _Flaky500ThenOk()
    registry = ToolRegistry()
    registry.register(tool)
    obs = await execute_with_retry(
        registry,
        ToolCall(tool="api", args={"x": 1}),
        retries=2,
    )
    assert obs.ok
    assert tool.calls == 2
    assert obs.data is not None
    assert obs.data.get("retries_exhausted") is False


@pytest.mark.asyncio
async def test_execute_with_retry_marks_exhausted_on_persistent_500() -> None:
    class Always500(Tool):
        name = "api"
        description = "always 500"
        args_schema = _Args

        def __init__(self) -> None:
            self.calls = 0

        async def run(self, args: BaseModel) -> Observation:
            self.calls += 1
            return Observation(
                ok=False,
                error="HTTP 500",
                data={"status_code": 500, "body": {"detail": "permanent"}},
            )

    tool = Always500()
    registry = ToolRegistry()
    registry.register(tool)
    obs = await execute_with_retry(
        registry,
        ToolCall(tool="api", args={"x": 1}),
        retries=2,
    )
    assert not obs.ok
    # Identical 500 twice -> persistent: stop early rather than spend all retries.
    assert tool.calls == 2
    assert obs.data is not None
    assert obs.data.get("retries_exhausted") is True



class _Always500(Tool):
    name = "api"
    description = "500 forever"
    args_schema = _Args

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, args: BaseModel) -> Observation:
        self.calls += 1
        return Observation(ok=False, error="HTTP 500: boom", data={"status_code": 500})


class _Always503(Tool):
    name = "api"
    description = "503 forever"
    args_schema = _Args

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, args: BaseModel) -> Observation:
        self.calls += 1
        return Observation(ok=False, error="HTTP 503", data={"status_code": 503,
                                                              "retry_after": "0"})


@pytest.mark.asyncio
async def test_identical_500_is_persistent_and_stops_early() -> None:
    tool = _Always500()
    registry = ToolRegistry()
    registry.register(tool)
    obs = await execute_with_retry(registry, ToolCall(tool="api", args={"x": 1}), retries=4)
    assert tool.calls == 2
    assert obs.data is not None and obs.data["persistent_failure"] is True
    assert obs.data["retries_exhausted"] is True


@pytest.mark.asyncio
async def test_transient_503_uses_full_retry_budget() -> None:
    tool = _Always503()
    registry = ToolRegistry()
    registry.register(tool)
    obs = await execute_with_retry(registry, ToolCall(tool="api", args={"x": 1}), retries=3)
    assert tool.calls == 4
    assert obs.data is not None and "persistent_failure" not in obs.data
