"""FastAPI entrypoint: web UI + REST for the simulated company.

Tenancy: every request is resolved to a tenant from the ``X-Nexora-Tenant``
header, the ``nexora_tenant`` cookie, or a ``?tenant=`` query param. Requests
without one use the file-backed ``default`` tenant unless ``NEXORA_PUBLIC=1``
(the hosted demo), where only server-created tenants are reachable.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from mock_app.routers import finance, hr, mail
from mock_app.routers.finance import reset_chaos
from mock_app.store import (
    CHAOS_MODES,
    DEFAULT_TENANT,
    TENANT_COOKIE,
    TENANT_HEADER,
    audit_log,
    create_tenant,
    current_tenant,
    delete_tenant,
    get_tenant,
    list_scenarios,
    reset_current_tenant,
    reset_data,
    set_current_tenant,
    snapshot,
)


def _public_mode() -> bool:
    return os.environ.get("NEXORA_PUBLIC", "0").strip() == "1"


app = FastAPI(title="Nexora Mock Company App", version="0.2.0")

static_dir = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


@app.middleware("http")
async def tenant_middleware(request: Request, call_next: Any) -> Response:
    tenant_id = (
        request.headers.get(TENANT_HEADER)
        or request.query_params.get("tenant")
        or request.cookies.get(TENANT_COOKIE)
    )
    path = request.url.path
    exempt = path.endswith("/health") or "/static/" in path or path.endswith("/favicon.ico")
    if not tenant_id:
        if _public_mode() and not exempt:
            return JSONResponse(status_code=403, content={"detail": "Session required"})
        tenant_id = DEFAULT_TENANT
    elif tenant_id == DEFAULT_TENANT and _public_mode():
        # The file-backed shared tenant exists for local CLI/tests only.
        return JSONResponse(status_code=403, content={"detail": "Session required"})
    elif get_tenant(tenant_id) is None:
        return JSONResponse(status_code=404, content={"detail": "Unknown or expired session"})
    token = set_current_tenant(tenant_id)
    try:
        return await call_next(request)
    finally:
        reset_current_tenant(token)


app.include_router(mail.router)
app.include_router(finance.router)
app.include_router(hr.router)


@app.get("/")
async def root() -> dict[str, str]:
    return {
        "service": "nexora-mock-app",
        "health": "/health",
        "mail": "/mail",
        "finance": "/finance",
        "api_mail": "/api/mail",
        "api_invoices": "/api/invoices",
    }


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/favicon.ico")
async def favicon() -> Response:
    """Silence browser favicon noise in access logs."""
    return Response(status_code=204)


@app.post("/api/reset")
async def api_reset() -> dict[str, str]:
    reset_data()
    reset_chaos()
    return {"status": "reset", "tenant": current_tenant().id}


@app.get("/api/_audit")
async def api_audit(since: int = 0) -> list[dict[str, Any]]:
    """Append-only write log for the current tenant (used by the verifier)."""
    return audit_log(since)


# ---------------------------------------------------------------------------
# Tenant admin (local evals only; disabled in public mode)
# ---------------------------------------------------------------------------


class TenantCreate(BaseModel):
    scenario: str | None = None
    chaos: str = "none"


def _require_admin() -> None:
    if _public_mode():
        raise HTTPException(status_code=404, detail="Not found")


@app.get("/api/_tenants/scenarios")
async def api_scenarios() -> dict[str, Any]:
    _require_admin()
    return {"scenarios": list_scenarios(), "chaos_modes": list(CHAOS_MODES)}


@app.post("/api/_tenants")
async def api_create_tenant(payload: TenantCreate) -> dict[str, Any]:
    _require_admin()
    try:
        tenant = create_tenant(scenario=payload.scenario, chaos=payload.chaos)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"tenant": tenant.id, "scenario": tenant.scenario, "chaos": tenant.chaos}


@app.get("/api/_tenants/{tenant_id}/snapshot")
async def api_tenant_snapshot(tenant_id: str) -> dict[str, Any]:
    _require_admin()
    tenant = get_tenant(tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Unknown tenant")
    return snapshot(tenant)


@app.delete("/api/_tenants/{tenant_id}")
async def api_delete_tenant(tenant_id: str) -> dict[str, Any]:
    _require_admin()
    return {"deleted": delete_tenant(tenant_id)}
