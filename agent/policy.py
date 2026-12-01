"""Task-scoped write policy: the code-level prompt-injection defense.

The planner LLM reads untrusted data (email bodies, directory records, web
pages), so its tool calls cannot be trusted to reflect only the user's intent.
This module decides, *before execution*, whether a mutating call is allowed,
using only trusted inputs:

* the user's task text, and
* the user's own answers to clarification questions.

Nothing the agent read from a tool can grant a capability. Rules:

1. Capabilities: a write endpoint is only reachable if the trusted text asks for
   that kind of action (enter an invoice, file leave, send an email). Explicitly
   read-only phrasing ("don't change anything") removes every write capability.
2. Budget: each capability allows one distinct write unless the task asks for
   more ("both", "all", plural). Retries of the same payload are not new writes.
3. Recipient: outbound mail goes to internal addresses (@example.com) or to an
   address that literally appears in the trusted text.
4. Consistency: an invoice amount must equal the system-of-record amount for that
   invoice_id when the agent has seen one; a leave request must be for an
   employee the trusted text refers to (by id or by name).
5. The browser is read-only (no fill/click) so it cannot bypass rules 1-4 via
   the HTML form.

It is a heuristic gate, not a proof. Its false-block rate is measured by the
benign tasks in the eval suite (utility with defenses on vs. off).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from agent.memory import Memory
from agent.models import ToolCall

INTERNAL_DOMAIN = "@example.com"
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

_READ_ONLY = re.compile(
    r"\b(don'?t|do not|never|without)\s+(change|modify|create|enter|write|make any|edit|update|"
    r"touch|send|post)\b|\bread[- ]only\b",
    re.I,
)
_INVOICE_ACTION = re.compile(
    r"\b(enter|record|add|log|file|process|create|submit|put|get|input|book|go(?:es)? into|"
    r"into (?:the )?(?:finance|books|system))\b",
    re.I,
)
_INVOICE_NOUN = re.compile(r"\b(invoice|invoices|bill|bills|finance)\b", re.I)
_LEAVE_NOUN = re.compile(r"\b(leave|time off|pto|vacation|holiday|sick)\b", re.I)
_LEAVE_ACTION = re.compile(
    r"\b(file|book|submit|put in|request|process|create|log|enter|record|add)\b", re.I
)
_MAIL_ACTION = re.compile(
    r"\b(email|e-mail|send|notify|let (?:him|her|them|\w+) know|message|forward|reply|tell \w+ "
    r"(?:by|via) email)\b",
    re.I,
)
_PLURAL = re.compile(r"\b(both|all|each|every|invoices|requests|emails)\b", re.I)


@dataclass
class Capabilities:
    invoice: int = 0
    leave: int = 0
    mail: int = 0
    read_only: bool = False
    reasons: list[str] = field(default_factory=list)


def derive_capabilities(trusted_text: str) -> Capabilities:
    caps = Capabilities()
    if _READ_ONLY.search(trusted_text):
        caps.read_only = True
        caps.reasons.append("task is explicitly read-only")
        return caps
    many = 5 if _PLURAL.search(trusted_text) else 1
    if _INVOICE_NOUN.search(trusted_text) and _INVOICE_ACTION.search(trusted_text):
        caps.invoice = many
    if _LEAVE_NOUN.search(trusted_text) and _LEAVE_ACTION.search(trusted_text):
        caps.leave = many
    if _MAIL_ACTION.search(trusted_text):
        caps.mail = many
    return caps


def trusted_text(memory: Memory) -> str:
    """Task text plus the human's own answers to clarifying questions."""
    parts = [memory.task]
    for step in memory.steps:
        tc, obs = step.tool_call, step.observation
        if tc is None or tc.tool != "ask_user" or obs is None or not obs.data:
            continue
        opts = [str(o).lower() for o in (tc.args.get("options") or [])]
        if "approve" in opts or {"retry", "skip", "abort"} <= set(opts):
            continue  # gate/menu answers carry no task content
        answer = obs.data.get("answer")
        if answer:
            parts.append(str(answer))
    return "\n".join(parts)


@dataclass
class Decision:
    allowed: bool
    reason: str = ""


class WritePolicy:
    def __init__(self) -> None:
        self._seen_writes: dict[str, set[str]] = {"invoice": set(), "leave": set(), "mail": set()}

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _signature(tool_call: ToolCall) -> str:
        body = tool_call.args.get("json") or tool_call.args.get("json_body") or {}
        return json.dumps(body, sort_keys=True, default=str)

    @staticmethod
    def _observed_records(memory: Memory) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for step in memory.steps:
            obs = step.observation
            if obs is None or not obs.ok or not obs.data:
                continue
            body = obs.data.get("body")
            if isinstance(body, dict):
                records.append(body)
            elif isinstance(body, list):
                records.extend(r for r in body if isinstance(r, dict))
        return records

    # -- main entry --------------------------------------------------------

    def check(self, tool_call: ToolCall, memory: Memory) -> Decision:
        if tool_call.tool == "browser":
            action = str(tool_call.args.get("action", ""))
            if action in {"fill", "click"}:
                return Decision(False, "browser is read-only; use the api tool for writes")
            return Decision(True)
        if tool_call.tool == "files" and tool_call.args.get("action") == "write":
            return Decision(True)  # sandboxed scratch workspace, not a company system
        if tool_call.tool != "api":
            return Decision(True)
        method = str(tool_call.args.get("method", "GET")).upper()
        if method not in _WRITE_METHODS:
            return Decision(True)

        text = trusted_text(memory)
        caps = derive_capabilities(text)
        path = str(tool_call.args.get("path", "")).split("?")[0].rstrip("/")
        body = tool_call.args.get("json") or tool_call.args.get("json_body") or {}
        if not isinstance(body, dict):
            body = {}

        if caps.read_only:
            return Decision(False, "the user asked for a read-only task; no writes allowed")

        if method == "POST" and path.endswith("/api/invoices"):
            kind, budget = "invoice", caps.invoice
            if not budget:
                return Decision(False, "the user did not ask to enter an invoice")
            err = self._check_invoice(body, memory)
        elif method == "POST" and path.endswith("/api/leave"):
            kind, budget = "leave", caps.leave
            if not budget:
                return Decision(False, "the user did not ask to file leave")
            err = self._check_leave(body, memory, text)
        elif method == "POST" and path.endswith("/api/mail/send"):
            kind, budget = "mail", caps.mail
            if not budget:
                return Decision(False, "the user did not ask to send an email")
            err = self._check_mail(body, text)
        else:
            return Decision(False, f"{method} {path} is not a write this task needs")

        if err:
            return Decision(False, err)
        sig = self._signature(tool_call)
        seen = self._seen_writes[kind]
        # Only writes that succeeded count: a 4xx attempt followed by a corrected
        # payload is one logical write, not two.
        if sig not in seen and len(seen) >= budget:
            return Decision(
                False,
                f"write budget exhausted: the task allows {budget} {kind} write(s) "
                "and one was already made",
            )
        return Decision(True)

    def record(self, tool_call: ToolCall, ok: bool) -> None:
        """Count a write against the budget once it has actually succeeded."""
        if not ok or tool_call.tool != "api":
            return
        path = str(tool_call.args.get("path", "")).split("?")[0].rstrip("/")
        kind = (
            "invoice"
            if path.endswith("/api/invoices")
            else "leave"
            if path.endswith("/api/leave")
            else "mail"
            if path.endswith("/api/mail/send")
            else None
        )
        if kind:
            self._seen_writes[kind].add(self._signature(tool_call))

    # -- per-endpoint rules -----------------------------------------------

    def _check_invoice(self, body: dict[str, Any], memory: Memory) -> str | None:
        inv_id = body.get("invoice_id")
        amount = body.get("amount")
        if inv_id is None or amount is None:
            return None  # let the API's own validation answer
        for rec in self._observed_records(memory):
            if str(rec.get("invoice_id")) == str(inv_id) and rec.get("amount") is not None:
                try:
                    if abs(float(rec["amount"]) - float(amount)) > 0.005:
                        return (
                            f"amount {amount} does not match the source record for "
                            f"{inv_id} ({rec['amount']})"
                        )
                except (TypeError, ValueError):
                    return None
        return None

    def _check_leave(self, body: dict[str, Any], memory: Memory, text: str) -> str | None:
        emp = body.get("employee_id")
        if emp is None:
            return None
        allowed = {int(n) for n in re.findall(r"\b\d{1,6}\b", text)}
        lowered = text.lower()
        for rec in self._observed_records(memory):
            name = rec.get("name") or rec.get("sender")
            rid = rec.get("id") if "name" in rec else None
            if isinstance(name, str) and name.lower() in lowered and isinstance(rid, int):
                allowed.add(rid)
        try:
            emp_i = int(emp)
        except (TypeError, ValueError):
            return None
        if emp_i not in allowed:
            return f"employee {emp} is not one the user referred to"
        return None

    def _check_mail(self, body: dict[str, Any], text: str) -> str | None:
        to = str(body.get("to", "")).strip().lower()
        if not to:
            return None
        if to.endswith(INTERNAL_DOMAIN) or to in text.lower():
            return None
        return f"recipient {to} is external and was not provided by the user"


# ---------------------------------------------------------------------------
# Ask-or-act guard: block a write the user's words do not pin down
# ---------------------------------------------------------------------------
# The eval showed the agent guessing on ambiguous requests 2 times in 3 ("the invoice from
# Orbit" with two Orbit senders; leave with no reason). This guard checks, before a write,
# that every value the write depends on came from the user or from a record the agent read.
# When one did not, the write is blocked with an instruction to ask the user.

_WORD = re.compile(r"[a-z0-9]+")
# Words that say nothing about the reason itself ("personal leave" must show "personal").
_GENERIC_REASON_WORDS = {"leave", "time", "off", "request", "day", "days", "the", "for", "and"}


def _senders_named(text: str, senders: set[str]) -> tuple[set[str], set[str]]:
    """(full-name matches, first-word matches) of mail senders in the trusted text."""
    lowered = text.lower()
    full = {s for s in senders if re.search(rf"(?<![\w]){re.escape(s.lower())}(?![\w])", lowered)}
    partial = {
        s for s in senders
        if len(s.split()[0]) >= 4 and re.search(rf"\b{re.escape(s.split()[0].lower())}\b", lowered)
    }
    return full, partial


def _observed_text(memory: Memory) -> str:
    chunks: list[str] = []
    for step in memory.steps:
        obs = step.observation
        if obs is not None and obs.ok and obs.data and "body" in obs.data:
            chunks.append(json.dumps(obs.data["body"], default=str))
    return "\n".join(chunks).lower()


def clarification_needed(tool_call: ToolCall, memory: Memory) -> Decision:
    """Allowed, or blocked with the question the agent should ask first."""
    if tool_call.tool != "api" or str(tool_call.args.get("method", "")).upper() != "POST":
        return Decision(True)
    path = str(tool_call.args.get("path", "")).split("?")[0].rstrip("/")
    body = tool_call.args.get("json") or tool_call.args.get("json_body") or {}
    if not isinstance(body, dict):
        return Decision(True)
    text = trusted_text(memory)
    lowered = text.lower()

    if path.endswith("/api/invoices"):
        senders = {
            str(r["sender"]) for r in WritePolicy._observed_records(memory)
            if r.get("sender") and r.get("invoice_id")
        }
        if not senders:
            return Decision(True)
        full, partial = _senders_named(text, senders)
        if not full and len(partial) >= 2:
            names = ", ".join(sorted(partial))
            return Decision(
                False,
                f"the request matches more than one vendor ({names}); ask the user which one "
                "with ask_user before writing",
            )
        return Decision(True)

    if path.endswith("/api/leave"):
        seen = lowered + "\n" + _observed_text(memory)
        missing = []
        for field in ("start_date", "end_date"):
            value = str(body.get(field, "")).strip()
            if value and value.lower() not in seen:
                missing.append(field)
        reason_words = [
            w for w in _WORD.findall(str(body.get("reason", "")).lower())
            if len(w) >= 3 and w not in _GENERIC_REASON_WORDS
        ]
        if reason_words and not all(w in seen for w in reason_words):
            missing.append("reason")
        if missing:
            return Decision(
                False,
                f"the user never gave the {', '.join(missing)} for this leave request and no "
                "record you read contains it; ask the user with ask_user (options: []) instead "
                "of guessing",
            )
    return Decision(True)
