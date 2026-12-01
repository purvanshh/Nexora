"""Shared write-path behaviour: failure injection, idempotency keys, audit log.

Every mutating route calls ``begin_write`` before touching data and
``finish_write`` after committing. That keeps chaos semantics identical across
invoices, leave requests, and outbound mail.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from mock_app.store import (
    chaos_mode,
    idempotency_lookup,
    idempotency_store,
    next_write_post,
    record_audit,
)

IDEMPOTENCY_HEADER = "idempotency-key"


@dataclass
class WriteContext:
    path: str
    key: str | None
    ghost: bool = False


def begin_write(request: Request, *, kind: str) -> tuple[WriteContext, JSONResponse | None]:
    """Return (context, early_response). A non-None response short-circuits the route."""
    path = request.url.path
    key = request.headers.get(IDEMPOTENCY_HEADER)
    ctx = WriteContext(path=path, key=key)

    replay = idempotency_lookup(key, path)
    if replay is not None:
        status, body = replay
        return ctx, JSONResponse(
            status_code=status, content=body, headers={"Idempotent-Replayed": "true"}
        )

    mode = chaos_mode()
    if mode == "permanent" and kind == "invoice":
        return ctx, JSONResponse(
            status_code=500,
            content={
                "detail": "Injected permanent failure on every POST",
                "permanent_fail": True,
                "hint": "agent should retry, then escalate to the user",
            },
        )
    if mode in {"first_post", "transient_503", "ghost_commit"}:
        n = next_write_post()
        if mode == "first_post" and n == 1:
            return ctx, JSONResponse(
                status_code=500,
                content={
                    "detail": "Injected chaos failure on first POST",
                    "chaos": True,
                    "hint": "retry the same request",
                },
            )
        if mode == "transient_503" and n <= 2:
            return ctx, JSONResponse(
                status_code=503,
                content={"detail": "Service temporarily unavailable", "chaos": True},
                headers={"Retry-After": "1"},
            )
        if mode == "ghost_commit" and n == 1:
            ctx.ghost = True
    return ctx, None


def finish_write(
    ctx: WriteContext,
    *,
    method: str,
    collection: str,
    record: dict[str, Any],
    status_code: int = 201,
) -> JSONResponse:
    """Audit + remember the idempotent result, then respond (or ghost-fail)."""
    record_audit(method, ctx.path, collection, record)
    idempotency_store(ctx.key, ctx.path, status_code, record)
    if ctx.ghost:
        # The write committed but the client never learns that. Without an
        # idempotency key, a retry creates a duplicate.
        return JSONResponse(
            status_code=500,
            content={"detail": "Upstream timeout after commit", "chaos": True},
        )
    return JSONResponse(status_code=status_code, content=record)
