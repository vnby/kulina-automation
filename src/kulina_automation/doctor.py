from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from typing import Any

from .config import Config
from .keychain import KeychainError, telegram_credentials
from .portal import PortalClient
from .telegram import TelegramClient


def run_doctor(
    config: Config,
    *,
    telegram_client: TelegramClient | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "timezone": config.timezone,
        "live_ordering_enabled": config.live_ordering_enabled,
        "live_cancellation_enabled": config.live_cancellation_enabled,
        "live_replacement_enabled": config.live_replacement_enabled,
        "restore_previous_app_after_reads": (
            config.restore_previous_app_after_reads
        ),
    }
    try:
        status = json.loads(config.portal_status_file.read_text())
        result["portal_supervisor"] = {
            "healthy": status.get("phase") == "healthy",
            "phase": status.get("phase"),
            "last_error": status.get("lastError"),
            "profile_expires_at": status.get("profileExpiresAt"),
        }
    except (OSError, json.JSONDecodeError):
        result["portal_supervisor"] = {"healthy": False, "phase": "unreadable"}
    try:
        health = PortalClient(config).health()
        result["portal_http"] = {
            "healthy": health.get("status") in {"ready", "busy"}
            and bool(health.get("sessionId")),
            "status": health.get("status"),
        }
    except Exception as error:
        result["portal_http"] = {"healthy": False, "error": type(error).__name__}
    try:
        client = telegram_client
        if client is None:
            token, user_id, chat_id = telegram_credentials()
            client = TelegramClient(token, user_id, chat_id)
        identity = client.identity()
        result["telegram"] = {
            "healthy": str(identity.get("username", "")).casefold()
            == config.telegram_bot_username.casefold(),
            "username": f"@{identity.get('username', '')}",
            "allowlist_present": bool(
                client.allowed_user_id and client.allowed_chat_id
            ),
        }
    except (KeychainError, ValueError, Exception) as error:
        result["telegram"] = {"healthy": False, "error": type(error).__name__}
    try:
        version = subprocess.run(
            [config.codex_binary, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
        login = subprocess.run(
            [config.codex_binary, "login", "status"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        login_text = f"{login.stdout}\n{login.stderr}"
        result["codex"] = {
            "healthy": login.returncode == 0 and "ChatGPT" in login_text,
            "version": version,
            "auth": "ChatGPT" if "ChatGPT" in login_text else "unknown",
        }
    except (OSError, subprocess.SubprocessError) as error:
        result["codex"] = {"healthy": False, "error": type(error).__name__}
    result["overall_healthy"] = all(
        result[key].get("healthy", False)
        for key in ("portal_supervisor", "portal_http", "telegram", "codex")
    )
    return result
