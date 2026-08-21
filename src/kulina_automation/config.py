from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path
import os
import shutil
import tomllib


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _find_codex() -> str:
    direct = shutil.which("codex")
    if direct:
        return direct
    candidates = sorted(
        Path.home().glob(".nvm/versions/node/*/bin/codex"),
        reverse=True,
    )
    return str(candidates[0]) if candidates else "codex"


@dataclass(frozen=True, slots=True)
class Config:
    timezone: str = "Asia/Jakarta"
    schedule_weekday: int = 4
    schedule_hour: int = 10
    schedule_minute: int = 0
    preflight_hour: int = 9
    preflight_minute: int = 45
    approval_ttl_hours: int = 24
    max_daily_price: int = 36_000
    history_weeks: int = 12
    portal_url: str = "http://127.0.0.1:16643"
    kulina_bundle_id: str = "id.kulina.app"
    telegram_bot_username: str = "vinbiy_bot"
    worker_interval_seconds: int = 10
    telegram_long_poll_seconds: int = 20
    assistant_context_turns: int = 20
    assistant_context_days: int = 30
    live_snapshot_ttl_seconds: int = 120
    action_confirmation_ttl_minutes: int = 15
    codex_timeout_seconds: int = 180
    portal_retry_attempts: int = 5
    artifact_retention_days: int = 14
    live_ordering_enabled: bool = False
    live_cancellation_enabled: bool = False
    live_replacement_enabled: bool = False
    # ios-portal tracks the last app *it* launched, not an app the user opened
    # manually. On a shared iPhone, restoring that stale bundle can override the
    # user's real foreground choice. Keep restoration opt-in and leave Kulina
    # visible after reads by default.
    restore_previous_app_after_reads: bool = False
    codex_binary: str = ""

    @property
    def support_dir(self) -> Path:
        return Path.home() / "Library/Application Support/kulina-automation"

    @property
    def log_dir(self) -> Path:
        return Path.home() / "Library/Logs/kulina-automation"

    @property
    def state_db(self) -> Path:
        return self.support_dir / "state.sqlite3"

    @property
    def lock_file(self) -> Path:
        return self.support_dir / "worker.lock"

    @property
    def artifacts_dir(self) -> Path:
        return self.support_dir / "artifacts"

    @property
    def portal_status_file(self) -> Path:
        return Path.home() / "Library/Application Support/ios-portal/status.json"

    @property
    def audit_log_file(self) -> Path:
        return self.log_dir / "audit.jsonl"

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        values: dict[str, object] = {}
        candidate = path or Path(
            os.environ.get("KULINA_CONFIG", PROJECT_ROOT / "config.toml")
        )
        if candidate.exists():
            with candidate.open("rb") as handle:
                values = tomllib.load(handle)
        allowed = {field.name for field in fields(cls)}
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"Unknown configuration keys: {sorted(unknown)}")
        if not values.get("codex_binary"):
            values["codex_binary"] = _find_codex()
        config = cls(**values)
        if config.timezone != "Asia/Jakarta":
            raise ValueError("This automation requires Asia/Jakarta")
        if config.max_daily_price <= 0:
            raise ValueError("max_daily_price must be positive")
        if not 5 <= config.worker_interval_seconds <= 60:
            raise ValueError("worker_interval_seconds must be between 5 and 60")
        if not 1 <= config.telegram_long_poll_seconds <= 50:
            raise ValueError("telegram_long_poll_seconds must be between 1 and 50")
        if not 1 <= config.assistant_context_turns <= 100:
            raise ValueError("assistant_context_turns must be between 1 and 100")
        if config.assistant_context_days <= 0:
            raise ValueError("assistant_context_days must be positive")
        if not 15 <= config.live_snapshot_ttl_seconds <= 900:
            raise ValueError("live_snapshot_ttl_seconds must be between 15 and 900")
        if not 1 <= config.action_confirmation_ttl_minutes <= 60:
            raise ValueError("action_confirmation_ttl_minutes must be between 1 and 60")
        return config

    def ensure_runtime_dirs(self) -> None:
        for path in (self.support_dir, self.log_dir, self.artifacts_dir):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.chmod(0o700)
