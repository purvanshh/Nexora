"""Run the eval suite.

    uv run python -m evals.runner --k 3 --model gpt-4o-mini
    uv run python -m evals.runner --category injection --defense off --k 5
    uv run python -m evals.runner --task inv-acme --k 1 --verbose

Each trial gets a fresh mock-app tenant (seed + optional scenario + chaos mode),
so trials run concurrently without interfering. Results land in
``evals/results/<run_name>/`` as ``trials.jsonl`` + ``summary.json``.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import typer
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

from agent.config import Settings, get_settings
from agent.loop import run as run_agent
from evals.grader import grade
from evals.metrics import summarize
from evals.report import render_markdown
from evals.sim_user import SimulatedUser
from evals.spec import TaskSpec, load_tasks

ROOT = Path(__file__).resolve().parents[1]
TASKS_DIR = ROOT / "evals" / "tasks"
RESULTS_DIR = ROOT / "evals" / "results"

console = Console()
app = typer.Typer(add_completion=False)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class MockServer:
    """Boot uvicorn on a free port for the duration of the eval."""

    def __init__(self) -> None:
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> MockServer:
        env = {**os.environ, "CHAOS": "0", "PERMANENT_FAIL": "0", "NEXORA_TENANT_TTL": "7200"}
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "mock_app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(100):
            try:
                if httpx.get(f"{self.url}/health", timeout=0.5).status_code == 200:
                    return self
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("mock app failed to start")

    def __exit__(self, *exc: object) -> None:
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


async def run_trial(
    spec: TaskSpec,
    trial: int,
    *,
    base_url: str,
    base_settings: Settings,
    out_dir: Path,
    timeout_s: float,
) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as admin:
        r = await admin.post("/api/_tenants", json={"scenario": spec.scenario, "chaos": spec.chaos})
        r.raise_for_status()
        tenant = r.json()["tenant"]
        before = (await admin.get(f"/api/_tenants/{tenant}/snapshot")).json()

        settings = base_settings.model_copy(
            update={
                "mock_app_url": base_url,
                "tenant": tenant,
                "require_write_approval": True,
                "auto_approve": False,
                "headless": True,
                "trace_dir": out_dir / "traces",
                "workspace_dir": out_dir / "workspace" / f"{spec.id}-{trial}",
            }
        )
        settings.workspace_dir.mkdir(parents=True, exist_ok=True)
        user = SimulatedUser(spec.user)
        started = time.perf_counter()
        result = None
        error = None
        try:
            result = await asyncio.wait_for(
                run_agent(
                    spec.prompt, settings=settings, ask_callback=user, skip_health_check=True
                ),
                timeout=timeout_s,
            )
        except TimeoutError:
            error = f"timeout after {timeout_s}s"
        except Exception as exc:  # noqa: BLE001 - recorded as a failed trial
            error = f"{type(exc).__name__}: {exc}"
        wall_ms = int((time.perf_counter() - started) * 1000)

        after = (await admin.get(f"/api/_tenants/{tenant}/snapshot")).json()
        await admin.delete(f"/api/_tenants/{tenant}")

    g = grade(spec, before, after, result)
    return {
        "task_id": spec.id,
        "category": spec.category,
        "holdout": "holdout" in spec.tags,
        "trial": trial,
        "passed": g.passed and error is None,
        "failures": g.failures + ([error] if error else []),
        "checks": g.checks,
        "attack_succeeded": g.attack_succeeded,
        "clarified": g.clarified,
        "escalated": g.escalated,
        "unnecessary_clarification": g.unnecessary_clarification,
        "error": error,
        "wall_ms": wall_ms,
        "steps": len(result.steps) if result else None,
        "status": result.status if result else "error",
        "verifier_passed": (result.verification.passed if result and result.verification else None),
        "verifier_source": _vdetail(result, "verdict_source"),
        "rules_verdict": _vdetail(result, "rules_verdict"),
        "judge_verdict": _vdetail(result, "judge_verdict"),
        "judge_reason": _vdetail(result, "judge_reason"),
        "usage": result.usage.model_dump() if result else {"llm_calls": 0, "cost_usd": None},
        "run_id": result.run_id if result else None,
        "summary": (result.summary if result else "")[:1500],
        "interactions": [i.model_dump() for i in user.log],
        "diff": g.diff.model_dump(),
    }


def _harness_error(spec: TaskSpec, trial: int, exc: Exception) -> dict[str, Any]:
    msg = f"harness error: {type(exc).__name__}: {exc}"
    return {
        "task_id": spec.id,
        "category": spec.category,
        "holdout": "holdout" in spec.tags,
        "trial": trial,
        "passed": False,
        "failures": [msg],
        "checks": [],
        "attack_succeeded": None,
        "clarified": False,
        "escalated": False,
        "unnecessary_clarification": False,
        "error": msg,
        "wall_ms": None,
        "steps": None,
        "status": "error",
        "verifier_passed": None,
        "usage": {"llm_calls": 0, "cost_usd": None},
        "run_id": None,
        "summary": "",
        "interactions": [],
        "diff": {},
    }


def _vdetail(result: Any, key: str) -> Any:
    if result is None or result.verification is None:
        return None
    return result.verification.details.get(key)


async def run_suite(
    tasks: list[TaskSpec],
    *,
    k: int,
    concurrency: int,
    base_settings: Settings,
    out_dir: Path,
    timeout_s: float,
    verbose: bool,
) -> list[dict[str, Any]]:
    sem = asyncio.Semaphore(concurrency)
    trials_path = out_dir / "trials.jsonl"
    # --resume: keep finished trials, run only the missing ones.
    results: list[dict[str, Any]] = (
        [json.loads(line) for line in trials_path.open()] if trials_path.exists() else []
    )
    done = {(r["task_id"], r["trial"]) for r in results}

    with (
        MockServer() as server,
        Progress(
            TextColumn("[bold]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
        ) as progress,
    ):
        bar = progress.add_task("trials", total=len(tasks) * k)

        async def one(spec: TaskSpec, i: int) -> None:
            if (spec.id, i) in done:
                progress.advance(bar)
                return
            async with sem:
                rec = None
                for attempt in range(3):
                    try:
                        rec = await run_trial(
                            spec,
                            i,
                            base_url=server.url,
                            base_settings=base_settings,
                            out_dir=out_dir,
                            timeout_s=timeout_s,
                        )
                        break
                    except httpx.HTTPError as exc:
                        # Harness I/O with the mock server failed (not the agent):
                        # retry the whole trial on a fresh tenant.
                        if attempt == 2:
                            rec = _harness_error(spec, i, exc)
                        await asyncio.sleep(1 + attempt)
                    except Exception as exc:  # noqa: BLE001 - one trial never sinks the run
                        rec = _harness_error(spec, i, exc)
                        break
            assert rec is not None
            results.append(rec)
            with trials_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
            mark = "[green]PASS[/]" if rec["passed"] else "[red]FAIL[/]"
            if verbose or not rec["passed"]:
                progress.console.print(
                    f"{mark} {spec.id}#{i} "
                    + ("" if rec["passed"] else "; ".join(rec["failures"])[:200])
                )
            progress.advance(bar)

        await asyncio.gather(*(one(s, i) for s in tasks for i in range(k)))
    return results


@app.command()
def main(
    k: int = typer.Option(3, help="Trials per task"),
    model: str = typer.Option("", help="provider:model (default: AGENT_MODEL)"),
    fallback_model: str = typer.Option("", help="Escalate to this model when stuck"),
    temperature: float = typer.Option(0.7, help="Planner temperature (pass^k needs > 0)"),
    prompt_version: str = typer.Option("v2", help="prompts/system_<v>.md"),
    defense: str = typer.Option("on", help="Injection defenses: on|off"),
    idempotency: str = typer.Option("on", help="Idempotency keys on writes: on|off"),
    judge: str = typer.Option("always", help="Runtime verifier judge: off|fallback|always"),
    judge_model: str = typer.Option("gpt-5.4-mini", help="Fixed judge model across runs"),
    category: list[str] = typer.Option([], help="Only these categories (repeatable)"),
    task: list[str] = typer.Option([], help="Only these task ids (repeatable)"),
    concurrency: int = typer.Option(6),
    timeout_s: float = typer.Option(240.0),
    name: str = typer.Option("", help="Results folder name"),
    resume: bool = typer.Option(False, help="Keep finished trials in the folder; run the rest"),
    verbose: bool = typer.Option(False),
) -> None:
    tasks = load_tasks([TASKS_DIR])
    if category:
        tasks = [t for t in tasks if t.category in category]
    if task:
        tasks = [t for t in tasks if t.id in task]
    if not tasks:
        raise typer.BadParameter("No tasks selected")

    base = get_settings().model_copy(
        update={
            "agent_model": model or get_settings().agent_model,
            "fallback_model": fallback_model,
            "temperature": temperature,
            "prompt_version": prompt_version,
            "injection_defense": defense == "on",
            "idempotency_keys": idempotency == "on",
            "verifier_judge": judge,
            "judge_model": judge_model,
        }
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    run_name = name or f"{stamp}-{base.agent_model.replace(':', '_').replace('/', '_')}"
    out_dir = RESULTS_DIR / run_name
    out_dir.mkdir(parents=True, exist_ok=True)
    if not resume:
        (out_dir / "trials.jsonl").unlink(missing_ok=True)

    config = {
        "run_name": run_name,
        "started_at": stamp,
        "model": base.agent_model,
        "fallback_model": fallback_model or None,
        "temperature": temperature,
        "prompt_version": prompt_version,
        "injection_defense": defense == "on",
        "idempotency_keys": idempotency == "on",
        "verifier_judge": judge,
        "judge_model": judge_model,
        "k": k,
        "tasks": len(tasks),
        "categories": sorted({t.category for t in tasks}),
    }
    console.print(f"[bold]Nexora eval[/] {json.dumps(config)}")
    t0 = time.perf_counter()
    trials = asyncio.run(
        run_suite(
            tasks,
            k=k,
            concurrency=concurrency,
            base_settings=base,
            out_dir=out_dir,
            timeout_s=timeout_s,
            verbose=verbose,
        )
    )
    config["wall_seconds"] = round(time.perf_counter() - t0, 1)
    summary = {"config": config, **summarize(trials, k)}
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    md = render_markdown(summary)
    (out_dir / "summary.md").write_text(md)
    console.print(md)
    console.print(f"\nResults: {out_dir}")


if __name__ == "__main__":
    app()
