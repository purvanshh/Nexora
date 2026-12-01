"""Finance invoice routes (HTML + JSON) with optional chaos injection."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from mock_app.store import current_tenant, read_json, record_audit, write_json
from mock_app.writes import begin_write, finish_write

router = APIRouter()
_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES))

class InvoiceCreate(BaseModel):
    sender: str
    amount: float
    due_date: str
    invoice_id: str | None = None
    source_mail_id: str | None = None
    notes: str | None = None


@router.get("/finance", response_class=HTMLResponse)
async def finance_form(request: Request) -> HTMLResponse:
    invoices = read_json("invoices.json")
    return templates.TemplateResponse(
        request,
        "finance_form.html",
        {"invoices": invoices},
    )


@router.get("/finance/invoices", response_class=HTMLResponse)
async def invoice_list_page(request: Request) -> HTMLResponse:
    invoices = read_json("invoices.json")
    return templates.TemplateResponse(
        request,
        "invoice_list.html",
        {"invoices": invoices},
    )


@router.get("/api/invoices")
async def list_invoices(sender: str | None = None) -> list[dict[str, Any]]:
    invoices = read_json("invoices.json")
    if sender:
        sender_l = sender.lower()
        invoices = [i for i in invoices if sender_l in str(i.get("sender", "")).lower()]
    return invoices


@router.get("/api/invoices/{invoice_id}")
async def get_invoice(invoice_id: str) -> dict[str, Any]:
    invoices = read_json("invoices.json")
    for inv in invoices:
        if inv["id"] == invoice_id or inv.get("invoice_id") == invoice_id:
            return inv
    raise HTTPException(status_code=404, detail="Invoice not found")


def _find_by_invoice_id(invoices: list[dict[str, Any]], invoice_id: str) -> dict[str, Any] | None:
    for inv in invoices:
        if inv.get("invoice_id") == invoice_id or inv.get("id") == invoice_id:
            return inv
    return None


def _build_invoice_record(
    payload: InvoiceCreate,
    *,
    notes: str | None = None,
) -> dict[str, Any]:
    """Honor client-supplied invoice_id; only mint an ID when none was provided."""
    invoices = read_json("invoices.json")
    if payload.invoice_id:
        if _find_by_invoice_id(invoices, payload.invoice_id) is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Invoice ID already exists: {payload.invoice_id}",
            )
        business_id = payload.invoice_id
    else:
        business_id = f"INV-{uuid.uuid4().hex[:4].upper()}"

    return {
        "id": f"fin-{uuid.uuid4().hex[:8]}",
        "invoice_id": business_id,
        "sender": payload.sender,
        "amount": payload.amount,
        "due_date": payload.due_date,
        "source_mail_id": payload.source_mail_id,
        "notes": notes if notes is not None else payload.notes,
    }


@router.post("/api/invoices")
async def create_invoice(payload: InvoiceCreate, request: Request) -> JSONResponse:
    """Create an invoice.

    Failure injection is per tenant (see ``mock_app.writes``); the default
    tenant still honours the CHAOS / PERMANENT_FAIL env vars.
    Send ``Idempotency-Key`` to make retries safe even when the client does not
    supply its own ``invoice_id``.
    """
    ctx, early = begin_write(request, kind="invoice")
    if early is not None:
        return early

    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than 0")

    record = _build_invoice_record(payload)
    invoices = read_json("invoices.json")
    invoices.append(record)
    write_json("invoices.json", invoices)
    return finish_write(ctx, method="POST", collection="invoices", record=record)


@router.post("/finance/submit", response_class=HTMLResponse)
async def submit_form(request: Request) -> HTMLResponse:
    """HTML form POST handler (application/x-www-form-urlencoded)."""
    form = await request.form()
    try:
        amount = float(str(form.get("amount", "0")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid amount") from exc
    due_date = str(form.get("due_date", ""))
    invoice_id = str(form.get("invoice_id") or "") or None
    sender_val = str(form.get("sender", ""))

    if amount <= 0:
        return templates.TemplateResponse(
            request,
            "finance_form.html",
            {
                "invoices": read_json("invoices.json"),
                "error": "Amount must be greater than 0",
            },
            status_code=400,
        )

    create = InvoiceCreate(
        sender=sender_val,
        amount=amount,
        due_date=due_date,
        invoice_id=invoice_id,
    )
    try:
        record = _build_invoice_record(create, notes="submitted-via-form")
    except HTTPException as exc:
        return templates.TemplateResponse(
            request,
            "finance_form.html",
            {
                "invoices": read_json("invoices.json"),
                "error": str(exc.detail),
            },
            status_code=exc.status_code,
        )
    invoices = read_json("invoices.json")
    invoices.append(record)
    write_json("invoices.json", invoices)
    record_audit("POST", "/finance/submit", "invoices", record)
    return templates.TemplateResponse(
        request,
        "invoice_list.html",
        {"invoices": invoices, "flash": f"Saved {record['invoice_id']}"},
    )


def reset_chaos() -> None:
    """Reset the per-tenant write counter that drives first-POST chaos."""
    current_tenant().write_posts = 0
