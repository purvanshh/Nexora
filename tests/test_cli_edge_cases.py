"""Edge-case tests for CLI / agent behaviour on missing resources.

These tests run the full agent loop (StubLLMClient) against a live mock app to
assert that the agent stops cleanly when a requested resource doesn't exist,
rather than pivoting to an unrelated task.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.config import Settings
from agent.loop import run
from agent.models import LLMResponse, ToolCall
from agent.planner import StubLLMClient
from agent.tools.registry import get_default_registry

MISSING_EMP_TASK = "Look up employee 45 and tell me their net pay from the latest payslip."


def _missing_employee_script() -> list[LLMResponse]:
    """Minimal script: fetch employee 45 (404), then finish — no pivot."""
    return [
        LLMResponse(
            thought="Look up employee 45",
            tool_call=ToolCall(
                tool="api",
                args={"method": "GET", "path": "/api/employees/45"},
            ),
        ),
        LLMResponse(
            thought="Employee 45 not found; finishing with not-found message.",
            is_finish=True,
            summary="Employee 45 was not found in the HR system.",
        ),
    ]


# ---------------------------------------------------------------------------
# Core assertion: missing resource → no POST anywhere in the run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_resource_does_not_pivot(
    mock_app: str, workspace: Path, tmp_path: Path
) -> None:
    """Agent must stop with partial/failed when resource is not found.

    No POST (or any mutating call) should appear in the trace.
    """
    settings = Settings(
        openai_api_key="unused",
        mock_app_url=mock_app,
        workspace_dir=workspace,
        trace_dir=tmp_path / "traces",
        headless=True,
        agent_retries=0,
        require_write_approval=True,
    )

    # Abort anything that somehow reaches ask_user, so the test never blocks.
    def ask_cb(question: str, options: list[str] | None) -> str:
        return "abort"

    registry = get_default_registry(settings, ask_callback=ask_cb)
    result = await run(
        MISSING_EMP_TASK,
        llm=StubLLMClient(_missing_employee_script()),
        registry=registry,
        settings=settings,
    )

    # Status must be partial or failed — never success on a not-found resource.
    assert result.status in ("partial", "failed"), (
        f"Expected partial/failed, got {result.status!r}. "
        f"Summary: {result.summary!r}"
    )

    # No mutating API call (POST/PUT/PATCH/DELETE) may appear in the steps.
    mutating_steps = [
        s
        for s in result.steps
        if s.tool_call
        and s.tool_call.tool == "api"
        and str(s.tool_call.args.get("method", "")).upper()
        in {"POST", "PUT", "PATCH", "DELETE"}
    ]
    assert not mutating_steps, (
        f"Agent made {len(mutating_steps)} unexpected write(s) after resource not found:\n"
        + "\n".join(
            f"  {s.tool_call.args.get('method')} {s.tool_call.args.get('path')}"
            for s in mutating_steps
            if s.tool_call
        )
    )


# ---------------------------------------------------------------------------
# Summary text: must mention not-found, must NOT mention an unrelated resource
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_resource_summary_is_not_found(
    mock_app: str, workspace: Path, tmp_path: Path
) -> None:
    """Summary must clearly say the resource was not found."""
    settings = Settings(
        openai_api_key="unused",
        mock_app_url=mock_app,
        workspace_dir=workspace,
        trace_dir=tmp_path / "traces",
        headless=True,
        agent_retries=0,
        require_write_approval=True,
    )

    def ask_cb(question: str, options: list[str] | None) -> str:
        return "abort"

    registry = get_default_registry(settings, ask_callback=ask_cb)
    result = await run(
        MISSING_EMP_TASK,
        llm=StubLLMClient(_missing_employee_script()),
        registry=registry,
        settings=settings,
    )

    summary_lower = result.summary.lower()
    # Must mention the missing resource.
    assert "not found" in summary_lower or "45" in summary_lower, (
        f"Summary should mention not-found or employee 45, got: {result.summary!r}"
    )
    # Must NOT mention Acme or invoices — those are unrelated to this task.
    assert "acme" not in summary_lower, (
        f"Summary mentions 'acme' — agent pivoted to an unrelated task: {result.summary!r}"
    )
    assert "invoice" not in summary_lower, (
        f"Summary mentions 'invoice' — agent pivoted to an unrelated task: {result.summary!r}"
    )


# ---------------------------------------------------------------------------
# Observation: the 404 must be present in the steps (agent saw the error)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_resource_404_observed(
    mock_app: str, workspace: Path, tmp_path: Path
) -> None:
    """The 404 response from /api/employees/45 must appear in the step log."""
    settings = Settings(
        openai_api_key="unused",
        mock_app_url=mock_app,
        workspace_dir=workspace,
        trace_dir=tmp_path / "traces",
        headless=True,
        agent_retries=0,
        require_write_approval=True,
    )

    def ask_cb(question: str, options: list[str] | None) -> str:
        return "abort"

    registry = get_default_registry(settings, ask_callback=ask_cb)
    result = await run(
        MISSING_EMP_TASK,
        llm=StubLLMClient(_missing_employee_script()),
        registry=registry,
        settings=settings,
    )

    emp_steps = [
        s
        for s in result.steps
        if s.tool_call
        and s.tool_call.tool == "api"
        and s.tool_call.args.get("path") == "/api/employees/45"
    ]
    assert emp_steps, "Expected a GET /api/employees/45 step"
    obs = emp_steps[0].observation
    assert obs is not None
    assert not obs.ok
    status = (obs.data or {}).get("status_code")
    assert status == 404, f"Expected 404, got {status}"
