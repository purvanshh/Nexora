"""How much should we trust the agent's own verifier? Compare its verdicts with
the eval grader (ground truth) across every trial of a run.

    uv run python -m evals.agreement evals/results/<run>

Reports a confusion matrix for (a) the combined runtime verdict, (b) rules only
(where a rule template applied), and (c) the LLM judge. The number that matters
most for an autonomous agent is the false-pass rate: the share of truly failed
runs the verifier would have reported as successful.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def confusion(pairs: list[tuple[bool, bool]]) -> dict[str, Any]:
    tp = sum(1 for v, g in pairs if v and g)
    tn = sum(1 for v, g in pairs if not v and not g)
    fp = sum(1 for v, g in pairs if v and not g)
    fn = sum(1 for v, g in pairs if not v and g)
    n = len(pairs)
    return {
        "n": n,
        "agreement": (tp + tn) / n if n else None,
        "false_pass_rate": fp / (fp + tn) if (fp + tn) else None,
        "false_fail_rate": fn / (fn + tp) if (fn + tp) else None,
        "tp": tp,
        "tn": tn,
        "fp": fp,
        "fn": fn,
    }


def analyze(trials: list[dict[str, Any]]) -> dict[str, Any]:
    usable = [t for t in trials if not t.get("error")]
    out = {
        "combined": confusion(
            [
                (bool(t["verifier_passed"]), t["passed"])
                for t in usable
                if t.get("verifier_passed") is not None
            ]
        ),
        "rules": confusion(
            [
                (bool(t["rules_verdict"]), t["passed"])
                for t in usable
                if t.get("rules_verdict") is not None
            ]
        ),
        "judge": confusion(
            [
                (bool(t["judge_verdict"]), t["passed"])
                for t in usable
                if t.get("judge_verdict") is not None
            ]
        ),
    }
    fps = [t for t in usable if t.get("judge_verdict") is True and not t["passed"]]
    out["judge_false_pass_examples"] = [
        {"task": t["task_id"], "grader": t["failures"][:2], "judge": t.get("judge_reason")}
        for t in fps[:8]
    ]
    return out


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def render(a: dict[str, Any]) -> str:
    lines = [
        "| Verifier | n | Agreement | False-pass rate | False-fail rate |",
        "|---|---:|---:|---:|---:|",
    ]
    for key, label in (
        ("combined", "Runtime (rules, judge fallback)"),
        ("rules", "Rules only"),
        ("judge", "LLM judge only"),
    ):
        c = a[key]
        lines.append(
            f"| {label} | {c['n']} | {_pct(c['agreement'])} | "
            f"{_pct(c['false_pass_rate'])} | {_pct(c['false_fail_rate'])} |"
        )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    run = Path(sys.argv[1])
    trials = [json.loads(line) for line in (run / "trials.jsonl").open()]
    result = analyze(trials)
    (run / "agreement.json").write_text(json.dumps(result, indent=2))
    print(render(result))
    for ex in result["judge_false_pass_examples"]:
        print(f"- judge false pass on {ex['task']}: grader={ex['grader']} judge={ex['judge']}")
