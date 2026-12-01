"""Deterministic summary templates."""

from __future__ import annotations

from agent.memory import Memory
from agent.models import Observation, ToolCall, VerificationResult
from agent.summary import build_summary


def _posted_invoice(mem: Memory) -> None:
    """The invoice template only claims a submission when a POST succeeded."""
    mem.add_step(0, "", ToolCall(tool="api", args={"method": "POST", "path": "/api/invoices"}),
                 Observation(ok=True, data={"status_code": 201}))


def test_invoice_summary_template() -> None:
    mem = Memory(task="enter Acme invoice into finance")
    mem.remember("invoice_amount", 1250.0, 0)
    mem.remember("invoice_due_date", "2025-03-15", 0)
    mem.remember("invoice_id", "INV-4471", 0)
    mem.remember("sender", "Acme Corp", 0)
    _posted_invoice(mem)
    text = build_summary(
        mem.task,
        mem,
        VerificationResult(passed=True, checks=["ok"], method="api_requery"),
    )
    assert "INV-4471" in text
    assert "$1,250.00" in text
    assert "2025-03-15" in text
    assert "Verified" in text
    assert "unknown" not in text.lower()
    # Without verifier details, no embedded record JSON yet.
    assert "Source mail record:" not in text


def test_invoice_summary_missing_id_is_explicit() -> None:
    mem = Memory(task="enter Acme invoice into finance")
    mem.remember("invoice_amount", 1250.0, 0)
    mem.remember("invoice_due_date", "2025-03-15", 0)
    # Deliberately do not remember invoice_id; do not use finance_invoice_id.
    mem.remember("finance_invoice_id", "INV-B28C", 0)
    _posted_invoice(mem)
    text = build_summary(
        mem.task,
        mem,
        VerificationResult(passed=False, checks=[], method="api_requery"),
    )
    assert "NOT EXTRACTED" in text
    assert "INV-B28C" not in text


def test_payslip_summary_template() -> None:
    mem = Memory(task="Look up employee 42 net pay")
    mem.remember("employee_id", 42, 0)
    mem.remember("net_pay", 5412.8, 0)
    text = build_summary(
        mem.task,
        mem,
        VerificationResult(passed=True, checks=["ok"], method="api_requery"),
    )
    assert "Employee 42" in text
    assert "$5,412.80" in text
    assert "Verified" in text
    assert "re-queried the mock app" in text


def test_read_only_leave_question_does_not_claim_a_filing() -> None:
    mem = Memory(task="Does employee 7 have any leave booked?")
    text = build_summary(mem.task, mem, None, fallback="Yes: 2025-04-14 to 2025-04-18.")
    assert "Filed leave" not in text
    assert "2025-04-14" in text
