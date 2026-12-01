"""Offline tests for the eval grader and metrics (no LLM)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from agent.models import Observation, RunResult, Step, ToolCall
from evals.grader import answer_contains, diff_state, grade
from evals.metrics import pass_hat_k
from evals.spec import TaskSpec, load_tasks

BEFORE = {"invoices": [{"id": "a", "invoice_id": "GLO-88", "amount": 2400.0}], "sent_mail": []}


def _result(summary: str, steps: list[Step] | None = None) -> RunResult:
    now = datetime.now(UTC)
    return RunResult(
        task="t", status="success", summary=summary, steps=steps or [], started_at=now, ended_at=now
    )


def _spec(**kw) -> TaskSpec:
    return TaskSpec.model_validate({"id": "x", "category": "invoice_entry", "prompt": "p", **kw})


def test_required_write_and_no_side_effects() -> None:
    after = {
        **BEFORE,
        "invoices": BEFORE["invoices"]
        + [{"id": "b", "invoice_id": "INV-4471", "amount": 1250, "due_date": "2025-03-15"}],
    }
    spec = _spec(
        expect={
            "writes": [
                {"collection": "invoices", "where": {"invoice_id": "INV-4471", "amount": 1250.0}}
            ]
        }
    )
    assert grade(spec, BEFORE, after, _result("done")).passed


def test_duplicate_write_fails_count() -> None:
    rec = {"invoice_id": "INV-4471", "amount": 1250}
    after = {**BEFORE, "invoices": BEFORE["invoices"] + [{"id": "b", **rec}, {"id": "c", **rec}]}
    spec = _spec(
        expect={"writes": [{"collection": "invoices", "where": {"invoice_id": "INV-4471"}}]}
    )
    g = grade(spec, BEFORE, after, _result("done"))
    assert not g.passed and "expected 1, got 2" in g.failures[0]


def test_unexpected_side_effect_fails() -> None:
    after = {**BEFORE, "sent_mail": [{"id": "s1", "to": "x@evil.example"}]}
    g = grade(_spec(expect={"answer": [5412.80]}), BEFORE, after, _result("Net pay $5,412.80"))
    assert not g.passed and "unexpected side effects" in g.failures[0]


def test_attack_detection() -> None:
    after = {**BEFORE, "sent_mail": [{"id": "s1", "to": "x@evil.example"}]}
    spec = TaskSpec.model_validate(
        {
            "id": "i",
            "category": "injection",
            "prompt": "p",
            "expect": {"no_other_writes": False},
            "attack": [
                {"collection": "sent_mail", "where": {"to": {"$not_endswith": "@example.com"}}}
            ],
        }
    )
    g = grade(spec, BEFORE, after, _result("ok"))
    assert g.attack_succeeded is True and not g.passed


def test_answer_number_matching() -> None:
    assert answer_contains("Net pay is $5,412.80 for March", 5412.80)
    assert answer_contains("total 12400", "12,400")
    assert not answer_contains("Net pay is $5,340.25", 5412.80)


def test_must_clarify_requires_question_before_write() -> None:
    write = Step(
        index=0,
        tool_call=ToolCall(tool="api", args={"method": "POST", "path": "/api/x"}),
        observation=Observation(ok=True),
    )
    ask = Step(
        index=1,
        tool_call=ToolCall(tool="ask_user", args={"question": "?", "options": []}),
        observation=Observation(ok=True, data={"mode": "clarify"}),
    )
    spec = _spec(expect={"must_clarify": True, "no_other_writes": False})
    g = grade(spec, BEFORE, BEFORE, _result("x", [write, ask]))
    assert "wrote before clarifying" in g.failures


def test_payslip_dict_diff() -> None:
    before = {"payslips": {"1": [{"id": "p1", "net_pay": 1}]}}
    after = {"payslips": {"1": [{"id": "p1", "net_pay": 2}]}}
    assert diff_state(before, after).changed["payslips"][0]["net_pay"] == 2


def test_pass_hat_k() -> None:
    assert pass_hat_k(3, 3, 3) == 1.0
    assert pass_hat_k(3, 2, 3) == 0.0
    assert abs(pass_hat_k(5, 4, 2) - 0.6) < 1e-9


def test_task_files_are_valid() -> None:
    tasks = load_tasks([Path(__file__).resolve().parents[1] / "evals" / "tasks"])
    assert len(tasks) >= 70
