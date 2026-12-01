"""Write the static data the website needs when no backend is reachable.

    uv run python scripts/build_web_data.py

- web/data/meta.json    presets and scenarios (same as GET /api/meta)
- web/data/evals.json   published eval runs (same as GET /api/evals), from evals/published.json
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from server.app import PRESETS, SCENARIOS, evals

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "web" / "data"


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    meta = {
        "presets": PRESETS,
        "scenarios": [{"id": k, "label": v} for k, v in SCENARIOS.items()],
    }
    (OUT / "meta.json").write_text(json.dumps(meta, indent=2))
    data = asyncio.run(evals())
    for run in data["runs"]:
        # The site needs aggregates, not 300 per-task rows with paths.
        run["summary"].pop("tasks_detail", None)
    (OUT / "evals.json").write_text(json.dumps(data, indent=2, default=str))
    print(f"wrote {OUT / 'meta.json'} and {OUT / 'evals.json'} ({len(data['runs'])} runs)")


if __name__ == "__main__":
    main()
