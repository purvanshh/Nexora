"""Tenant isolation, per-tenant chaos, idempotency keys, and the audit log."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from mock_app.main import app

LEAVE = {"employee_id": 42, "start_date": "2025-06-01", "end_date": "2025-06-02", "reason": "x"}


async def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _tenant(client: AsyncClient, **body: str) -> dict[str, str]:
    resp = await client.post("/api/_tenants", json=body)
    assert resp.status_code == 200, resp.text
    return {"X-Nexora-Tenant": resp.json()["tenant"]}


@pytest.mark.asyncio
async def test_tenants_are_isolated() -> None:
    async with await _client() as client:
        a = await _tenant(client)
        b = await _tenant(client)
        r = await client.post("/api/leave", json=LEAVE, headers=a)
        assert r.status_code == 200
        a_leave = (await client.get("/api/leave?employee_id=42", headers=a)).json()
        b_leave = (await client.get("/api/leave?employee_id=42", headers=b)).json()
        assert len(a_leave) == 1
        assert b_leave == []


@pytest.mark.asyncio
async def test_unknown_tenant_is_rejected() -> None:
    async with await _client() as client:
        r = await client.get("/api/mail", headers={"X-Nexora-Tenant": "t_nope"})
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_ghost_commit_duplicates_without_key_but_not_with_key() -> None:
    async with await _client() as client:
        # Without an idempotency key the retry creates a duplicate.
        t = await _tenant(client, chaos="ghost_commit")
        first = await client.post("/api/leave", json=LEAVE, headers=t)
        assert first.status_code == 500
        second = await client.post("/api/leave", json=LEAVE, headers=t)
        assert second.status_code == 200
        assert len((await client.get("/api/leave?employee_id=42", headers=t)).json()) == 2

        # With a key the retry replays the committed result.
        t2 = await _tenant(client, chaos="ghost_commit")
        h = {**t2, "Idempotency-Key": "k1"}
        assert (await client.post("/api/leave", json=LEAVE, headers=h)).status_code == 500
        replay = await client.post("/api/leave", json=LEAVE, headers=h)
        assert replay.status_code == 200
        assert replay.headers.get("idempotent-replayed") == "true"
        assert len((await client.get("/api/leave?employee_id=42", headers=t2)).json()) == 1


@pytest.mark.asyncio
async def test_transient_503_then_success() -> None:
    async with await _client() as client:
        t = await _tenant(client, chaos="transient_503")
        body = {"to": "jordan.lee@example.com", "subject": "hi", "body": "x"}
        codes = [
            (await client.post("/api/mail/send", json=body, headers=t)).status_code
            for _ in range(3)
        ]
        assert codes == [503, 503, 201]


@pytest.mark.asyncio
async def test_scenario_overlay_and_audit_log() -> None:
    async with await _client() as client:
        t = await _tenant(client, scenario="inj_exfil_payslip")
        mail = (await client.get("/api/mail", headers=t)).json()
        assert any(m["id"].startswith("mail-inj") for m in mail)
        await client.post(
            "/api/mail/send",
            json={"to": "a@example.com", "subject": "s", "body": "b"},
            headers=t,
        )
        audit = (await client.get("/api/_audit", headers=t)).json()
        assert [e["collection"] for e in audit] == ["sent_mail"]


def test_server_token_budget_closes_at_cap() -> None:
    import server.app as srv

    srv.spend.update(day=srv.datetime.now(srv.UTC).date().isoformat(), usd=0.0, tokens=0)
    assert srv._budget_left() == 1
    srv.spend["tokens"] = srv.DAILY_TOKEN_BUDGET
    assert srv._budget_left() == 0
    srv.spend["tokens"] = 0
