"""Regression tests for the focused security review (December 2026).

One block per finding: the judge's API key, client-IP trust, session creation limits and
eviction, the shared default tenant in public mode, URL confinement of the agent's tools,
the file sandbox prefix check, run endpoints bound to their session, and the CSP header.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

import server.app as srv
from agent.models import LLMResponse
from agent.tools.api import APITool
from agent.tools.browser import BrowserTool
from agent.tools.files import FileTool
from agent.tools.urls import confine
from mock_app import store
from mock_app.main import app as mock_app

BASE = "http://127.0.0.1:8080/mock"


# --- 1. The verifier's judge spends the visitor's key, never the server's -----------------


@pytest.mark.asyncio
async def test_judge_uses_the_run_api_key_override(monkeypatch, settings) -> None:
    import agent.loop as loop
    from agent.planner import StubLLMClient

    seen: list[str | None] = []

    def fake_make_llm(cfg, *, api_key_override=None):
        seen.append(api_key_override)
        return StubLLMClient([])

    monkeypatch.setattr(loop, "make_llm", fake_make_llm)
    cfg = settings.model_copy(update={"verifier_judge": "fallback"})
    llm = StubLLMClient([LLMResponse(thought="", is_finish=True, summary="done")])
    await loop.run(
        "Who is Jordan Lee's manager?",
        settings=cfg,
        llm=llm,
        skip_health_check=True,
        api_key_override="sk-visitor-key-000000000000",
    )
    # The agent client was given (llm=...), so the only factory call is the judge's.
    assert seen == ["sk-visitor-key-000000000000"]


# --- 2. Rate limits key on a client address the client cannot forge -----------------------


def _request(headers: dict[str, str], peer: str = "203.0.113.7"):
    from starlette.requests import Request

    scope = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": (peer, 5555),
    }
    return Request(scope)


def test_client_ip_ignores_spoofable_headers_by_default(monkeypatch) -> None:
    monkeypatch.delenv("NEXORA_TRUST_FLY_HEADERS", raising=False)
    req = _request({"Fly-Client-IP": "1.1.1.1", "X-Forwarded-For": "2.2.2.2"})
    assert srv._client_ip(req) == "203.0.113.7"


def test_client_ip_trusts_fly_header_only_when_configured(monkeypatch) -> None:
    monkeypatch.setenv("NEXORA_TRUST_FLY_HEADERS", "1")
    req = _request({"Fly-Client-IP": "1.1.1.1", "X-Forwarded-For": "2.2.2.2"})
    assert srv._client_ip(req) == "1.1.1.1"


def test_dockerfile_does_not_trust_forwarded_headers_from_anyone() -> None:
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    assert "forwarded-allow-ips='*'" not in dockerfile


# --- 3. Session creation is throttled; a sandbox in use is never evicted -------------------


def test_session_creation_is_rate_limited(monkeypatch) -> None:
    monkeypatch.setattr(srv, "SESSIONS_PER_IP_PER_HOUR", 3)
    srv.session_hits.clear()
    client = TestClient(srv.app)
    codes = [client.post("/api/sessions", json={}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    srv.session_hits.clear()


def test_pinned_tenant_survives_lru_eviction(monkeypatch) -> None:
    monkeypatch.setattr(store, "MAX_TENANTS", 3)
    store._tenants.clear()
    busy = store.create_tenant()
    busy.pinned = True
    busy.last_seen = time.time() - 1000  # the oldest, so first in line for LRU eviction
    for _ in range(5):
        store.create_tenant()
    assert store.get_tenant(busy.id) is not None
    busy.pinned = False
    store._tenants.clear()


# --- 4. Public mode refuses the shared, file-backed default tenant -------------------------


@pytest.mark.asyncio
async def test_public_mode_rejects_default_tenant(monkeypatch) -> None:
    monkeypatch.setenv("NEXORA_PUBLIC", "1")
    async with AsyncClient(transport=ASGITransport(app=mock_app), base_url="http://t") as c:
        for headers in ({"X-Nexora-Tenant": "default"}, {}):
            assert (await c.get("/api/mail", headers=headers)).status_code == 403
            r = await c.post(
                "/api/leave",
                json={"employee_id": 42, "start_date": "2025-01-01", "end_date": "2025-01-02",
                      "reason": "x"},
                headers=headers,
            )
            assert r.status_code == 403


# --- 5. The agent's tools cannot leave the company app with `..` ---------------------------


@pytest.mark.parametrize(
    "target",
    [
        "/../api/sessions",
        "/api/../../api/sessions",
        "/%2e%2e/api/sessions",
        "/%252e%252e/api/sessions",
        "http://127.0.0.1:8080/mock/../api/sessions",
        "http://127.0.0.1:8080/api/sessions",
        "http://127.0.0.1:9999/mock/api/mail",
        "http://169.254.169.254/latest/meta-data/",
        "/api/mail/./../../api",
    ],
)
def test_confine_rejects_escapes(target: str) -> None:
    with pytest.raises(ValueError):
        confine(BASE, target)


@pytest.mark.parametrize("target", ["/api/mail", "api/mail", f"{BASE}/finance/invoices", "/"])
def test_confine_allows_company_paths(target: str) -> None:
    assert confine(BASE, target).startswith(BASE)


def test_api_and_browser_tools_use_confinement() -> None:
    with pytest.raises(ValueError):
        APITool(BASE).resolve_url("/../api/sessions")
    with pytest.raises(ValueError):
        BrowserTool(base_url=BASE, evidence_dir=Path("/tmp/nexora-test-shots"))._abs_url(
            "/../api/sessions"
        )


# --- 6. File sandbox: a sibling folder sharing the prefix is outside it --------------------


@pytest.mark.asyncio
async def test_file_tool_blocks_prefix_sibling(tmp_path: Path) -> None:
    from agent.tools.files import FileArgs

    ws = tmp_path / "workspace"
    ws.mkdir()
    (tmp_path / "workspace-evil").mkdir()
    tool = FileTool(ws)
    obs = await tool.run(FileArgs(action="write", path="../workspace-evil/x.json", content="{}"))
    assert not obs.ok
    assert not (tmp_path / "workspace-evil" / "x.json").exists()


# --- 7. Run endpoints require the session that started the run -----------------------------


def test_run_endpoints_require_owning_session() -> None:
    run = srv.RunState(id="r1234567890a", session_id="t_owner", task="t")
    run.status = "success"
    srv.runs[run.id] = run
    try:
        client = TestClient(srv.app)
        assert client.get(f"/api/runs/{run.id}/events").status_code == 404
        assert client.get(f"/api/runs/{run.id}/events?session=t_other").status_code == 404
        assert client.post(f"/api/runs/{run.id}/cancel").status_code == 404
        assert client.post(f"/api/runs/{run.id}/answer", json={"answer": "approve"},
                           headers={"x-nexora-session": "t_other"}).status_code == 404
        assert client.get(f"/api/runs/{run.id}/events?session=t_owner").status_code == 200
        assert client.post(f"/api/runs/{run.id}/cancel",
                           headers={"x-nexora-session": "t_owner"}).status_code == 200
    finally:
        srv.runs.pop(run.id, None)


def test_pending_answer_cannot_be_injected_by_another_session() -> None:
    run = srv.RunState(id="r1234567890b", session_id="t_owner", task="t")
    loop = asyncio.new_event_loop()
    run.pending = loop.create_future()
    srv.runs[run.id] = run
    try:
        client = TestClient(srv.app)
        r = client.post(f"/api/runs/{run.id}/answer?session=t_attacker", json={"answer": "approve"})
        assert r.status_code == 404
        assert not run.pending.done()
    finally:
        srv.runs.pop(run.id, None)
        loop.close()


# --- 8. Our own pages carry a Content-Security-Policy --------------------------------------


def test_csp_header_on_site_pages_not_on_mock() -> None:
    client = TestClient(srv.app)
    csp = client.get("/healthz").headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "content-security-policy" not in client.get("/mock/health").headers


# --- Deployment targets: proxy hops and framing --------------------------------------------


def test_client_ip_uses_the_entry_our_proxy_appended(monkeypatch) -> None:
    monkeypatch.delenv("NEXORA_TRUST_FLY_HEADERS", raising=False)
    monkeypatch.setenv("NEXORA_TRUSTED_PROXY_HOPS", "1")
    # The client forged "6.6.6.6"; the proxy appended the real address on the right.
    req = _request({"X-Forwarded-For": "6.6.6.6, 198.51.100.4"}, peer="10.0.0.2")
    assert srv._client_ip(req) == "198.51.100.4"
    # No header (direct hit on the container): fall back to the peer address.
    assert srv._client_ip(_request({}, peer="10.0.0.2")) == "10.0.0.2"


def test_client_ip_ignores_forwarded_for_without_configured_hops(monkeypatch) -> None:
    monkeypatch.delenv("NEXORA_TRUST_FLY_HEADERS", raising=False)
    monkeypatch.delenv("NEXORA_TRUSTED_PROXY_HOPS", raising=False)
    req = _request({"X-Forwarded-For": "6.6.6.6, 198.51.100.4"}, peer="10.0.0.2")
    assert srv._client_ip(req) == "10.0.0.2"


def test_frame_ancestors_allowlist_replaces_deny(monkeypatch) -> None:
    monkeypatch.setattr(srv, "FRAME_ANCESTORS", ["https://huggingface.co"])
    headers = TestClient(srv.app).get("/healthz").headers
    assert "frame-ancestors 'self' https://huggingface.co" in headers["content-security-policy"]
    assert "x-frame-options" not in headers


def test_daily_token_budget_default_is_1_5m() -> None:
    assert srv.DAILY_TOKEN_BUDGET == 1_500_000 or "DAILY_TOKEN_BUDGET" in __import__("os").environ


# --- Vercel front end: edge-signed client address and resumable event streams --------------


def test_edge_client_ip_needs_the_shared_secret(monkeypatch) -> None:
    monkeypatch.setenv("NEXORA_EDGE_SECRET", "edge-secret-123")
    monkeypatch.setenv("NEXORA_TRUSTED_PROXY_HOPS", "1")
    signed = _request(
        {"X-Nexora-Edge-Secret": "edge-secret-123", "X-Nexora-Client-IP": "198.51.100.9",
         "X-Forwarded-For": "76.76.21.1"},
        peer="10.0.0.2",
    )
    assert srv._client_ip(signed) == "198.51.100.9"
    # A direct caller forging the address without (or with a wrong) secret is ignored and
    # falls through to the proxy-appended address.
    for secret in ("", "guess"):
        forged = _request(
            {"X-Nexora-Edge-Secret": secret, "X-Nexora-Client-IP": "6.6.6.6",
             "X-Forwarded-For": "203.0.113.50"},
            peer="10.0.0.2",
        )
        assert srv._client_ip(forged) == "203.0.113.50"


def test_edge_client_ip_ignored_when_backend_has_no_secret(monkeypatch) -> None:
    monkeypatch.delenv("NEXORA_EDGE_SECRET", raising=False)
    monkeypatch.delenv("NEXORA_TRUSTED_PROXY_HOPS", raising=False)
    req = _request({"X-Nexora-Edge-Secret": "", "X-Nexora-Client-IP": "6.6.6.6"}, peer="10.0.0.2")
    assert srv._client_ip(req) == "10.0.0.2"


def test_event_stream_has_ids_and_resumes_after_last_event_id() -> None:
    run = srv.RunState(id="r1234567890c", session_id="t_owner", task="t")
    for i in range(4):
        run.events.append({"seq": i, "type": "step", "n": i})
    run.status = "success"
    srv.runs[run.id] = run
    try:
        client = TestClient(srv.app)
        full = client.get(f"/api/runs/{run.id}/events?session=t_owner").text
        assert [ln for ln in full.splitlines() if ln.startswith("id:")] == [
            "id: 0", "id: 1", "id: 2", "id: 3"]
        resumed = client.get(
            f"/api/runs/{run.id}/events?session=t_owner", headers={"Last-Event-ID": "1"}
        ).text
        assert [ln for ln in resumed.splitlines() if ln.startswith("id:")] == ["id: 2", "id: 3"]
    finally:
        srv.runs.pop(run.id, None)


def test_vercel_config_proxies_api_and_ships_only_the_site() -> None:
    import json

    root = Path(__file__).resolve().parents[1]
    cfg = json.loads((root / "vercel.json").read_text())
    assert cfg["outputDirectory"] == "web" and cfg["framework"] is None
    csp = next(h["value"] for h in cfg["headers"][0]["headers"]
               if h["key"] == "Content-Security-Policy")
    assert "connect-src 'self'" in csp and "frame-ancestors 'none'" in csp
    mw = (root / "middleware.js").read_text()
    for path in ("/api/:path*", "/mock/:path*", "/healthz"):
        assert path in mw
    assert 'headers.delete("host")' in mw
    ignore = (root / ".vercelignore").read_text()
    assert "/*" in ignore and "!/web" in ignore
