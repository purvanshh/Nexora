"""HTTP tool for the mock company REST API."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from agent.models import Observation
from agent.tools.base import Tool
from agent.tools.urls import confine


class APIArgs(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    # Required on purpose: a silent GET default once turned an intended POST
    # (body present, method omitted) into a no-op the agent reported as saved.
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = Field(
        description="HTTP method. Always set it explicitly."
    )
    path: str = Field(description="Path under MOCK_APP_URL, e.g. /api/mail")
    json_body: dict[str, Any] | None = Field(
        default=None,
        alias="json",
        description="JSON request body for POST/PUT/PATCH",
    )
    params: dict[str, Any] | None = None


class APITool(Tool):
    name = "api"
    description = (
        "Call the mock company REST API (mail, finance, HR). "
        "Prefer this for structured data; use browser for UI confirmation."
    )
    args_schema = APIArgs

    def __init__(
        self,
        base_url: str,
        *,
        headers: dict[str, str] | None = None,
        idempotency_scope: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = dict(headers or {})
        # When set, mutating calls carry a deterministic Idempotency-Key derived
        # from (scope, method, path, body): identical retries within a run are
        # deduplicated server-side even if the first attempt committed then 500'd.
        self.idempotency_scope = idempotency_scope

    def resolve_url(self, path: str) -> str:
        """Confine requests to the mock app origin and path (no SSRF, no `..` escapes)."""
        try:
            return confine(self.base_url, path)
        except ValueError as exc:
            raise ValueError(str(exc).replace("company app", "company API")) from exc

    def idempotency_key(self, args: APIArgs) -> str | None:
        if self.idempotency_scope is None or args.method in {"GET", "DELETE"}:
            return None
        canonical = json.dumps(
            {
                "scope": self.idempotency_scope,
                "method": args.method,
                "path": args.path,
                "body": args.json_body,
            },
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(canonical.encode()).hexdigest()[:32]

    async def run(self, args: BaseModel) -> Observation:
        assert isinstance(args, APIArgs)
        started = time.perf_counter()
        try:
            url = self.resolve_url(args.path)
            headers = dict(self.headers)
            key = self.idempotency_key(args)
            if key:
                headers["Idempotency-Key"] = key
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                resp = await client.request(
                    args.method,
                    url,
                    json=args.json_body,
                    params=args.params,
                    headers=headers,
                )
            try:
                body: Any = resp.json()
            except Exception:
                body = {"text": resp.text}

            ok = 200 <= resp.status_code < 300
            error: str | None = None
            if not ok:
                # Surface validation detail so the planner can fix 4xx payloads
                # instead of blindly retrying the same body.
                detail = body.get("detail") if isinstance(body, dict) else body
                error = f"HTTP {resp.status_code}"
                if detail is not None:
                    error = f"{error}: {detail}"
            # Prefer durable record snapshots over bare localhost URLs in evidence.
            evidence: list[str] = [url]
            if ok and isinstance(body, dict):
                keys = [
                    k
                    for k in (
                        "invoice_id",
                        "id",
                        "sender",
                        "amount",
                        "due_date",
                        "net_pay",
                        "employee_id",
                        "start_date",
                        "end_date",
                        "reason",
                        "status",
                    )
                    if k in body
                ]
                if keys:
                    slim = {k: body[k] for k in keys}
                    evidence.append(f"record:{slim}")
            return Observation(
                ok=ok,
                data={
                    "status_code": resp.status_code,
                    "body": body,
                    "url": url,
                    "method": args.method,
                    "retryable": 500 <= resp.status_code < 600,
                    "retry_after": resp.headers.get("retry-after"),
                    "idempotent_replay": resp.headers.get("idempotent-replayed") == "true",
                },
                error=error,
                duration_ms=int((time.perf_counter() - started) * 1000),
                evidence=evidence,
            )
        except Exception as exc:  # noqa: BLE001
            return Observation(
                ok=False,
                error=str(exc),
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
