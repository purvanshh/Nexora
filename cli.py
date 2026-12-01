"""CLI entrypoint for the autonomous AI task worker.

Two modes
---------
One-shot:    python cli.py "Look up employee 42 and tell me their net pay"
Interactive: python cli.py          # drops into `Nexora > ` REPL
"""

from __future__ import annotations

import asyncio
import signal
import sys
from datetime import datetime
from pathlib import Path

import httpx
import typer
from rich.console import Console
from rich.panel import Panel

from agent.config import Settings, get_settings, reset_settings
from agent.loop import run
from agent.models import RunResult
from agent.tracer import Tracer

app = typer.Typer(add_completion=False, help="Nexora autonomous AI task worker")
console = Console()
err_console = Console(stderr=True)

HELP_TEXT = """\
[bold]Nexora – example tasks[/bold]

  Find the latest invoice from Acme Corp in the mail app, extract the amount
  and due date, and enter it into the finance system.

  Look up employee 42 and tell me their net pay from the latest payslip.

  List all invoices currently in the finance system.

  Find the invoice from Globex in the mail app and confirm whether it is
  already in the finance system.

[dim]REPL commands:[/dim]
  :help   show this message
  :reset  restore mock-app seed data
  exit / quit / Ctrl-D   leave
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_tracer(trace_dir: Path) -> tuple[Tracer, Path]:
    run_id = f"cli_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    trace_dir.mkdir(parents=True, exist_ok=True)
    tracer = Tracer(run_id=run_id, trace_dir=trace_dir)
    return tracer, tracer.path


def _print_result(result: RunResult, *, tracer_path: Path | None = None) -> None:
    """Render a RunResult with Rich panels — same layout as the original cli.py."""
    elapsed = (result.ended_at - result.started_at).total_seconds()
    icons = {"success": "✓", "partial": "⚠", "failed": "✗"}
    icon = icons.get(result.status, "?")
    console.print(
        f"\n[bold]{icon} Task {result.status}[/bold] "
        f"({len(result.steps)} steps, {elapsed:.1f}s)\n"
    )
    console.print(Panel(result.summary or "(no summary)", title="Summary"))

    if result.verification:
        v = result.verification
        if v.method == "skipped_abort":
            console.print("\nVerification: skipped (user aborted after escalation)")
        else:
            state = "passed" if v.passed else "failed"
            console.print(f"\nVerification: {state} via {v.method}")
        for check in v.checks:
            console.print(f"  • {check}")

    if result.evidence_paths:
        console.print("\nEvidence:")
        for path in result.evidence_paths:
            console.print(f"  - {path}")

    if tracer_path:
        console.print(f"\nTrace: {tracer_path}")

    if result.user_aborted:
        console.print(
            "\n[dim]Escalation path completed as expected "
            "(retries exhausted → user abort).[/dim]"
        )


async def _do_reset(settings: Settings) -> None:
    """POST /api/reset to restore seed data."""
    url = f"{settings.base_url}/api/reset"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(url)
        if resp.status_code == 200:
            console.print("[green]✓ Seed data restored.[/green]")
        else:
            err_console.print(f"[red]Reset returned HTTP {resp.status_code}[/red]")
    except Exception as exc:  # noqa: BLE001
        err_console.print(f"[red]Reset failed: {exc}[/red]")


async def _ensure_mock_app(settings: Settings) -> bool:
    """Return True if mock app is reachable; False otherwise (no auto-start here)."""
    url = f"{settings.base_url}/health"
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(url)
        return resp.status_code == 200
    except Exception:  # noqa: BLE001
        return False


async def _run_task(
    task: str,
    *,
    settings: Settings,
    trace_dir: Path,
    verbose: bool,
) -> RunResult:
    """Create a per-run tracer, call agent.loop.run, return result."""
    tracer, tracer_path = _make_tracer(trace_dir)

    if verbose:
        console.rule(f"[dim]Running: {task[:80]}[/dim]")

    try:
        result = await run(
            task,
            max_steps=settings.agent_max_steps,
            settings=settings,
            tracer=tracer,
        )
    finally:
        tracer.close()

    _print_result(result, tracer_path=tracer_path)
    return result


# ---------------------------------------------------------------------------
# One-shot + REPL implementation
# ---------------------------------------------------------------------------


async def _oneshot(
    task: str,
    *,
    settings: Settings,
    trace_dir: Path,
    reset: bool,
    verbose: bool,
) -> int:
    """Run a single task and return an exit code."""
    reachable = await _ensure_mock_app(settings)
    if not reachable:
        # Try to auto-start uvicorn (option a from the spec).
        console.print(
            f"[yellow]Mock app not found at {settings.base_url}. "
            "Starting it automatically…[/yellow]"
        )
        from scripts.mock_lifecycle import managed_mock_app  # local import to keep CLI fast

        async with managed_mock_app(settings):
            if reset:
                await _do_reset(settings)
            result = await _run_task(task, settings=settings, trace_dir=trace_dir, verbose=verbose)
        return 0 if (result.status == "success" or result.user_aborted) else 1

    if reset:
        await _do_reset(settings)

    result = await _run_task(task, settings=settings, trace_dir=trace_dir, verbose=verbose)
    return 0 if (result.status == "success" or result.user_aborted) else 1


async def _repl(
    *,
    settings: Settings,
    trace_dir: Path,
    verbose: bool,
) -> None:
    """Interactive REPL.  Ctrl-C cancels current run and returns to prompt.
    Second Ctrl-C (or Ctrl-D / exit / quit) exits cleanly."""
    console.print(
        "[bold green]Nexora[/bold green] interactive mode  "
        "[dim](:help for examples, exit to quit)[/dim]"
    )

    # Detect whether mock app is running; auto-start if not.
    reachable = await _ensure_mock_app(settings)
    _managed_ctx = None
    if not reachable:
        console.print(
            f"[yellow]Mock app not found at {settings.base_url}. "
            "Starting it automatically…[/yellow]"
        )
        from scripts.mock_lifecycle import managed_mock_app  # local import

        _managed_ctx = managed_mock_app(settings)
        await _managed_ctx.__aenter__()

    try:
        while True:
            try:
                raw = input("\nNexora > ")
            except EOFError:
                console.print("\n[dim]Goodbye.[/dim]")
                break
            except KeyboardInterrupt:
                # Ctrl-C at the prompt (not during a run) — exit.
                console.print("\n[dim]Goodbye.[/dim]")
                break

            line = raw.strip()
            if not line:
                continue

            if line.lower() in {"exit", "quit"}:
                console.print("[dim]Goodbye.[/dim]")
                break

            if line == ":help":
                console.print(HELP_TEXT)
                continue

            if line == ":reset":
                await _do_reset(settings)
                continue

            if line.startswith(":"):
                console.print(
                    f"[yellow]Unknown command '{line}'. Type :help for options.[/yellow]"
                )
                continue

            # Run the task; allow Ctrl-C to cancel just this run.
            task_cancelled = False
            current_task: asyncio.Task[RunResult] | None = None

            def _cancel_run(signum: int, frame: object) -> None:  # noqa: ARG001
                nonlocal task_cancelled
                task_cancelled = True
                if current_task and not current_task.done():
                    current_task.cancel()

            old_handler = signal.signal(signal.SIGINT, _cancel_run)
            try:
                tracer, tracer_path = _make_tracer(trace_dir)
                try:
                    coro = run(
                        line,
                        max_steps=settings.agent_max_steps,
                        settings=settings,
                        tracer=tracer,
                    )
                    current_task = asyncio.ensure_future(coro)
                    result = await current_task
                    _print_result(result, tracer_path=tracer_path)
                except asyncio.CancelledError:
                    console.print("\n[yellow]Run cancelled. Returning to prompt.[/yellow]")
                finally:
                    tracer.close()
            finally:
                signal.signal(signal.SIGINT, old_handler)

    finally:
        if _managed_ctx is not None:
            try:
                await _managed_ctx.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Typer command
# ---------------------------------------------------------------------------


@app.command()
def main(
    task: str | None = typer.Argument(None, help="Natural-language task (one-shot mode)"),
    max_steps: int | None = typer.Option(None, "--max-steps", help="Hard cap on ReAct steps"),
    headless: bool | None = typer.Option(
        None, "--headless/--no-headless", help="Browser headless mode"
    ),
    reset: bool = typer.Option(False, "--reset", help="POST /api/reset before running"),
    trace_dir: Path | None = typer.Option(None, "--trace-dir", help="Directory for trace files"),
    model: str | None = typer.Option(None, "--model", help="Override AGENT_MODEL"),
    verbose: bool = typer.Option(False, "--verbose", help="Print each thought + tool call live"),
) -> None:
    """Run one task (one-shot) or drop into an interactive REPL."""
    reset_settings()
    settings = get_settings()

    if not settings.openai_api_key or settings.openai_api_key.startswith("sk-..."):
        err_console.print(
            "[red]OPENAI_API_KEY missing.[/red] "
            "Copy `.env.example` → `.env` and set it before running."
        )
        raise typer.Exit(code=2)

    # Apply flag overrides onto the settings object.
    if max_steps is not None:
        settings.agent_max_steps = max_steps
    if headless is not None:
        settings.headless = headless
    if model:
        settings.agent_model = model

    effective_trace_dir = trace_dir or settings.trace_dir

    if task:
        # ── One-shot mode ──────────────────────────────────────────────────
        def _sigint_oneshot(signum: int, frame: object) -> None:  # noqa: ARG001
            console.print("\n[dim]Interrupted.[/dim]")
            sys.exit(130)

        signal.signal(signal.SIGINT, _sigint_oneshot)

        exit_code = asyncio.run(
            _oneshot(
                task,
                settings=settings,
                trace_dir=effective_trace_dir,
                reset=reset,
                verbose=verbose,
            )
        )
        raise typer.Exit(code=exit_code)
    else:
        # ── REPL mode ──────────────────────────────────────────────────────
        asyncio.run(
            _repl(
                settings=settings,
                trace_dir=effective_trace_dir,
                verbose=verbose,
            )
        )


if __name__ == "__main__":
    app()
