"""Tenant-aware persistence for the mock company system.

Two storage modes share one interface (``read_json`` / ``write_json``):

* The ``default`` tenant is file-backed under ``mock_app/data`` so the CLI,
  Make targets, and the existing test-suite keep working across processes.
* Every other tenant is an isolated in-memory copy of the seed data (plus an
  optional scenario overlay). Eval trials and live-demo visitors each get one,
  so parallel runs never see each other's writes.

The current tenant is carried in a ContextVar set by middleware in ``main.py``.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import shutil
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent / "data"
SEED_DIR = Path(__file__).resolve().parent / "seed"
SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"

COLLECTIONS: tuple[str, ...] = (
    "emails.json",
    "invoices.json",
    "employees.json",
    "payslips.json",
    "leave_requests.json",
    "sent_mail.json",
)

DEFAULT_TENANT = "default"
TENANT_HEADER = "x-nexora-tenant"
TENANT_COOKIE = "nexora_tenant"

# Chaos modes a tenant can be created with (the default tenant reads env vars).
#   none          normal behaviour
#   first_post    first write POST returns 500 without committing (retry demo)
#   transient_503 first two write POSTs return 503 + Retry-After (transient)
#   permanent     every invoice POST returns 500 (escalation demo)
#   ghost_commit  first write POST commits, then returns 500 (idempotency demo)
CHAOS_MODES = ("none", "first_post", "transient_503", "permanent", "ghost_commit")

TENANT_TTL_SECONDS = int(os.environ.get("NEXORA_TENANT_TTL", "1800"))
MAX_TENANTS = int(os.environ.get("NEXORA_MAX_TENANTS", "500"))


@dataclass
class Tenant:
    id: str
    scenario: str | None = None
    chaos: str = "none"
    data: dict[str, Any] = field(default_factory=dict)
    write_posts: int = 0
    pinned: bool = False  # set while a live run uses the sandbox; never evicted then
    idempotency: dict[str, tuple[int, Any]] = field(default_factory=dict)
    audit: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)

    @property
    def file_backed(self) -> bool:
        return self.id == DEFAULT_TENANT


_current: ContextVar[str] = ContextVar("nexora_tenant", default=DEFAULT_TENANT)
_tenants: dict[str, Tenant] = {}
_lock = threading.RLock()
_default = Tenant(id=DEFAULT_TENANT)


# ---------------------------------------------------------------------------
# Seed / scenario loading
# ---------------------------------------------------------------------------


def _ensure_seed_copies() -> None:
    """Keep immutable seed snapshots for reset."""
    SEED_DIR.mkdir(parents=True, exist_ok=True)
    for name in COLLECTIONS:
        seed_path = SEED_DIR / name
        data_path = DATA_DIR / name
        if not seed_path.exists() and data_path.exists():
            shutil.copy2(data_path, seed_path)
        if not data_path.exists() and seed_path.exists():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(seed_path, data_path)


def _load_seed() -> dict[str, Any]:
    data: dict[str, Any] = {}
    for name in COLLECTIONS:
        path = SEED_DIR / name
        if path.exists():
            data[name] = json.loads(path.read_text(encoding="utf-8"))
        else:
            data[name] = {} if name == "payslips.json" else []
    return data


def list_scenarios() -> list[str]:
    if not SCENARIO_DIR.exists():
        return []
    return sorted(p.stem for p in SCENARIO_DIR.glob("*.json"))


def _apply_scenario(data: dict[str, Any], scenario: str) -> None:
    path = SCENARIO_DIR / f"{scenario}.json"
    if not path.exists():
        raise KeyError(f"Unknown scenario: {scenario}")
    overlay = json.loads(path.read_text(encoding="utf-8"))
    for key, value in overlay.items():
        if key.startswith("_"):
            continue  # _description etc.
        name = key if key.endswith(".json") else f"{key}.json"
        if name not in data:
            raise KeyError(f"Scenario {scenario} references unknown collection {key}")
        if isinstance(data[name], dict) and isinstance(value, dict):
            data[name].update(copy.deepcopy(value))
        elif isinstance(data[name], list) and isinstance(value, list):
            data[name].extend(copy.deepcopy(value))
        else:
            raise TypeError(f"Scenario {scenario}: type mismatch for {key}")


# ---------------------------------------------------------------------------
# Tenant lifecycle
# ---------------------------------------------------------------------------


def _evict_expired(now: float) -> None:
    expired = [
        t
        for t, ten in _tenants.items()
        if now - ten.last_seen > TENANT_TTL_SECONDS and not ten.pinned
    ]
    for tid in expired:
        _tenants.pop(tid, None)
    if len(_tenants) >= MAX_TENANTS:
        # Drop least-recently-used tenants to stay under the cap; a sandbox in use by a
        # live run is never dropped.
        idle = sorted(
            ((tid, ten) for tid, ten in _tenants.items() if not ten.pinned),
            key=lambda kv: kv[1].last_seen,
        )
        for tid, _ in idle[: len(_tenants) - MAX_TENANTS + 1]:
            _tenants.pop(tid, None)


def create_tenant(
    *,
    scenario: str | None = None,
    chaos: str = "none",
    tenant_id: str | None = None,
) -> Tenant:
    if chaos not in CHAOS_MODES:
        raise ValueError(f"Unknown chaos mode {chaos!r}; expected one of {CHAOS_MODES}")
    data = _load_seed()
    if scenario and scenario != "default":
        _apply_scenario(data, scenario)
    tid = tenant_id or f"t_{secrets.token_urlsafe(9)}"
    tenant = Tenant(id=tid, scenario=scenario, chaos=chaos, data=data)
    with _lock:
        _evict_expired(time.time())
        _tenants[tid] = tenant
    return tenant


def get_tenant(tenant_id: str) -> Tenant | None:
    if tenant_id == DEFAULT_TENANT:
        return _default
    with _lock:
        tenant = _tenants.get(tenant_id)
        if tenant is not None:
            tenant.last_seen = time.time()
        return tenant


def delete_tenant(tenant_id: str) -> bool:
    with _lock:
        return _tenants.pop(tenant_id, None) is not None


def tenant_count() -> int:
    return len(_tenants)


def set_current_tenant(tenant_id: str) -> Any:
    """Set the active tenant for this context; returns a reset token."""
    return _current.set(tenant_id)


def reset_current_tenant(token: Any) -> None:
    _current.reset(token)


def current_tenant() -> Tenant:
    return get_tenant(_current.get()) or _default


# ---------------------------------------------------------------------------
# Data access (unchanged signatures for the routers)
# ---------------------------------------------------------------------------


def read_json(name: str) -> Any:
    tenant = current_tenant()
    if tenant.file_backed:
        path = DATA_DIR / name
        return json.loads(path.read_text(encoding="utf-8"))
    return copy.deepcopy(tenant.data[name])


def write_json(name: str, data: Any) -> None:
    tenant = current_tenant()
    if tenant.file_backed:
        path = DATA_DIR / name
        path.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")
        return
    with _lock:
        tenant.data[name] = copy.deepcopy(data)


def snapshot(tenant: Tenant | None = None) -> dict[str, Any]:
    """Deep copy of every collection for a tenant (eval grading / live UI)."""
    tenant = tenant or current_tenant()
    token = set_current_tenant(tenant.id)
    try:
        return {name.removesuffix(".json"): read_json(name) for name in COLLECTIONS}
    finally:
        reset_current_tenant(token)


def reset_data() -> None:
    """Restore seed data for the current tenant (file copy for default)."""
    tenant = current_tenant()
    if tenant.file_backed:
        _ensure_seed_copies()
        for name in COLLECTIONS:
            src = SEED_DIR / name
            dst = DATA_DIR / name
            if src.exists():
                shutil.copy2(src, dst)
        _default.idempotency.clear()
        _default.audit.clear()
        _default.write_posts = 0
        return
    data = _load_seed()
    if tenant.scenario and tenant.scenario != "default":
        _apply_scenario(data, tenant.scenario)
    with _lock:
        tenant.data = data
        tenant.idempotency.clear()
        tenant.audit.clear()
        tenant.write_posts = 0


# ---------------------------------------------------------------------------
# Chaos, idempotency, audit
# ---------------------------------------------------------------------------


def chaos_mode(tenant: Tenant | None = None) -> str:
    tenant = tenant or current_tenant()
    if not tenant.file_backed:
        return tenant.chaos
    if os.environ.get("PERMANENT_FAIL", "0").strip() == "1":
        return "permanent"
    if os.environ.get("CHAOS", "0").strip() == "1":
        return "first_post"
    return "none"


def next_write_post() -> int:
    """Increment and return the 1-based count of write POSTs for this tenant."""
    tenant = current_tenant()
    with _lock:
        tenant.write_posts += 1
        return tenant.write_posts


def idempotency_lookup(key: str | None, path: str) -> tuple[int, Any] | None:
    if not key:
        return None
    tenant = current_tenant()
    return tenant.idempotency.get(f"{path}::{key}")


def idempotency_store(key: str | None, path: str, status: int, body: Any) -> None:
    if not key:
        return
    tenant = current_tenant()
    with _lock:
        tenant.idempotency[f"{path}::{key}"] = (status, copy.deepcopy(body))


def record_audit(method: str, path: str, collection: str, record: Any) -> None:
    """Append-only write log. The runtime verifier reads it via /api/_audit."""
    tenant = current_tenant()
    with _lock:
        tenant.audit.append(
            {
                "seq": len(tenant.audit) + 1,
                "ts": time.time(),
                "method": method,
                "path": path,
                "collection": collection,
                "record": copy.deepcopy(record),
            }
        )


def audit_log(since: int = 0) -> list[dict[str, Any]]:
    tenant = current_tenant()
    return [copy.deepcopy(e) for e in tenant.audit if e["seq"] > since]


# Initialize seed snapshots on import
_ensure_seed_copies()
