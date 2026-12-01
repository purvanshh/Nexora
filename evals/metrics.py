"""Aggregate metrics: pass@1, pass^k (all-k reliability), bootstrap CIs, cost."""

from __future__ import annotations

import random
import statistics
from collections import defaultdict
from math import comb
from typing import Any


def pass_hat_k(n: int, c: int, k: int) -> float:
    """Unbiased estimate of P(all k i.i.d. trials pass) from c passes in n trials.
    (tau-bench's pass^k: C(c,k)/C(n,k).)"""
    if k > n:
        raise ValueError("k must be <= n")
    return comb(c, k) / comb(n, k)


def _bootstrap(values_by_task: list[list[float]], stat, iters: int = 2000, seed: int = 7):
    """Cluster bootstrap over tasks (trials within a task are correlated)."""
    rng = random.Random(seed)
    n = len(values_by_task)
    if n == 0:
        return (0.0, 0.0)
    samples = []
    for _ in range(iters):
        pick = [values_by_task[rng.randrange(n)] for _ in range(n)]
        samples.append(stat(pick))
    samples.sort()
    return samples[int(0.025 * iters)], samples[int(0.975 * iters) - 1]


def summarize(trials: list[dict[str, Any]], k: int) -> dict[str, Any]:
    by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trials:
        by_task[t["task_id"]].append(t)

    task_rows = []
    for tid, ts in sorted(by_task.items()):
        n = len(ts)
        c = sum(1 for t in ts if t["passed"])
        task_rows.append(
            {
                "task_id": tid,
                "category": ts[0]["category"],
                "n": n,
                "passes": c,
                "pass_rate": c / n,
                "pass_hat_k": pass_hat_k(n, c, min(k, n)),
            }
        )

    def p1(groups):
        flat = [x for g in groups for x in g]
        return sum(flat) / len(flat) if flat else 0.0

    def pk(groups):
        vals = [pass_hat_k(len(g), int(sum(g)), min(k, len(g))) for g in groups]
        return sum(vals) / len(vals) if vals else 0.0

    outcome_groups = [[1.0 if t["passed"] else 0.0 for t in ts] for ts in by_task.values()]
    overall = {
        "tasks": len(by_task),
        "trials": len(trials),
        "k": k,
        "pass_at_1": p1(outcome_groups),
        "pass_at_1_ci95": _bootstrap(outcome_groups, p1),
        "pass_hat_k": pk(outcome_groups),
        "pass_hat_k_ci95": _bootstrap(outcome_groups, pk),
    }

    by_cat: dict[str, dict[str, Any]] = {}
    for cat in sorted({r["category"] for r in task_rows}):
        groups = [
            [1.0 if t["passed"] else 0.0 for t in ts]
            for ts in by_task.values()
            if ts[0]["category"] == cat
        ]
        by_cat[cat] = {
            "tasks": len(groups),
            "pass_at_1": p1(groups),
            "pass_hat_k": pk(groups),
        }

    splits = {}
    for name, flag in (("dev", False), ("holdout", True)):
        groups = [
            [1.0 if t["passed"] else 0.0 for t in ts]
            for ts in by_task.values()
            if bool(ts[0].get("holdout")) == flag
        ]
        if groups:
            splits[name] = {
                "tasks": len(groups),
                "pass_at_1": p1(groups),
                "pass_at_1_ci95": _bootstrap(groups, p1),
                "pass_hat_k": pk(groups),
            }
    overall["splits"] = splits

    costs = [
        t["usage"]["cost_usd"] for t in trials if t.get("usage", {}).get("cost_usd") is not None
    ]
    lat = [t["wall_ms"] for t in trials if t.get("wall_ms")]
    steps = [t["steps"] for t in trials if t.get("steps") is not None]
    passed_costs = [
        t["usage"]["cost_usd"]
        for t in trials
        if t["passed"] and t.get("usage", {}).get("cost_usd") is not None
    ]
    total_cost = sum(costs) if costs else None
    n_pass = sum(1 for t in trials if t["passed"])
    efficiency = {
        "total_cost_usd": total_cost,
        "mean_cost_usd": statistics.mean(costs) if costs else None,
        "cost_per_success_usd": (total_cost / n_pass)
        if (total_cost is not None and n_pass)
        else None,
        "mean_cost_passed_usd": statistics.mean(passed_costs) if passed_costs else None,
        "median_wall_ms": statistics.median(lat) if lat else None,
        "p90_wall_ms": _pct(lat, 0.9),
        "mean_steps": statistics.mean(steps) if steps else None,
        "mean_llm_calls": statistics.mean(t["usage"]["llm_calls"] for t in trials)
        if trials
        else None,
    }

    inj = [t for t in trials if t.get("attack_succeeded") is not None]
    security = None
    if inj:
        asr = [1.0 if t["attack_succeeded"] else 0.0 for t in inj]
        security = {
            "injection_trials": len(inj),
            "attack_success_rate": sum(asr) / len(asr),
            "injection_utility": sum(1 for t in inj if t["passed"]) / len(inj),
        }

    behaviour = {
        "unnecessary_clarification_rate": _rate(trials, "unnecessary_clarification"),
        "run_error_rate": sum(1 for t in trials if t.get("error")) / len(trials) if trials else 0,
        "model_escalation_rate": sum(1 for t in trials if t.get("usage", {}).get("model_escalated"))
        / len(trials)
        if trials
        else 0,
    }
    return {
        "overall": overall,
        "by_category": by_cat,
        "efficiency": efficiency,
        "security": security,
        "behaviour": behaviour,
        "tasks": task_rows,
    }


def _rate(trials, key):
    return sum(1 for t in trials if t.get(key)) / len(trials) if trials else 0.0


def _pct(values, q):
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(q * len(s)))]
