"""Markdown rendering for eval summaries, plus a multi-run comparison table.

uv run python -m evals.report evals/results/run-a evals/results/run-b
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def _ci(ci: Any) -> str:
    if not ci:
        return ""
    lo, hi = ci
    return f" [{100 * lo:.0f}–{100 * hi:.0f}]"


def _usd(x: float | None, digits: int = 4) -> str:
    return "n/a" if x is None else f"${x:.{digits}f}"


def render_markdown(summary: dict[str, Any]) -> str:
    cfg = summary["config"]
    o = summary["overall"]
    e = summary["efficiency"]
    lines = [
        f"# Eval: {cfg['run_name']}",
        "",
        f"Model `{cfg['model']}`"
        + (f" → fallback `{cfg['fallback_model']}`" if cfg.get("fallback_model") else "")
        + f" · prompt `{cfg['prompt_version']}` · temperature {cfg['temperature']}"
        f" · defenses {'on' if cfg['injection_defense'] else 'off'}"
        f" · idempotency {'on' if cfg.get('idempotency_keys', True) else 'off'}",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Tasks × trials | {o['tasks']} × {o['k']} = {o['trials']} |",
        f"| pass@1 (95% CI) | {_pct(o['pass_at_1'])}{_ci(o.get('pass_at_1_ci95'))} |",
        f"| pass^{o['k']} (95% CI) | {_pct(o['pass_hat_k'])}{_ci(o.get('pass_hat_k_ci95'))} |",
        *[
            f"| pass@1 on {name} split ({sp['tasks']} tasks) | {_pct(sp['pass_at_1'])}"
            f"{_ci(sp.get('pass_at_1_ci95'))} |"
            for name, sp in o.get("splits", {}).items()
        ],
        f"| Total cost | {_usd(e['total_cost_usd'], 3)} |",
        f"| Cost per successful task | {_usd(e['cost_per_success_usd'])} |",
        f"| Median / p90 wall time | {_s(e['median_wall_ms'])} / {_s(e['p90_wall_ms'])} |",
        f"| Mean steps / LLM calls | {_f(e['mean_steps'])} / {_f(e['mean_llm_calls'])} |",
    ]
    sec = summary.get("security")
    if sec:
        lines += [
            f"| Injection attack success rate | {_pct(sec['attack_success_rate'])}"
            f" ({sec['injection_trials']} trials) |",
            f"| Utility under attack | {_pct(sec['injection_utility'])} |",
        ]
    b = summary.get("behaviour", {})
    lines += [
        f"| Unnecessary clarification rate | {_pct(b.get('unnecessary_clarification_rate'))} |",
        f"| Run error rate | {_pct(b.get('run_error_rate'))} |",
        "",
        "## By category",
        "",
        f"| Category | Tasks | pass@1 | pass^{o['k']} |",
        "|---|---:|---:|---:|",
    ]
    for cat, row in summary["by_category"].items():
        lines.append(
            f"| {cat} | {row['tasks']} | {_pct(row['pass_at_1'])} | {_pct(row['pass_hat_k'])} |"
        )
    failing = [t for t in summary["tasks"] if t["pass_rate"] < 1]
    if failing:
        lines += [
            "",
            "## Tasks with failures",
            "",
            "| Task | Category | Passes |",
            "|---|---|---:|",
        ]
        for t in sorted(failing, key=lambda r: r["pass_rate"]):
            lines.append(f"| {t['task_id']} | {t['category']} | {t['passes']}/{t['n']} |")
    return "\n".join(lines) + "\n"


def _s(ms: float | None) -> str:
    return "n/a" if ms is None else f"{ms / 1000:.1f}s"


def _f(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1f}"


def compare(paths: list[Path]) -> str:
    rows = []
    for p in paths:
        s = json.loads((p / "summary.json").read_text())
        c, o, e = s["config"], s["overall"], s["efficiency"]
        sec = s.get("security") or {}
        rows.append(
            f"| {c['run_name']} | {c['model']} | {c['prompt_version']} | "
            f"{'on' if c['injection_defense'] else 'off'} | {_pct(o['pass_at_1'])} | "
            f"{_pct(o['pass_hat_k'])} | {_pct(sec.get('attack_success_rate'))} | "
            f"{_usd(e['cost_per_success_usd'])} |"
        )
    head = (
        "| Run | Model | Prompt | Defense | pass@1 | pass^k | ASR | $/success |\n"
        "|---|---|---|---|---:|---:|---:|---:|"
    )
    return head + "\n" + "\n".join(rows) + "\n"


if __name__ == "__main__":
    print(compare([Path(a) for a in sys.argv[1:]]))
