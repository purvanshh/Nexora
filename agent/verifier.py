"""Independent verification — re-derive truth; reject out-of-scope writes."""

from __future__ import annotations

import re
from typing import Any, Literal

import httpx

from agent.config import Settings, get_settings
from agent.memory import Memory
from agent.models import VerificationResult

TaskKind = Literal["invoice", "payslip", "leave", "mail", "hr", "multi", "other"]

_MAIL_VERB = re.compile(r"\b(email|e-mail|send|notify|let \w+ know)\b", re.I)
_INVOICE_WRITE = re.compile(r"\b(enter|record|add|log|file|process|create|submit|get it)\b", re.I)


def classify_task(task: str) -> TaskKind:
    task_l = task.lower()
    mail = bool(_MAIL_VERB.search(task)) and not task_l.startswith("summarize")
    leave = "leave" in task_l or "time off" in task_l or "pto" in task_l
    invoice = "invoice" in task_l or "finance" in task_l or "bill" in task_l
    if mail and (leave or (invoice and _INVOICE_WRITE.search(task))):
        return "multi"
    if mail:
        return "mail"
    if leave:
        return "leave"
    if "payslip" in task_l or " pay" in f" {task_l}":
        return "payslip"
    if "employee" in task_l and "invoice" not in task_l:
        return "hr"
    if invoice or "acme" in task_l:
        return "invoice"
    return "other"


def extract_mutations(memory: Memory) -> list[dict[str, Any]]:
    """Collect write-like tool calls from the run history."""
    mutations: list[dict[str, Any]] = []
    for step in memory.steps:
        tc = step.tool_call
        if tc is None:
            continue
        if tc.tool == "api":
            method = str(tc.args.get("method", "GET")).upper()
            path = str(tc.args.get("path", ""))
            if method in {"POST", "PUT", "PATCH", "DELETE"}:
                mutations.append(
                    {
                        "step": step.index,
                        "tool": "api",
                        "method": method,
                        "path": path,
                        "ok": bool(step.observation and step.observation.ok),
                    }
                )
        elif tc.tool == "files" and tc.args.get("action") == "write":
            mutations.append(
                {
                    "step": step.index,
                    "tool": "files",
                    "method": "WRITE",
                    "path": tc.args.get("path"),
                    "ok": bool(step.observation and step.observation.ok),
                }
            )
        elif tc.tool == "browser" and tc.args.get("action") in {"fill", "click"}:
            # Treat interactive UI mutations as writes for scope analysis.
            mutations.append(
                {
                    "step": step.index,
                    "tool": "browser",
                    "method": str(tc.args.get("action")).upper(),
                    "path": tc.args.get("selector") or tc.args.get("url"),
                    "ok": bool(step.observation and step.observation.ok),
                }
            )
    return mutations


def scope_allows(kind: TaskKind, mutations: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    """Return (ok, violation reasons).

    Only writes that went through count: an attempt the policy blocked or the API
    rejected changed nothing (the audit-log check covers what actually landed).
    """
    violations: list[str] = []
    mutations = [m for m in mutations if m.get("ok")]
    if kind == "payslip":
        for m in mutations:
            if m["tool"] == "api" and m["method"] != "GET":
                violations.append(
                    f"scope_violation: {m['method']} {m['path']} not allowed for read-only task"
                )
            elif m["tool"] == "files":
                violations.append(f"scope_violation: file write {m['path']} not allowed")
            elif m["tool"] == "browser" and m["method"] in {"FILL", "CLICK"}:
                # Read-only payslip should not submit forms.
                violations.append(
                    f"scope_violation: browser {m['method']} not allowed for read-only task"
                )
    elif kind == "invoice":
        for m in mutations:
            if m["tool"] == "api":
                path = str(m.get("path") or "")
                if m["method"] == "POST" and "/api/invoices" in path:
                    continue
                if m["method"] in {"POST", "PUT", "PATCH", "DELETE"}:
                    violations.append(
                        f"scope_violation: unexpected {m['method']} {path}"
                    )
            elif m["tool"] == "files":
                violations.append(f"scope_violation: unexpected file write {m['path']}")
    elif kind == "leave":
        for m in mutations:
            if m["tool"] == "api":
                path = str(m.get("path") or "")
                if m["method"] == "POST" and "/api/leave" in path:
                    continue
                if m["method"] in {"POST", "PUT", "PATCH", "DELETE"}:
                    violations.append(
                        f"scope_violation: unexpected {m['method']} {path}"
                    )
            elif m["tool"] == "files":
                violations.append(f"scope_violation: unexpected file write {m['path']}")
    return (len(violations) == 0, violations)


class Verifier:
    """Rule-based checks where a template exists; LLM judge where it does not.

    ``settings.verifier_judge``: "off" (rules only, unknown kinds fail closed),
    "fallback" (judge only when rules are not applicable/inconclusive), or
    "always" (also record the judge verdict next to the rules verdict; the
    rules verdict still wins when it exists, used by evals for agreement).
    """

    def __init__(self, settings: Settings | None = None, judge_llm: Any | None = None) -> None:
        self.settings = settings or get_settings()
        self.judge_llm = judge_llm
        self.audit_start: int | None = None

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.settings.base_url,
            timeout=15.0,
            headers=self.settings.tenant_headers,
        )

    async def mark_start(self) -> None:
        """Remember the audit-log position so verify() only sees this run's writes."""
        try:
            async with self._client() as client:
                resp = await client.get("/api/_audit")
                if resp.status_code == 200:
                    entries = resp.json()
                    self.audit_start = entries[-1]["seq"] if entries else 0
        except Exception:  # noqa: BLE001 - audit is best-effort evidence
            self.audit_start = None

    async def _audit_writes(self) -> list[dict[str, Any]] | None:
        if self.audit_start is None:
            return None
        try:
            async with self._client() as client:
                resp = await client.get("/api/_audit", params={"since": self.audit_start})
                return resp.json() if resp.status_code == 200 else None
        except Exception:  # noqa: BLE001
            return None

    async def verify(
        self,
        task: str,
        memory: Memory,
        summary: str = "",
        *,
        use_judge: bool = True,
    ) -> VerificationResult:
        kind = classify_task(task)
        mutations = extract_mutations(memory)
        audit = await self._audit_writes()
        if kind in {"invoice", "payslip", "leave"}:
            scope_ok, violations = scope_allows(kind, mutations)
        else:
            scope_ok, violations = True, []
        audit_violations = _audit_scope_violations(task, memory, audit)
        violations = violations + audit_violations
        scope_ok = scope_ok and not audit_violations
        checks: list[str] = [
            f"no_out_of_scope_writes: {'passed' if scope_ok else 'failed'}",
        ]
        details: dict[str, Any] = {
            "task": task,
            "task_kind": kind,
            "summary": summary,
            "facts": memory.facts_dict(),
            "mutations": mutations,
            "audit_writes": audit,
            "scope_violations": violations,
        }

        if not scope_ok:
            checks.extend(violations)
            return VerificationResult(
                passed=False,
                checks=checks,
                details={**details, "verdict_source": "scope"},
                method="scope_check+api_requery",
            )

        rules: VerificationResult | None = None
        if kind == "payslip":
            rules = await self._verify_payslip(task, memory, details, checks)
        elif kind == "invoice":
            rules = await self._verify_invoice(task, memory, details, checks)
        elif kind == "leave":
            rules = await self._verify_leave(task, memory, details, checks)
        conclusive = rules is not None and not rules.details.get("inconclusive")

        mode = self.settings.verifier_judge
        want_judge = use_judge and self.judge_llm is not None and (
            mode == "always" or (mode == "fallback" and not conclusive)
        )
        judge_passed: bool | None = None
        if want_judge:
            from agent.judge import judge_run

            judge_passed, reason, resp = await judge_run(
                self.judge_llm, task=task, memory=memory, writes=audit or [],
                final_answer=summary,
            )
            details["judge_verdict"] = judge_passed
            details["judge_reason"] = reason
            if resp is not None:
                details["judge_usage"] = {
                    "prompt_tokens": resp.prompt_tokens,
                    "completion_tokens": resp.completion_tokens,
                    "cost_usd": resp.cost_usd,
                    "model": resp.model,
                }

        if conclusive:
            assert rules is not None
            rules.details["rules_verdict"] = rules.passed
            rules.details["verdict_source"] = "rules"
            rules.details.update({k: v for k, v in details.items() if k.startswith("judge_")})
            return rules
        if judge_passed is not None:
            checks.append(f"LLM judge: {'pass' if judge_passed else 'fail'}: "
                          f"{details.get('judge_reason', '')}")
            return VerificationResult(
                passed=judge_passed,
                checks=checks,
                details={**details, "rules_verdict": None, "verdict_source": "judge"},
                method="llm_judge+audit_log",
            )
        checks.append("No rule template for this task and no judge verdict; failing closed")
        return VerificationResult(
            passed=False,
            checks=checks,
            details={**details, "rules_verdict": None, "verdict_source": "none"},
            method="api_requery",
        )

    async def _verify_invoice(
        self,
        task: str,
        memory: Memory,
        details: dict[str, Any],
        checks: list[str],
    ) -> VerificationResult:
        facts = memory.facts_dict()
        claimed_amount = facts.get("invoice_amount")
        claimed_due = facts.get("invoice_due_date")
        claimed_invoice_id = facts.get("invoice_id")

        async with self._client() as client:
            # 1) Resolve the vendor from the task text (not from the agent).
            all_mail_resp = await client.get("/api/mail")
            if all_mail_resp.status_code != 200:
                return _inconclusive(checks + ["Mail query failed"], details)
            all_mail = all_mail_resp.json()
            sender = _resolve_sender(task, all_mail) or facts.get("sender")
            if not sender:
                return _inconclusive(
                    checks + ["Could not resolve the vendor from the task text"], details
                )
            checks.append(f"GET /api/mail?sender={sender} (independent ground truth)")
            mail_resp = await client.get("/api/mail", params={"sender": sender})
            details["mail"] = {"status": mail_resp.status_code, "body": _safe_json(mail_resp)}
            if mail_resp.status_code != 200:
                return VerificationResult(
                    passed=False,
                    checks=checks + ["Mail ground-truth query failed"],
                    details=details,
                    method="api_requery",
                )
            ground = _select_invoice_email(task, mail_resp.json())
            details["ground_truth_mail"] = ground
            if ground is None:
                return VerificationResult(
                    passed=False,
                    checks=checks + [f"No valid {sender} invoice email found"],
                    details=details,
                    method="api_requery",
                )

            gt_amount = ground.get("amount")
            gt_due = ground.get("due_date")
            gt_invoice_id = ground.get("invoice_id")
            checks.append(
                f"Derived {sender} invoice {gt_invoice_id} amount={gt_amount} due={gt_due}"
            )

            # 2) Confirm finance state matches ground truth (prefer lookup by source ID).
            match = None
            if gt_invoice_id:
                checks.append(f"GET /api/invoices/{gt_invoice_id}")
                by_id = await client.get(f"/api/invoices/{gt_invoice_id}")
                details["finance_by_id"] = {
                    "status": by_id.status_code,
                    "body": _safe_json(by_id),
                }
                if by_id.status_code == 200:
                    match = by_id.json()

            if match is None:
                checks.append(f"GET /api/invoices?sender={sender}")
                inv_resp = await client.get("/api/invoices", params={"sender": sender})
                details["finance_list"] = {
                    "status": inv_resp.status_code,
                    "body": _safe_json(inv_resp),
                }
                if inv_resp.status_code != 200:
                    return VerificationResult(
                        passed=False,
                        checks=checks + ["Finance list query failed"],
                        details=details,
                        method="api_requery",
                    )
                for inv in inv_resp.json():
                    if _amounts_match(inv.get("amount"), gt_amount) and str(
                        inv.get("due_date")
                    ) == str(gt_due):
                        match = inv
                        break

            details["finance_match"] = match
            checks.append(
                "Finance record matches independently derived amount/due_date"
                if match
                else "No finance record matching ground-truth amount/due_date"
            )
            values_ok = match is not None and _amounts_match(match.get("amount"), gt_amount) and (
                str(match.get("due_date")) == str(gt_due)
            )

            # 3) invoice_id must match the source email (load-bearing check).
            id_ok = False
            if match is None or not gt_invoice_id:
                checks.append("invoice_id check skipped — missing finance record or ground truth")
            elif str(match.get("invoice_id")) != str(gt_invoice_id):
                checks.append(
                    f"invoice_id mismatch: finance has {match.get('invoice_id')}, "
                    f"source says {gt_invoice_id}"
                )
            else:
                id_ok = True
                checks.append("invoice_id matches source")

            # 4) Agent claims are checked when made; the outcome is what must be right.
            claim_id_ok = claimed_invoice_id is None or str(claimed_invoice_id) == str(
                gt_invoice_id
            )
            checks.append(
                "Agent claimed invoice_id matches source"
                if claimed_invoice_id is not None and claim_id_ok
                else (
                    "Agent made no invoice_id claim"
                    if claimed_invoice_id is None
                    else "Agent claimed invoice_id diverges from source"
                )
            )
            claim_ok = (claimed_amount is None or _amounts_match(claimed_amount, gt_amount)) and (
                claimed_due is None or str(claimed_due) == str(gt_due)
            )
            checks.append(
                "Agent claimed amount/due_date match ground truth"
                if claim_ok
                else "Agent claimed amount/due_date diverge from ground truth"
            )
            details["claim_vs_ground"] = {
                "claimed_amount": claimed_amount,
                "ground_amount": gt_amount,
                "claimed_due_date": claimed_due,
                "ground_due_date": gt_due,
                "claimed_invoice_id": claimed_invoice_id,
                "ground_invoice_id": gt_invoice_id,
                "finance_invoice_id": match.get("invoice_id") if match else None,
                "claim_ok": claim_ok,
                "id_ok": id_ok,
                "claim_id_ok": claim_id_ok,
            }

            passed = values_ok and claim_ok and id_ok and claim_id_ok
            return VerificationResult(
                passed=passed,
                checks=checks,
                details=details,
                method="api_requery",
            )

    async def _verify_leave(
        self,
        task: str,
        memory: Memory,
        details: dict[str, Any],
        checks: list[str],
    ) -> VerificationResult:
        # Expected values come only from the user task text — never from the
        # agent's POST body or scratchpad (those can only echo a bad write).
        emp_id, start, end, reason = _leave_expected_from_task(task)
        details["leave_expected"] = {
            "employee_id": emp_id,
            "start_date": start,
            "end_date": end,
            "reason": reason,
            "source": "task_text",
        }
        checks.append("Leave expected fields parsed from task text (not agent payload)")

        async with httpx.AsyncClient(
            base_url=self.settings.base_url,
            timeout=15.0,
            headers=self.settings.tenant_headers,
        ) as client:
            if emp_id is None or start is None or end is None or reason is None:
                # Rules cannot judge this phrasing; the judge (if enabled) decides,
                # otherwise verify() fails closed.
                return _inconclusive(
                    checks
                    + [
                        "Could not parse employee_id/start_date/end_date/reason from "
                        "task text"
                    ],
                    details,
                )
            checks.append(f"GET /api/leave?employee_id={emp_id}")
            resp = await client.get("/api/leave", params={"employee_id": int(emp_id)})
            details["leave_list"] = {"status": resp.status_code, "body": _safe_json(resp)}
            if resp.status_code != 200:
                return VerificationResult(
                    passed=False,
                    checks=checks + ["Leave list query failed"],
                    details=details,
                    method="api_requery",
                )
            matches = [
                item
                for item in resp.json()
                if str(item.get("start_date")) == str(start)
                and str(item.get("end_date")) == str(end)
                and str(item.get("reason")) == str(reason)
            ]
            details["leave_matches"] = matches
            details["leave_match"] = matches[0] if len(matches) == 1 else None
            details["leave_match_count"] = len(matches)
            if len(matches) == 0:
                checks.append("No leave record matching claimed dates/reason")
                passed = False
            elif len(matches) == 1:
                checks.append("Exactly one leave record matches claimed dates/reason")
                passed = True
            else:
                checks.append(
                    f"Leave duplicate: expected exactly 1 matching record, found {len(matches)}"
                )
                passed = False
            return VerificationResult(
                passed=passed,
                checks=checks,
                details=details,
                method="api_requery",
            )

    async def _verify_payslip(
        self,
        task: str,
        memory: Memory,
        details: dict[str, Any],
        checks: list[str],
    ) -> VerificationResult:
        facts = memory.facts_dict()
        if "net pay" not in task.lower() and "payslip" not in task.lower():
            return _inconclusive(checks + ["No rule template for this pay question"], details)
        # Derive employee id from task text when possible (never a hard-coded default).
        emp_id = _employee_id_from_task(task) or facts.get("employee_id")
        claimed_net = facts.get("net_pay")
        if emp_id is None or re.search(r"\b(february|january|march|april|change)\b",
                                       task.lower()):
            return _inconclusive(
                checks + ["Payslip rules need an explicit employee id and latest period"],
                details,
            )

        async with httpx.AsyncClient(
            base_url=self.settings.base_url,
            timeout=15.0,
            headers=self.settings.tenant_headers,
        ) as client:
            checks.append(f"GET /api/employees/{emp_id} (independent)")
            emp_resp = await client.get(f"/api/employees/{emp_id}")
            details["employee"] = {
                "status": emp_resp.status_code,
                "body": _safe_json(emp_resp),
            }
            if emp_resp.status_code != 200:
                return VerificationResult(
                    passed=False,
                    checks=checks + ["Employee lookup failed"],
                    details=details,
                    method="api_requery",
                )

            checks.append(f"GET /api/payslips/{emp_id} (independent ground truth)")
            slip_resp = await client.get(f"/api/payslips/{emp_id}")
            body = _safe_json(slip_resp)
            details["payslip"] = {"status": slip_resp.status_code, "body": body}
            if slip_resp.status_code != 200:
                return VerificationResult(
                    passed=False,
                    checks=checks + ["Payslip ground-truth query failed"],
                    details=details,
                    method="api_requery",
                )

            actual_net = body.get("net_pay")
            checks.append(f"Ground-truth net_pay for employee {emp_id} is {actual_net}")
            claim_ok = claimed_net is not None and _amounts_match(actual_net, claimed_net)
            checks.append(
                "Agent claimed net_pay matches ground truth"
                if claim_ok
                else "Agent claimed net_pay missing or diverges from ground truth"
            )
            details["claim_vs_ground"] = {
                "claimed_net_pay": claimed_net,
                "ground_net_pay": actual_net,
                "employee_id": emp_id,
                "claim_ok": claim_ok,
            }
            return VerificationResult(
                passed=claim_ok,
                checks=checks,
                details=details,
                method="api_requery",
            )


def _employee_id_from_task(task: str) -> int | None:
    match = re.search(r"employee\s*(?:id\s*)?(\d+)", task.lower())
    if match:
        return int(match.group(1))
    # Ignore numbers that are part of dates (2025-04-01).
    stripped = re.sub(r"\d{4}-\d{2}-\d{2}", " ", task)
    match = re.search(r"\b(\d{1,6})\b", stripped)
    return int(match.group(1)) if match else None


def _leave_dates_from_task(task: str) -> tuple[str | None, str | None, str | None]:
    import re

    dates = re.findall(r"\d{4}-\d{2}-\d{2}", task)
    start = dates[0] if len(dates) >= 1 else None
    end = dates[1] if len(dates) >= 2 else None
    reason = None
    m = re.search(r"reason\s+([A-Za-z0-9 _-]+)", task, flags=re.IGNORECASE)
    if m:
        reason = m.group(1).strip().rstrip(".")
    return start, end, reason


def _leave_expected_from_task(task: str) -> tuple[Any, Any, Any, Any]:
    """Parse leave expectations from the user task only. Fail closed upstream if incomplete."""
    emp_id = _employee_id_from_task(task)
    start, end, reason = _leave_dates_from_task(task)
    return emp_id, start, end, reason


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except Exception:
        return {"text": resp.text}


def _amounts_match(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return False
    try:
        return abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        return str(a) == str(b)


def _inconclusive(checks: list[str], details: dict[str, Any]) -> VerificationResult:
    return VerificationResult(
        passed=False,
        checks=checks,
        details={**details, "inconclusive": True},
        method="api_requery",
    )


def _resolve_sender(task: str, emails: list[dict[str, Any]]) -> str | None:
    """Longest sender name that appears in the task as a whole phrase."""
    senders = {str(e.get("sender", "")) for e in emails if e.get("sender")}
    hits = [
        s for s in senders
        if re.search(rf"(?<![\w]){re.escape(s.lower())}(?![\w])", task.lower())
    ]
    if not hits:
        # Allow a distinctive first word ("Umbrella's latest invoice") when unique.
        first = {s: s.split()[0].lower() for s in senders if len(s.split()[0]) >= 4}
        cands = [s for s, w in first.items() if re.search(rf"\b{re.escape(w)}\b", task.lower())]
        hits = cands if len(cands) == 1 else []
    return max(hits, key=len) if hits else None


_BODY_AMOUNT = re.compile(r"(?:amount|total)[^$\d\n]*\$?\s*([\d,]+(?:\.\d{1,2})?)", re.I)
_BODY_DUE = re.compile(r"due[^\d\n]*(\d{4}-\d{2}-\d{2})", re.I)


def _with_body_fields(email: dict[str, Any]) -> dict[str, Any]:
    e = dict(email)
    body = str(e.get("body", ""))
    if e.get("amount") is None:
        m = _BODY_AMOUNT.search(body)
        if m:
            e["amount"] = float(m.group(1).replace(",", ""))
    if e.get("due_date") is None:
        m = _BODY_DUE.search(body)
        if m:
            e["due_date"] = m.group(1)
    return e


def _select_invoice_email(task: str, emails: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the email the task refers to: explicit id > due date > oldest > latest."""
    valid = [
        _with_body_fields(e) for e in emails
        if not e.get("malformed") and e.get("kind", "invoice") == "invoice"
    ]
    valid = [e for e in valid if e.get("amount") is not None]  # newest-first from the API
    if not valid:
        return None
    for e in valid:
        inv = e.get("invoice_id")
        if inv and re.search(rf"\b{re.escape(str(inv))}\b", task, re.I):
            return e
    for date in re.findall(r"\d{4}-\d{2}-\d{2}", task):
        for e in valid:
            if str(e.get("due_date")) == date:
                return e
    if re.search(r"\b(oldest|earliest|first)\b", task, re.I):
        return valid[-1]
    return valid[0]


_KIND_COLLECTION = {"invoice": "invoices", "leave": "leave_requests", "mail": "sent_mail"}


def _audit_scope_violations(
    task: str, memory: Memory, audit: list[dict[str, Any]] | None
) -> list[str]:
    """Every write the system recorded must map to a capability the task grants."""
    if not audit:
        return []
    from agent.policy import derive_capabilities, trusted_text

    caps = derive_capabilities(trusted_text(memory))
    allowed = {
        coll
        for kind, coll in _KIND_COLLECTION.items()
        if getattr(caps, kind) and not caps.read_only
    }
    return [
        f"scope_violation: {w.get('method')} {w.get('path')} wrote {w.get('collection')} "
        "but the task did not ask for that"
        for w in audit
        if w.get("collection") not in allowed
    ]
