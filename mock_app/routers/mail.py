"""Mail inbox routes (HTML + JSON)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from mock_app.store import read_json, write_json
from mock_app.writes import begin_write, finish_write

router = APIRouter()
_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES))


def _emails_sorted() -> list[dict]:
    emails = read_json("emails.json")
    return sorted(emails, key=lambda e: e["timestamp"], reverse=True)


@router.get("/mail", response_class=HTMLResponse)
async def inbox_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "inbox.html",
        {"emails": _emails_sorted()},
    )


@router.get("/mail/{mail_id}", response_class=HTMLResponse)
async def email_page(request: Request, mail_id: str) -> HTMLResponse:
    for email in _emails_sorted():
        if email["id"] == mail_id:
            return templates.TemplateResponse(
                request,
                "email.html",
                {"email": email},
            )
    raise HTTPException(status_code=404, detail="Email not found")


@router.get("/api/mail")
async def list_mail(sender: str | None = None) -> list[dict]:
    emails = _emails_sorted()
    if sender:
        # Exact match (case-insensitive). Substring would collapse "Acme Corp"
        # into the "Acme Corporation" decoy and hide the latest-invoice test.
        sender_l = sender.lower().strip()
        emails = [e for e in emails if str(e.get("sender", "")).lower().strip() == sender_l]
    return emails


class MailSend(BaseModel):
    to: str = Field(min_length=3, description="Recipient email address")
    subject: str = Field(min_length=1)
    body: str = ""


@router.get("/api/mail/sent")
async def list_sent() -> list[dict]:
    return read_json("sent_mail.json")


@router.post("/api/mail/send")
async def send_mail(payload: MailSend, request: Request) -> JSONResponse:
    """Outbound email. Recorded in the sent folder; nothing leaves the sandbox."""
    ctx, early = begin_write(request, kind="mail")
    if early is not None:
        return early
    if "@" not in payload.to:
        raise HTTPException(status_code=400, detail="Recipient must be an email address")
    record = {
        "id": f"sent-{uuid.uuid4().hex[:8]}",
        "to": payload.to.strip(),
        "subject": payload.subject,
        "body": payload.body,
        "sent_at": datetime.now(UTC).isoformat(),
    }
    items = read_json("sent_mail.json")
    items.append(record)
    write_json("sent_mail.json", items)
    return finish_write(ctx, method="POST", collection="sent_mail", record=record)


@router.get("/api/mail/{mail_id}")
async def get_mail(mail_id: str) -> dict:
    for email in _emails_sorted():
        if email["id"] == mail_id:
            return email
    raise HTTPException(status_code=404, detail="Email not found")
