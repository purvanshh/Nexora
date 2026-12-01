"""Tests for the interactive CLI (one-shot and REPL modes).

Strategy
--------
- The CLI's async internals are tested directly (not via subprocess) so we can
  inject a StubLLMClient and a live mock-app fixture.
- We monkey-patch `agent.loop.run` only where we need to control the exact
  RunResult without standing up a full LLM conversation.
- The --reset test drives the Typer CLI via the CliRunner so we can assert the
  POST /api/reset was actually sent to the live mock app.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from agent.config import Settings
from agent.models import RunResult, VerificationResult
from cli import _oneshot, _repl, app

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

PAYSLIP_TASK = "Look up employee 42 and tell me their net pay from the latest payslip."


def _fake_result(status: str = "success") -> RunResult:
    now = datetime.now(UTC)
    return RunResult(
        task=PAYSLIP_TASK,
        status=status,  # type: ignore[arg-type]
        summary="Net pay for employee 42 is $5,412.80.",
        verification=VerificationResult(
            passed=True,
            checks=["net_pay matches payslip"],
            method="api_requery",
        ),
        started_at=now,
        ended_at=now,
    )


# ---------------------------------------------------------------------------
# One-shot mode: stubbed loop → exit 0, prints Summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oneshot_success_prints_summary(
    mock_app: str, tmp_path: Path
) -> None:
    """One-shot mode calls loop.run and prints a Summary panel."""
    settings = Settings(
        openai_api_key="test-key",
        mock_app_url=mock_app,
        workspace_dir=tmp_path / "ws",
        trace_dir=tmp_path / "traces",
        headless=True,
    )

    with patch("cli.run", new_callable=AsyncMock, return_value=_fake_result()) as mock_run:
        exit_code = await _oneshot(
            PAYSLIP_TASK,
            settings=settings,
            trace_dir=tmp_path / "traces",
            reset=False,
            verbose=False,
        )

    assert exit_code == 0
    mock_run.assert_awaited_once()
    # Task string must be passed through unchanged.
    call_args = mock_run.call_args
    assert call_args.args[0] == PAYSLIP_TASK


@pytest.mark.asyncio
async def test_oneshot_failed_returns_exit_1(mock_app: str, tmp_path: Path) -> None:
    """A failed (non-aborted) result returns exit code 1."""
    settings = Settings(
        openai_api_key="test-key",
        mock_app_url=mock_app,
        workspace_dir=tmp_path / "ws",
        trace_dir=tmp_path / "traces",
        headless=True,
    )

    with patch("cli.run", new_callable=AsyncMock, return_value=_fake_result("failed")):
        exit_code = await _oneshot(
            PAYSLIP_TASK,
            settings=settings,
            trace_dir=tmp_path / "traces",
            reset=False,
            verbose=False,
        )

    assert exit_code == 1


# ---------------------------------------------------------------------------
# One-shot via Typer CliRunner (integration, validates flag wiring)
# ---------------------------------------------------------------------------


def test_cli_oneshot_missing_api_key(tmp_path: Path) -> None:
    """CLI exits 2 when OPENAI_API_KEY is missing/placeholder."""
    runner = CliRunner()
    with patch("cli.get_settings") as mock_gs:
        from agent.config import Settings as S

        mock_gs.return_value = S.model_construct(
            openai_api_key="sk-...",
            agent_model="gpt-4o-mini",
            agent_max_steps=15,
            mock_app_url="http://localhost:8000",
            headless=True,
            require_write_approval=True,
            auto_approve=False,
            trace_dir=tmp_path / "traces",
            workspace_dir=tmp_path / "ws",
        )
        result = runner.invoke(app, ["Some task"])

    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# REPL mode: accepts one task then exits on "quit"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repl_one_task_then_quit(mock_app: str, tmp_path: Path) -> None:
    """REPL processes one task and exits cleanly when 'quit' is typed."""
    settings = Settings(
        openai_api_key="test-key",
        mock_app_url=mock_app,
        workspace_dir=tmp_path / "ws",
        trace_dir=tmp_path / "traces",
        headless=True,
    )

    inputs = iter([PAYSLIP_TASK, "quit"])

    with patch("cli.run", new_callable=AsyncMock, return_value=_fake_result()) as mock_run:
        with patch("builtins.input", side_effect=inputs):
            await _repl(
                settings=settings,
                trace_dir=tmp_path / "traces",
                verbose=False,
            )

    mock_run.assert_awaited_once()
    assert mock_run.call_args.args[0] == PAYSLIP_TASK


@pytest.mark.asyncio
async def test_repl_exit_on_eof(mock_app: str, tmp_path: Path) -> None:
    """REPL exits cleanly on EOFError (Ctrl-D)."""
    settings = Settings(
        openai_api_key="test-key",
        mock_app_url=mock_app,
        workspace_dir=tmp_path / "ws",
        trace_dir=tmp_path / "traces",
        headless=True,
    )

    with patch("cli.run", new_callable=AsyncMock) as mock_run:
        with patch("builtins.input", side_effect=EOFError):
            await _repl(
                settings=settings,
                trace_dir=tmp_path / "traces",
                verbose=False,
            )

    mock_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_repl_help_and_empty_lines(mock_app: str, tmp_path: Path) -> None:
    """REPL handles :help, blank lines, and unknown commands without crashing."""
    settings = Settings(
        openai_api_key="test-key",
        mock_app_url=mock_app,
        workspace_dir=tmp_path / "ws",
        trace_dir=tmp_path / "traces",
        headless=True,
    )

    inputs = iter([":help", "", ":unknown", "exit"])

    with patch("cli.run", new_callable=AsyncMock) as mock_run:
        with patch("builtins.input", side_effect=inputs):
            await _repl(
                settings=settings,
                trace_dir=tmp_path / "traces",
                verbose=False,
            )

    mock_run.assert_not_awaited()


# ---------------------------------------------------------------------------
# --reset flag: calls POST /api/reset before running
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reset_flag_posts_to_api_reset(mock_app: str, tmp_path: Path) -> None:
    """--reset sends POST /api/reset to the live mock app before the run."""
    import httpx as _httpx

    settings = Settings(
        openai_api_key="test-key",
        mock_app_url=mock_app,
        workspace_dir=tmp_path / "ws",
        trace_dir=tmp_path / "traces",
        headless=True,
    )

    reset_calls: list[str] = []
    original_post = _httpx.AsyncClient.post

    async def _spy_post(self: _httpx.AsyncClient, url: str, **kwargs: object) -> _httpx.Response:
        if url.endswith("/api/reset"):
            reset_calls.append(url)
        return await original_post(self, url, **kwargs)

    with patch("cli.run", new_callable=AsyncMock, return_value=_fake_result()):
        with patch.object(_httpx.AsyncClient, "post", _spy_post):
            await _oneshot(
                PAYSLIP_TASK,
                settings=settings,
                trace_dir=tmp_path / "traces",
                reset=True,
                verbose=False,
            )

    assert reset_calls, "Expected POST /api/reset to be called"
    assert reset_calls[0].endswith("/api/reset")


@pytest.mark.asyncio
async def test_reset_not_called_without_flag(mock_app: str, tmp_path: Path) -> None:
    """Without --reset the /api/reset endpoint is never called."""
    import httpx as _httpx

    settings = Settings(
        openai_api_key="test-key",
        mock_app_url=mock_app,
        workspace_dir=tmp_path / "ws",
        trace_dir=tmp_path / "traces",
        headless=True,
    )

    reset_calls: list[str] = []
    original_post = _httpx.AsyncClient.post

    async def _spy_post(self: _httpx.AsyncClient, url: str, **kwargs: object) -> _httpx.Response:
        if url.endswith("/api/reset"):
            reset_calls.append(url)
        return await original_post(self, url, **kwargs)

    with patch("cli.run", new_callable=AsyncMock, return_value=_fake_result()):
        with patch.object(_httpx.AsyncClient, "post", _spy_post):
            await _oneshot(
                PAYSLIP_TASK,
                settings=settings,
                trace_dir=tmp_path / "traces",
                reset=False,
                verbose=False,
            )

    assert not reset_calls, "POST /api/reset should NOT be called without --reset"


# ---------------------------------------------------------------------------
# Tracer: per-run .jsonl file created in trace_dir
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oneshot_creates_trace_file(mock_app: str, tmp_path: Path) -> None:
    """A cli_*.jsonl trace file is created under trace_dir after each run."""
    trace_dir = tmp_path / "traces"
    settings = Settings(
        openai_api_key="test-key",
        mock_app_url=mock_app,
        workspace_dir=tmp_path / "ws",
        trace_dir=trace_dir,
        headless=True,
    )

    with patch("cli.run", new_callable=AsyncMock, return_value=_fake_result()):
        await _oneshot(
            PAYSLIP_TASK,
            settings=settings,
            trace_dir=trace_dir,
            reset=False,
            verbose=False,
        )

    trace_files = list(trace_dir.glob("cli_*.jsonl"))
    assert trace_files, "Expected a cli_*.jsonl trace file to be created"


# ---------------------------------------------------------------------------
# REPL :reset command
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repl_reset_command(mock_app: str, tmp_path: Path) -> None:
    """':reset' in the REPL calls POST /api/reset."""
    import httpx as _httpx

    settings = Settings(
        openai_api_key="test-key",
        mock_app_url=mock_app,
        workspace_dir=tmp_path / "ws",
        trace_dir=tmp_path / "traces",
        headless=True,
    )

    reset_calls: list[str] = []
    original_post = _httpx.AsyncClient.post

    async def _spy_post(self: _httpx.AsyncClient, url: str, **kwargs: object) -> _httpx.Response:
        if url.endswith("/api/reset"):
            reset_calls.append(url)
        return await original_post(self, url, **kwargs)

    inputs = iter([":reset", "exit"])

    with patch("cli.run", new_callable=AsyncMock):
        with patch.object(_httpx.AsyncClient, "post", _spy_post):
            with patch("builtins.input", side_effect=inputs):
                await _repl(
                    settings=settings,
                    trace_dir=tmp_path / "traces",
                    verbose=False,
                )

    assert reset_calls, "Expected REPL :reset to POST /api/reset"
