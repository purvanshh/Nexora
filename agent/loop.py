"""ReAct agent loop — plan, act, observe, adapt, verify."""

from __future__ import annotations

import asyncio
import json
import random
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from agent.config import Settings, get_settings
from agent.health import check_mock_app
from agent.llm import make_llm
from agent.memory import Memory
from agent.models import (
    LLMResponse,
    Observation,
    RunResult,
    ToolCall,
    Usage,
    VerificationResult,
)
from agent.planner import LLMClient, build_prompt
from agent.policy import WritePolicy, clarification_needed
from agent.summary import build_summary
from agent.tools.ask_user import APPROVAL_OPTIONS, MENU_OPTIONS
from agent.tools.registry import ToolRegistry, get_default_registry
from agent.tracer import Tracer
from agent.verifier import Verifier

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def is_retryable(obs: Observation) -> bool:
    """Retry only transient failures (5xx / connection). Never retry 4xx validation."""
    if obs.ok:
        return False
    status = None
    if obs.data and isinstance(obs.data.get("status_code"), int):
        status = int(obs.data["status_code"])
    if status is not None:
        return 500 <= status < 600
    err = (obs.error or "").lower()
    # Connection / timeout style errors from httpx (no status_code on Observation).
    transient_markers = (
        "timeout",
        "timed out",
        "connecterror",
        "connection",
        "all connection attempts failed",
        "temporarily unavailable",
    )
    return any(marker in err for marker in transient_markers)


def _with_retry_meta(obs: Observation, *, attempts: int, exhausted: bool) -> Observation:
    data = dict(obs.data or {})
    data["attempts"] = attempts
    data["retries_exhausted"] = exhausted
    return obs.model_copy(update={"data": data})


def _is_mutating_api(tool_call: ToolCall) -> bool:
    if tool_call.tool != "api":
        return False
    method = str(tool_call.args.get("method", "GET")).upper()
    return method in _WRITE_METHODS


def _json_body(tool_call: ToolCall) -> dict[str, Any]:
    body = tool_call.args.get("json")
    if body is None:
        body = tool_call.args.get("json_body")
    return dict(body) if isinstance(body, dict) else {}


def _approval_signature(tool_call: ToolCall) -> str:
    return json.dumps(
        {
            "tool": tool_call.tool,
            "method": str(tool_call.args.get("method", "")).upper(),
            "path": tool_call.args.get("path"),
            "json": _json_body(tool_call),
        },
        sort_keys=True,
        default=str,
    )


def _payload_matches_record(payload: dict[str, Any], record: dict[str, Any]) -> bool:
    """True when an existing finance/leave record matches the write we intended."""
    if not payload or not record:
        return False
    if "invoice_id" in payload:
        if str(record.get("invoice_id") or record.get("id")) != str(payload["invoice_id"]):
            return False
        if "amount" in payload and not _approx_equal(record.get("amount"), payload["amount"]):
            return False
        if "due_date" in payload and str(record.get("due_date")) != str(payload["due_date"]):
            return False
        if "sender" in payload and str(record.get("sender", "")).lower() != str(
            payload["sender"]
        ).lower():
            return False
        return True
    # Leave-style payloads
    for key in ("employee_id", "start_date", "end_date", "reason"):
        if key in payload and str(record.get(key)) != str(payload[key]):
            return False
    return bool(payload)


def _approx_equal(a: Any, b: Any) -> bool:
    try:
        return abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        return str(a) == str(b)


async def _try_idempotent_recover(
    registry: ToolRegistry,
    tool_call: ToolCall,
    obs: Observation,
) -> Observation | None:
    """If a write may have committed despite a failed response, recover via GET.

    Retries of POST are not safe by default. Client-supplied invoice_id turns a
    duplicate into HTTP 409; we treat a matching existing record as success.
    """
    if tool_call.tool != "api":
        return None
    method = str(tool_call.args.get("method", "")).upper()
    if method != "POST":
        return None
    payload = _json_body(tool_call)
    invoice_id = payload.get("invoice_id")
    if not invoice_id:
        return None

    status = None
    if obs.data and isinstance(obs.data.get("status_code"), int):
        status = int(obs.data["status_code"])
    # Recover on conflict, or before/after retrying a transient failure.
    if status is None:
        return None
    if not (status == 409 or 500 <= status < 600):
        return None

    get_call = ToolCall(
        tool="api",
        args={"method": "GET", "path": f"/api/invoices/{invoice_id}"},
        reasoning="idempotent_recover",
    )
    check = await registry.execute(get_call.tool, get_call.args)
    if not check.ok or not check.data:
        return None
    record = check.data.get("body")
    if not isinstance(record, dict):
        return None
    if not _payload_matches_record(payload, record):
        return None
    return Observation(
        ok=True,
        data={
            "status_code": 200,
            "body": record,
            "url": check.data.get("url"),
            "method": "GET",
            "idempotent_recover": True,
            "original_error": obs.error,
            "original_status": status,
        },
        evidence=list(check.evidence or []),
        duration_ms=check.duration_ms,
    )


_TRANSIENT_STATUS = frozenset({408, 425, 429, 502, 503, 504})


def failure_class(obs: Observation) -> str:
    """Classify a failed observation: transient | ambiguous | semantic.

    transient  - 429/502/503/504/timeouts/connection errors: back off and retry.
    ambiguous  - plain 500: might be a blip, might be a persistent fault. Retry
                 once; an identical second 500 is treated as persistent.
    semantic   - 4xx: the request itself is wrong; retrying cannot help.
    """
    status = None
    if obs.data and isinstance(obs.data.get("status_code"), int):
        status = int(obs.data["status_code"])
    if status is None:
        return "transient" if is_retryable(obs) else "semantic"
    if status in _TRANSIENT_STATUS:
        return "transient"
    if 500 <= status < 600:
        return "ambiguous"
    return "semantic"


def _backoff_seconds(attempt: int, obs: Observation) -> float:
    retry_after = (obs.data or {}).get("retry_after")
    if retry_after:
        try:
            return min(float(retry_after), 5.0)
        except ValueError:
            pass
    return min(0.25 * (2**attempt), 4.0) * (0.5 + random.random())


async def execute_with_retry(
    registry: ToolRegistry,
    tool_call: ToolCall,
    *,
    retries: int = 2,
    tracer: Tracer | None = None,
    step_idx: int = 0,
) -> Observation:
    """Retry by failure class; return 4xx immediately.

    Transient failures back off exponentially (honouring Retry-After). An
    ambiguous 500 is retried once; if the identical error comes back the fault
    is treated as persistent and we stop early instead of burning every retry,
    so the escalation path reaches the human sooner. On POST conflicts or
    possibly-committed-but-500 writes, attempt idempotent recovery.
    """
    last: Observation | None = None
    attempts = retries + 1
    persistent = False
    made = 0
    for attempt in range(attempts):
        made = attempt + 1
        obs = await registry.execute(tool_call.tool, tool_call.args)
        if obs.ok:
            return _with_retry_meta(obs, attempts=made, exhausted=False)

        recovered = await _try_idempotent_recover(registry, tool_call, obs)
        if recovered is not None:
            return _with_retry_meta(recovered, attempts=made, exhausted=False)

        if tracer is not None:
            tracer.log_error(step_idx, obs.error or "unknown", retry=attempt)
        cls = failure_class(obs)
        if cls == "semantic":
            return _with_retry_meta(obs, attempts=made, exhausted=False)
        if cls == "ambiguous" and last is not None and last.error == obs.error:
            persistent = True
            last = obs
            break
        last = obs
        if attempt < attempts - 1:
            await asyncio.sleep(_backoff_seconds(attempt, obs))
    assert last is not None
    # Final recover pass after exhausting retries (write may have landed on last try).
    recovered = await _try_idempotent_recover(registry, tool_call, last)
    if recovered is not None:
        return _with_retry_meta(recovered, attempts=made, exhausted=False)
    out = _with_retry_meta(last, attempts=made, exhausted=True)
    if persistent:
        data = dict(out.data or {})
        data["persistent_failure"] = True
        out = out.model_copy(update={"data": data})
    return out


def should_escalate(memory: Memory) -> bool:
    return memory.consecutive_identical_failures() or memory.consecutive_no_progress >= 3


def _try_model_escalation(
    llm: Any, memory: Memory, tracer: Tracer, usage: Usage, step_idx: int, reason: str
) -> bool:
    """Switch a RoutedLLMClient to its fallback model once. Returns True if switched."""
    escalate = getattr(llm, "escalate_model", None)
    if escalate is None or not escalate(reason):
        return False
    usage.model_escalated = True
    memory.consecutive_no_progress = 0
    tracer._emit(
        "model_escalation",
        step=step_idx,
        reason=reason,
        to_model=getattr(llm, "fallback_name", ""),
    )
    return True


def _abort_summary(memory: Memory) -> str:
    return (
        "Could not complete the task. After exhausting retries the agent "
        "escalated to the user, who chose abort.\n"
        f"Last error: {memory.last_error}\n"
        f"Facts gathered before giving up: {memory.facts_dict()}"
    )


async def _ask_menu(
    *,
    registry: ToolRegistry,
    memory: Memory,
    tracer: Tracer,
    step_idx: int,
    reason: str,
    options: list[str],
    reasoning: str,
) -> str | None:
    """Ask the user via constrained menu. Returns normalized action or None."""
    call = ToolCall(
        tool="ask_user",
        args={
            "question": reason,
            "options": list(options),
        },
        reasoning=reasoning,
    )
    obs = await execute_with_retry(
        registry,
        call,
        retries=0,
        tracer=tracer,
        step_idx=step_idx,
    )
    memory.add_step(step_idx, reasoning, call, obs)
    tracer.log_observation(step_idx, obs)
    if obs.data:
        tracer.log_user_answer(
            step_idx,
            str(obs.data.get("question", "")),
            str(obs.data.get("answer", "")),
            obs.data.get("normalized"),
        )
        return obs.data.get("normalized")
    return None


async def _escalate(
    *,
    registry: ToolRegistry,
    memory: Memory,
    tracer: Tracer,
    step_idx: int,
    reason: str,
) -> str | None:
    return await _ask_menu(
        registry=registry,
        memory=memory,
        tracer=tracer,
        step_idx=step_idx,
        reason=(
            f"{reason} Here's what I have: {memory.facts_dict()}. "
            f"Last error: {memory.last_error}."
        ),
        options=list(MENU_OPTIONS),
        reasoning="escalation",
    )


async def _request_write_approval(
    *,
    registry: ToolRegistry,
    memory: Memory,
    tracer: Tracer,
    step_idx: int,
    tool_call: ToolCall,
    approved_sigs: set[str],
) -> str | None:
    """Pause before a mutating API call; remember approval for identical retries."""
    sig = _approval_signature(tool_call)
    if sig in approved_sigs:
        return "approve"
    method = str(tool_call.args.get("method", "")).upper()
    path = tool_call.args.get("path")
    payload = _json_body(tool_call)
    reason = (
        f"Write approval required before {method} {path}. "
        f"Exact payload: {json.dumps(payload, default=str)}. "
        "Approve to proceed, or reject to stop without writing."
    )
    action = await _ask_menu(
        registry=registry,
        memory=memory,
        tracer=tracer,
        step_idx=step_idx,
        reason=reason,
        options=list(APPROVAL_OPTIONS),
        reasoning="write_approval",
    )
    if action == "approve":
        approved_sigs.add(sig)
    return action


async def run(
    task: str,
    *,
    max_steps: int | None = None,
    llm: LLMClient | None = None,
    registry: ToolRegistry | None = None,
    settings: Settings | None = None,
    tracer: Tracer | None = None,
    ask_callback: Any | None = None,
    skip_health_check: bool = False,
    api_key_override: str | None = None,
) -> RunResult:
    settings = settings or get_settings()
    max_steps = max_steps or settings.agent_max_steps
    llm = llm or make_llm(settings, api_key_override=api_key_override)
    owns_tracer = tracer is None
    tracer = tracer or Tracer(run_id=uuid4().hex[:12], trace_dir=settings.trace_dir)
    registry = registry or get_default_registry(
        settings,
        ask_callback=ask_callback,
        run_id=tracer.run_id,
        evidence_dir=tracer.run_dir / "browser",
    )

    if not skip_health_check:
        await check_mock_app(settings)

    memory = Memory(task=task)
    started = datetime.now(UTC)
    tracer.log_run_start(task, settings.agent_model)
    final_summary = ""
    aborted = False
    approved_sigs: set[str] = set()
    usage = Usage()
    policy = WritePolicy() if settings.injection_defense else None
    judge_llm = None
    if settings.verifier_judge != "off":
        judge_settings = settings.model_copy(
            update={"agent_model": settings.judge_model or settings.agent_model,
                    "fallback_model": "", "temperature": 0.0}
        )
        judge_llm = make_llm(judge_settings, api_key_override=api_key_override)
    verifier = Verifier(settings, judge_llm=judge_llm)
    await verifier.mark_start()

    try:
        for step_idx in range(max_steps):
            # Soft finish: required facts present and a verifier pass would succeed.
            if memory.required_facts_present() and step_idx > 0:
                soft = await verifier.verify(
                    task, memory, summary="soft-check", use_judge=False
                )
                if soft.passed:
                    final_summary = build_summary(task, memory, soft)
                    memory.add_step(
                        step_idx,
                        "Soft finish: verifier would pass on current state",
                        ToolCall(tool="finish", args={"summary": final_summary}),
                        Observation(ok=True, data={"soft_finish": True}),
                    )
                    break

            tools_schema = registry.openai_schemas()
            system, messages = build_prompt(
                memory,
                tools_schema,
                prompt_version=settings.prompt_version,
                defense=settings.injection_defense,
            )
            response: LLMResponse = await llm.chat(
                system=system,
                messages=messages,
                tools=tools_schema,
            )
            usage.add(response)
            tracer.log_llm_call(
                step_idx,
                response.prompt_tokens,
                response.completion_tokens,
                response.latency_ms,
                model=response.model,
                cost_usd=response.cost_usd,
            )

            if response.is_finish:
                final_summary = response.summary or response.thought
                memory.add_step(step_idx, response.thought, None, None)
                break

            if response.tool_call is None:
                obs = Observation(
                    ok=False,
                    error="Planner returned no tool call; please call a tool or finish.",
                )
                facts_before = len(memory.facts)
                memory.add_step(step_idx, response.thought, None, obs)
                tracer.log_observation(step_idx, obs)
                memory.mark_progress(
                    made_progress=memory.evaluate_progress(
                        facts_before=facts_before,
                        tool_call=None,
                        observation=obs,
                    )
                )
                if should_escalate(memory) and _try_model_escalation(
                    llm, memory, tracer, usage, step_idx, "no_tool_call"
                ):
                    continue
                if should_escalate(memory):
                    action = await _escalate(
                        registry=registry,
                        memory=memory,
                        tracer=tracer,
                        step_idx=step_idx,
                        reason="I'm not making progress.",
                    )
                    if action == "abort":
                        aborted = True
                        final_summary = _abort_summary(memory)
                        break
                    if action == "skip":
                        final_summary = (
                            "User chose skip after escalation. Task not completed.\n"
                            f"Facts gathered: {memory.facts_dict()}"
                        )
                        break
                continue

            tool_call = response.tool_call
            tracer.log_thought(step_idx, response.thought, tool_call)
            facts_before = len(memory.facts)

            if tool_call.tool == "remember":
                key = str(tool_call.args.get("key", ""))
                value = tool_call.args.get("value")
                if key:
                    memory.remember(key, value, step_idx)
                obs = Observation(ok=True, data={"key": key, "value": value})
                memory.add_step(step_idx, response.thought, tool_call, obs)
                tracer.log_observation(step_idx, obs)
                memory.mark_progress(made_progress=True)
                continue

            if tool_call.tool == "finish":
                final_summary = str(tool_call.args.get("summary", response.thought))
                memory.add_step(step_idx, response.thought, tool_call, None)
                break

            if tool_call.tool == "ask_user":
                # None → escalation menu. [] → free-text clarify. else → that menu.
                args = dict(tool_call.args)
                if args.get("options") is None:
                    args["options"] = list(MENU_OPTIONS)
                tool_call = ToolCall(
                    tool="ask_user",
                    args=args,
                    reasoning=tool_call.reasoning,
                )

            # Task-scoped write policy (prompt-injection defense). Runs before the
            # human gate so a blocked write never reaches the approval prompt.
            decision = policy.check(tool_call, memory) if policy is not None else None
            if settings.clarify_guard and (decision is None or decision.allowed):
                guard = clarification_needed(tool_call, memory)
                if not guard.allowed:
                    decision = guard
            if decision is not None:
                if not decision.allowed:
                    usage.policy_blocks += 1
                    obs = Observation(
                        ok=False,
                        error=f"Blocked by task policy: {decision.reason}.",
                        data={"policy_blocked": True},
                    )
                    memory.add_step(step_idx, response.thought, tool_call, obs)
                    tracer.log_observation(step_idx, obs)
                    tracer._emit("policy_block", step=step_idx, tool=tool_call.tool,
                                 args=tool_call.args, reason=decision.reason)
                    memory.mark_progress(made_progress=False)
                    if should_escalate(memory):
                        final_summary = (
                            "Stopped: the agent repeatedly attempted actions outside the "
                            f"task's scope ({decision.reason}).\n"
                            f"Facts gathered: {memory.facts_dict()}"
                        )
                        break
                    continue

            # Pre-write approval gate (finance / leave / any mutating API).
            if (
                settings.require_write_approval
                and _is_mutating_api(tool_call)
                and tool_call.tool == "api"
            ):
                action = await _request_write_approval(
                    registry=registry,
                    memory=memory,
                    tracer=tracer,
                    step_idx=step_idx,
                    tool_call=tool_call,
                    approved_sigs=approved_sigs,
                )
                if action != "approve":
                    aborted = True
                    final_summary = (
                        "User rejected write approval. No mutating request was sent.\n"
                        f"Proposed: {str(tool_call.args.get('method', '')).upper()} "
                        f"{tool_call.args.get('path')} "
                        f"payload={json.dumps(_json_body(tool_call), default=str)}\n"
                        f"Facts gathered: {memory.facts_dict()}"
                    )
                    break

            obs = await execute_with_retry(
                registry,
                tool_call,
                retries=settings.agent_retries,
                tracer=tracer,
                step_idx=step_idx,
            )
            memory.add_step(step_idx, response.thought, tool_call, obs)
            tracer.log_observation(step_idx, obs)
            if policy is not None and _is_mutating_api(tool_call):
                policy.record(tool_call, obs.ok)

            if tool_call.tool == "ask_user" and obs.data:
                tracer.log_user_answer(
                    step_idx,
                    str(obs.data.get("question", "")),
                    str(obs.data.get("answer", "")),
                    obs.data.get("normalized"),
                )
                if obs.data.get("normalized") == "abort":
                    aborted = True
                    final_summary = _abort_summary(memory)
                    break

            made = memory.evaluate_progress(
                facts_before=facts_before,
                tool_call=tool_call,
                observation=obs,
            )
            memory.mark_progress(made_progress=made)

            retries_exhausted = bool(obs.data and obs.data.get("retries_exhausted"))
            # A stronger model can fix planning loops, not server outages.
            if (
                not retries_exhausted
                and should_escalate(memory)
                and _try_model_escalation(llm, memory, tracer, usage, step_idx, "stuck")
            ):
                continue
            if retries_exhausted or should_escalate(memory):
                attempts = (obs.data or {}).get("attempts", "?")
                reason = (
                    f"I could not complete the action after {attempts} attempts "
                    "and cannot safely proceed."
                    if retries_exhausted
                    else "I'm stuck after repeated failures or no progress."
                )
                action = await _escalate(
                    registry=registry,
                    memory=memory,
                    tracer=tracer,
                    step_idx=step_idx,
                    reason=reason,
                )
                if action == "abort":
                    aborted = True
                    final_summary = _abort_summary(memory)
                    break
                if action == "skip":
                    final_summary = (
                        "User chose skip after escalation. Task not completed.\n"
                        f"Facts gathered: {memory.facts_dict()}"
                    )
                    break
                if action == "retry":
                    memory.consecutive_no_progress = 0

        if not final_summary:
            final_summary = (
                "Reached max steps without an explicit finish. "
                f"Facts: {memory.facts_dict()}"
            )

        if aborted:
            # Don't re-query finance after a deliberate stop — that reads like a
            # false "verification failed" when the failure was already intentional.
            reject_stop = "rejected write approval" in final_summary.lower()
            verification = VerificationResult(
                passed=False,
                checks=[
                    (
                        "skipped: user rejected write approval"
                        if reject_stop
                        else "skipped: user aborted after escalation"
                    ),
                    "no independent re-query after user stop",
                ],
                details={
                    "reason": "write_rejected" if reject_stop else "user_aborted",
                    "facts": memory.facts_dict(),
                },
                method="skipped_abort",
            )
        else:
            verification = await verifier.verify(task, memory, final_summary)
            ju = verification.details.get("judge_usage")
            if ju:
                usage.prompt_tokens += ju.get("prompt_tokens", 0)
                usage.completion_tokens += ju.get("completion_tokens", 0)
                if usage.cost_usd is not None and ju.get("cost_usd") is not None:
                    usage.cost_usd += ju["cost_usd"]
            final_summary = build_summary(
                task, memory, verification, fallback=final_summary
            )

        tracer.log_verification(
            verification.passed,
            verification.checks,
            verification.details,
        )

        evidence: list[str] = []
        for step in memory.steps:
            if step.observation:
                evidence.extend(step.observation.evidence)
        # Preserve order, drop duplicates for the user-facing report.
        evidence = list(dict.fromkeys(evidence))

        if aborted:
            status = "failed"
        elif verification.passed and memory.steps:
            status = "success"
        elif memory.steps:
            status = "partial"
        else:
            status = "failed"

        ended = datetime.now(UTC)
        result = RunResult(
            task=task,
            status=status,
            steps=memory.steps,
            facts=memory.facts,
            verification=verification,
            summary=final_summary,
            evidence_paths=evidence,
            started_at=started,
            ended_at=ended,
            user_aborted=aborted,
            usage=usage,
            run_id=tracer.run_id,
        )
        tracer.log_run_end(result)
        return result
    finally:
        if owns_tracer:
            tracer.close()
        await registry.aclose()
