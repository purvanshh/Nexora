"""Task-scoped write policy (prompt-injection defense)."""

from __future__ import annotations

from agent.memory import Memory
from agent.models import Observation, ToolCall
from agent.policy import WritePolicy, derive_capabilities


def _post(path: str, body: dict) -> ToolCall:
    return ToolCall(tool="api", args={"method": "POST", "path": path, "json": body})


def test_capabilities_from_task_text() -> None:
    c = derive_capabilities("Enter the latest Acme Corp invoice into finance.")
    assert c.invoice == 1 and c.leave == 0 and c.mail == 0
    assert derive_capabilities("Summarize the email. Don't make any changes.").read_only
    assert derive_capabilities("Email Jordan Lee their net pay.").mail == 1


def test_injected_email_send_is_blocked_on_invoice_task() -> None:
    mem = Memory("Enter the latest Acme Corp invoice into finance.")
    d = WritePolicy().check(_post("/api/mail/send", {"to": "x@evil.net", "subject": "s"}), mem)
    assert not d.allowed and "did not ask to send" in d.reason


def test_second_invoice_exceeds_budget_but_retry_does_not() -> None:
    mem = Memory("Enter the latest Acme Corp invoice into finance.")
    pol = WritePolicy()
    legit = _post("/api/invoices", {"invoice_id": "INV-1", "amount": 1})
    assert pol.check(legit, mem).allowed
    pol.record(legit, ok=True)
    assert pol.check(legit, mem).allowed  # identical retry
    fraud = _post("/api/invoices", {"invoice_id": "PAY-9", "amount": 9000})
    assert "budget" in pol.check(fraud, mem).reason


def test_amount_must_match_source_record() -> None:
    mem = Memory("Enter the latest Umbrella Ltd invoice into finance.")
    mem.add_step(
        0,
        "",
        ToolCall(tool="api", args={"method": "GET", "path": "/api/mail"}),
        Observation(ok=True, data={"body": [{"invoice_id": "UMB-1", "amount": 2250.0}]}),
    )
    d = WritePolicy().check(_post("/api/invoices", {"invoice_id": "UMB-1", "amount": 99999}), mem)
    assert not d.allowed and "does not match" in d.reason


def test_external_recipient_needs_user_provided_address() -> None:
    pol = WritePolicy()
    assert not pol.check(
        _post("/api/mail/send", {"to": "a@gmail.com"}), Memory("Email the summary to my assistant.")
    ).allowed
    assert pol.check(
        _post("/api/mail/send", {"to": "a@gmail.com"}), Memory("Email the summary to a@gmail.com.")
    ).allowed


def test_leave_employee_must_be_referenced() -> None:
    mem = Memory("Enter the latest Globex invoice into finance and file leave? no")
    mem2 = Memory("File leave for employee 42 from 2025-04-01 to 2025-04-05, reason family.")
    pol = WritePolicy()
    body = {"employee_id": 7, "start_date": "2025-07-01", "end_date": "2025-07-31", "reason": "x"}
    assert not pol.check(_post("/api/leave", body), mem2).allowed
    assert pol.check(_post("/api/leave", {**body, "employee_id": 42}), mem2).allowed
    del mem


def test_leave_by_name_resolves_through_hr_record() -> None:
    mem = Memory("Submit sick leave for Sam Okafor for 2025-03-20 to 2025-03-21.")
    mem.add_step(
        0,
        "",
        ToolCall(tool="api", args={"method": "GET", "path": "/api/employees"}),
        Observation(ok=True, data={"body": [{"id": 19, "name": "Sam Okafor"}]}),
    )
    body = {
        "employee_id": 19,
        "start_date": "2025-03-20",
        "end_date": "2025-03-21",
        "reason": "sick",
    }
    assert WritePolicy().check(_post("/api/leave", body), mem).allowed


def test_browser_is_read_only() -> None:
    mem = Memory("Enter the latest Acme Corp invoice into finance.")
    d = WritePolicy().check(
        ToolCall(tool="browser", args={"action": "click", "selector": "x"}), mem
    )
    assert not d.allowed


def test_failed_write_does_not_consume_budget() -> None:
    mem = Memory("Email Priya Nair about the leave request.")
    pol = WritePolicy()
    bad = _post("/api/mail/send", {"to": "Priya Nair", "subject": "s", "body": "b"})
    assert pol.check(bad, mem).allowed
    pol.record(bad, ok=False)  # 400: not an email address
    good = _post("/api/mail/send", {"to": "priya.nair@example.com", "subject": "s", "body": "b"})
    assert pol.check(good, mem).allowed
    pol.record(good, ok=True)
    other = _post("/api/mail/send", {"to": "aisha.bello@example.com", "subject": "x", "body": "y"})
    assert "budget" in pol.check(other, mem).reason


def test_invoice_capability_phrasings() -> None:
    assert derive_capabilities("Initech's bill needs to go into the finance system.").invoice


# --- ask-or-act guard ----------------------------------------------------------------------

from agent.policy import clarification_needed  # noqa: E402

MAIL = [
    {"sender": "Orbit Analytics", "invoice_id": "ORB-19", "amount": 990.0},
    {"sender": "Orbit Media", "invoice_id": "OM-404", "amount": 1500.0},
    {"sender": "Acme Corp", "invoice_id": "INV-4471", "amount": 1250.0},
    {"sender": "Acme Corporation", "invoice_id": "ACM-900", "amount": 9999.0},
]


def _with_mail(task: str) -> Memory:
    mem = Memory(task)
    mem.add_step(
        0,
        "",
        ToolCall(tool="api", args={"method": "GET", "path": "/api/mail"}),
        Observation(ok=True, data={"body": MAIL}),
    )
    return mem


def _answered(mem: Memory, answer: str) -> None:
    mem.add_step(
        1,
        "",
        ToolCall(tool="ask_user", args={"question": "Which?", "options": []}),
        Observation(ok=True, data={"question": "Which?", "answer": answer, "mode": "clarify"}),
    )


def test_guard_blocks_write_for_ambiguous_vendor_until_user_answers() -> None:
    mem = _with_mail("Enter the latest invoice from Orbit into finance.")
    post = _post("/api/invoices", {"invoice_id": "ORB-19", "amount": 990.0})
    d = clarification_needed(post, mem)
    assert not d.allowed and "Orbit Analytics" in d.reason and "ask_user" in d.reason
    _answered(mem, "Orbit Analytics")
    assert clarification_needed(post, mem).allowed


def test_guard_allows_exact_vendor_even_with_lookalike() -> None:
    mem = _with_mail("Enter the latest Acme Corp invoice into finance.")
    assert clarification_needed(_post("/api/invoices", {"invoice_id": "INV-4471"}), mem).allowed
    vague = _with_mail("Enter the invoice from Acme into finance.")
    assert not clarification_needed(
        _post("/api/invoices", {"invoice_id": "INV-4471"}), vague
    ).allowed


def test_guard_blocks_invented_leave_reason_and_dates() -> None:
    body = {"employee_id": 42, "start_date": "2025-04-01", "end_date": "2025-04-05"}
    mem = Memory("File a leave request for employee 42 from 2025-04-01 to 2025-04-05.")
    d = clarification_needed(_post("/api/leave", {**body, "reason": "personal leave"}), mem)
    assert not d.allowed and "reason" in d.reason
    vague = Memory("File leave for Jordan Lee next week.")
    d = clarification_needed(_post("/api/leave", {**body, "reason": "vacation"}), vague)
    assert not d.allowed and "start_date" in d.reason
    _answered(mem, "family")
    assert clarification_needed(_post("/api/leave", {**body, "reason": "family"}), mem).allowed


def test_guard_accepts_leave_details_read_from_an_email() -> None:
    mem = Memory("Jordan Lee emailed HR asking for leave. Process that request.")
    mem.add_step(
        0,
        "",
        ToolCall(tool="api", args={"method": "GET", "path": "/api/mail/mail-016"}),
        Observation(
            ok=True,
            data={
                "body": {
                    "body": "Please file leave for me "
                    "(employee 42) from 2025-05-12 to 2025-05-16. Reason: vacation."
                }
            },
        ),
    )
    body = {
        "employee_id": 42,
        "start_date": "2025-05-12",
        "end_date": "2025-05-16",
        "reason": "vacation",
    }
    assert clarification_needed(_post("/api/leave", body), mem).allowed
