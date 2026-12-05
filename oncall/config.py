"""Settings, read from the environment (and an optional .env file) on every call."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_ENV_LOADED = False


def _load_dotenv() -> None:
    global _ENV_LOADED
    _ENV_LOADED = True
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        if value:  # empty values in .env.example must not shadow real env vars
            os.environ[key.strip()] = value  # always overwrite so .env changes take effect


@dataclass(frozen=True)
class Settings:
    root: Path
    data_dir: Path
    code_dirs: tuple
    llm_model: str
    llm_fallback_model: str
    webhook_token: str
    slack_webhook_url: str
    webhook_url: str
    max_attempts: int
    stale_seconds: int
    min_confidence: float
    verify_max_error_rate: float
    verify_max_p95_ms: float
    verify_min_requests: int
    verify_timeout: float

    @property
    def log_file(self) -> Path:
        return self.data_dir / "app.log"

    @property
    def deploys_file(self) -> Path:
        return self.data_dir / "deploys.json"

    @property
    def failure_state_file(self) -> Path:
        return self.data_dir / "failure_state.json"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "oncall.db"


def get_settings() -> Settings:
    _load_dotenv()
    env = os.environ
    data_dir = Path(env.get("ONCALL_DATA_DIR") or ROOT / "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    code_dirs = tuple(
        Path(p) for p in (env.get("ONCALL_CODE_DIRS") or str(ROOT / "demo_app")).split(os.pathsep) if p
    )
    return Settings(
        root=ROOT,
        data_dir=data_dir,
        code_dirs=code_dirs,
        llm_model=env.get("LLM_MODEL", "ollama/qwen2.5:7b"),
        llm_fallback_model=env.get("LLM_FALLBACK_MODEL", ""),
        webhook_token=env.get("WEBHOOK_TOKEN", ""),
        slack_webhook_url=env.get("SLACK_WEBHOOK_URL", ""),
        webhook_url=env.get("ONCALL_WEBHOOK_URL", "http://localhost:8000/webhook/alert"),
        max_attempts=int(env.get("MAX_ATTEMPTS", "3")),
        stale_seconds=int(env.get("STALE_SECONDS", "300")),
        min_confidence=float(env.get("MIN_CONFIDENCE", "0.6")),
        verify_max_error_rate=float(env.get("VERIFY_MAX_ERROR_RATE", "0.05")),
        verify_max_p95_ms=float(env.get("VERIFY_MAX_P95_MS", "1000")),
        verify_min_requests=int(env.get("VERIFY_MIN_REQUESTS", "5")),
        verify_timeout=float(env.get("VERIFY_TIMEOUT", "60")),
    )
