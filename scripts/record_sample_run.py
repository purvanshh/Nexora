"""Record one real run from a running server for the website's offline replay.

    PORT=8090 uv run uvicorn server.app:app --port 8090 &
    uv run python scripts/record_sample_run.py http://127.0.0.1:8090

Approves the write automatically, saves the event stream to web/data/sample-run.json
and copies screenshots to web/data/shots/.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "web" / "data"
TASK = (
    "Find the latest invoice from Acme Corp in the mail app and enter it into the finance system."
)


def main(base: str) -> None:
    client = httpx.Client(base_url=base, timeout=60)
    sid = client.post("/api/sessions", json={"scenario": "default"}).json()["session_id"]
    rid = client.post(f"/api/sessions/{sid}/runs", json={"task": TASK}).json()["run_id"]
    events: list[dict] = []

    def answer_later(question: str) -> None:
        client.post(
            f"/api/runs/{rid}/answer",
            json={"answer": "approve"},
            headers={"x-nexora-session": sid},
        )

    with httpx.stream(
        "GET", f"{base}/api/runs/{rid}/events", params={"session": sid}, timeout=300
    ) as resp:
        for line in resp.iter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            events.append(event)
            if event["type"] == "ask":
                threading.Timer(0.5, answer_later, args=(event["question"],)).start()
            if event["type"] == "done":
                break

    shots = OUT / "shots"
    shots.mkdir(parents=True, exist_ok=True)
    for e in events:
        new = []
        for url in e.get("screenshots") or []:
            name = url.rsplit("/", 1)[-1]
            data = client.get(url).content
            (shots / name).write_bytes(data)
            new.append(f"data/shots/{name}")
        if "screenshots" in e:
            e["screenshots"] = new
    keep = [e for e in events if e["type"] not in {"thought", "run_end", "started"}]
    (OUT / "sample-run.json").write_text(json.dumps(keep, indent=1, default=str))
    done = events[-1]
    print(
        f"recorded {len(keep)} events, status={done.get('status')}: {done.get('summary', '')[:120]}"
    )


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8090")
