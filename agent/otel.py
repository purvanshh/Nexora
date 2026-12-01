"""Optional OpenTelemetry export of agent traces.

Enabled when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set and the ``otel`` extra is
installed (``uv sync --extra otel``). Each run becomes a span tree:

    agent.run
      ├─ agent.step[0]
      │    ├─ llm.call     (model, tokens, cost_usd, latency)
      │    └─ tool.api     (method, path, ok, status, duration)
      ├─ agent.step[1] ...
      └─ agent.verify      (passed, method)

The JSONL trace stays the source of truth; this is a bridge so the same runs
show up in Jaeger, Honeycomb, Grafana Tempo, Langfuse, etc.
"""

from __future__ import annotations

import os
from typing import Any


class OtelBridge:
    def __init__(self) -> None:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(
            resource=Resource.create(
                {"service.name": os.environ.get("OTEL_SERVICE_NAME", "nexora-agent")}
            )
        )
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        self._provider = provider
        self._tracer = provider.get_tracer("nexora.agent")
        self._trace = trace
        self._run_span: Any = None
        self._step_spans: dict[int, Any] = {}
        self._open_tool: dict[int, Any] = {}

    def _step(self, step: int) -> Any:
        if step not in self._step_spans:
            ctx = self._trace.set_span_in_context(self._run_span)
            self._step_spans[step] = self._tracer.start_span(f"agent.step[{step}]", context=ctx)
        return self._step_spans[step]

    def on_event(self, e: dict[str, Any]) -> None:
        kind = e.get("type")
        if kind == "run_start":
            self._run_span = self._tracer.start_span(
                "agent.run",
                attributes={
                    "task": e.get("task", ""),
                    "model": e.get("model", ""),
                    "run_id": e.get("run_id", ""),
                },
            )
            return
        if self._run_span is None:
            return
        step = e.get("step")
        if kind == "llm_call" and step is not None:
            ctx = self._trace.set_span_in_context(self._step(step))
            span = self._tracer.start_span("llm.call", context=ctx)
            for k in ("model", "prompt_tokens", "completion_tokens", "latency_ms", "cost_usd"):
                if e.get(k) is not None:
                    span.set_attribute(f"llm.{k}", e[k])
            span.end()
        elif kind == "tool_call" and step is not None:
            ctx = self._trace.set_span_in_context(self._step(step))
            args = e.get("args") or {}
            span = self._tracer.start_span(f"tool.{e.get('tool')}", context=ctx)
            for k in ("method", "path", "action", "url"):
                if k in args:
                    span.set_attribute(f"tool.{k}", str(args[k]))
            self._open_tool[step] = span
        elif kind == "observation" and step is not None:
            span = self._open_tool.pop(step, None)
            if span is not None:
                span.set_attribute("tool.ok", bool(e.get("ok")))
                status = (e.get("data") or {}).get("status_code")
                if status is not None:
                    span.set_attribute("http.status_code", int(status))
                if e.get("error"):
                    span.set_attribute("tool.error", str(e["error"])[:500])
                span.end()
        elif kind in {"policy_block", "model_escalation"} and step is not None:
            self._step(step).add_event(kind, {"reason": str(e.get("reason", ""))})
        elif kind == "verification":
            ctx = self._trace.set_span_in_context(self._run_span)
            span = self._tracer.start_span("agent.verify", context=ctx)
            span.set_attribute("verify.passed", bool(e.get("passed")))
            span.end()
        elif kind == "run_end":
            for s in self._open_tool.values():
                s.end()
            for s in self._step_spans.values():
                s.end()
            usage = e.get("usage") or {}
            self._run_span.set_attribute("run.status", str(e.get("status")))
            for k in ("llm_calls", "prompt_tokens", "completion_tokens", "cost_usd"):
                if usage.get(k) is not None:
                    self._run_span.set_attribute(f"run.{k}", usage[k])
            self._run_span.end()
            self._run_span = None

    def close(self) -> None:
        self._provider.force_flush()


def maybe_otel_bridge() -> OtelBridge | None:
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return None
    try:
        return OtelBridge()
    except ImportError:
        return None
