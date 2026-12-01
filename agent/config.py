"""Runtime configuration loaded from environment / .env."""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Always resolve .env from the repo root, not the process cwd.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_ENV_FILE = _REPO_ROOT / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openai_api_key: str = ""
    agent_model: str = "gpt-5.4-mini"
    agent_max_steps: int = 15
    agent_retries: int = 2
    mock_app_url: str = "http://localhost:8000"
    headless: bool = True
    chaos: int = 0
    # Pause before mutating API calls (POST/PUT/PATCH/DELETE) for human approve/reject.
    require_write_approval: bool = True
    # When true, auto-answer approve on write gates (for CI and eval runs).
    auto_approve: bool = False
    # Sampling temperature for the planner. Evals use >0 so pass^k is meaningful.
    temperature: float = 0.0
    # System prompt version under prompts/system_<v>.md (v1 = original demo prompt).
    prompt_version: str = "v2"
    # Mock-app tenant (session) this run is scoped to. None = default tenant.
    tenant: str | None = None
    # Send an Idempotency-Key on mutating API calls so retries cannot duplicate.
    idempotency_keys: bool = True
    # Prompt-injection defenses: untrusted-data spotlighting + task-scoped write policy.
    injection_defense: bool = True
    # Ask-or-act guard: block a write whose vendor, dates or reason the user never gave.
    clarify_guard: bool = True
    # Optional stronger model to escalate to when the primary model gets stuck.
    fallback_model: str = ""
    # Runtime verifier LLM judge: off | fallback | always (see agent/verifier.py).
    verifier_judge: str = "fallback"
    judge_model: str = ""
    anthropic_api_key: str = ""
    openrouter_api_key: str = ""
    workspace_dir: Path = Path("./workspace")
    trace_dir: Path = Path("./traces")
    log_level: str = "INFO"

    # Convenience aliases used by tools
    @property
    def base_url(self) -> str:
        return self.mock_app_url.rstrip("/")

    @property
    def tenant_headers(self) -> dict[str, str]:
        return {"X-Nexora-Tenant": self.tenant} if self.tenant else {}


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    """Test helper to clear cached settings."""
    global _settings
    _settings = None
