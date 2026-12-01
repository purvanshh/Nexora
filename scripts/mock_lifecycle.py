"""Boot and gracefully stop the mock app as a subprocess.

Usage (imported by cli.py):
    async with managed_mock_app(settings) as url:
        ...  # mock app is healthy
"""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from agent.config import Settings

_REPO_ROOT = Path(__file__).resolve().parent.parent
_POLL_INTERVAL = 0.3
_POLL_ATTEMPTS = 60  # 18 seconds total — generous for cold-start

# Prefer the venv Python so uvicorn + mock_app deps are always available,
# regardless of which `python` / `python3` the user launched the CLI with.
_VENV_PYTHON = _REPO_ROOT / ".venv" / "bin" / "python"
_PYTHON = str(_VENV_PYTHON) if _VENV_PYTHON.exists() else sys.executable


async def _wait_for_health(url: str) -> bool:
    """Poll /health until 200 or timeout. Returns True on success."""
    async with httpx.AsyncClient(timeout=1.0) as client:
        for _ in range(_POLL_ATTEMPTS):
            try:
                resp = await client.get(f"{url}/health")
                if resp.status_code == 200:
                    return True
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(_POLL_INTERVAL)
    return False


def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    """Send SIGTERM; escalate to SIGKILL after 5 s."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


@asynccontextmanager
async def managed_mock_app(settings: Settings) -> AsyncIterator[str]:
    """Start uvicorn, wait for health, yield base URL, stop on exit.

    SIGINT / SIGTERM propagate naturally because proc.terminate() is called
    in the finally block regardless of how the context exits.
    """
    host = "127.0.0.1"
    # Parse port from mock_app_url (default 8000)
    try:
        port = int(settings.mock_app_url.rstrip("/").rsplit(":", 1)[-1])
    except (ValueError, IndexError):
        port = 8000

    proc = subprocess.Popen(
        [
            _PYTHON,
            "-m",
            "uvicorn",
            "mock_app.main:app",
            "--host",
            host,
            "--port",
            str(port),
        ],
        cwd=str(_REPO_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # Register cleanup for OS-level signals so orphaned processes don't linger.

    def _signal_handler(sig: int, frame: object) -> None:  # noqa: ARG001
        _stop_process(proc)
        sys.exit(128 + sig)

    old_sigint = signal.signal(signal.SIGINT, _signal_handler)
    old_sigterm = signal.signal(signal.SIGTERM, _signal_handler)

    try:
        url = settings.mock_app_url.rstrip("/")
        healthy = await _wait_for_health(url)
        if not healthy:
            _stop_process(proc)
            raise RuntimeError(
                f"Mock app failed to become healthy at {url}/health after "
                f"{_POLL_ATTEMPTS * _POLL_INTERVAL:.0f}s. "
                "Try running `make mock` in a separate terminal first."
            )
        yield url
    finally:
        _stop_process(proc)
        # Restore original signal handlers so caller process behaves normally.
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
