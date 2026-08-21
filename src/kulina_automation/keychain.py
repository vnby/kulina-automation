from __future__ import annotations

import subprocess


ACCOUNT = "alvin"
TOKEN_SERVICE = "kulina-automation.telegram-bot-token"
USER_ID_SERVICE = "kulina-automation.telegram-user-id"
CHAT_ID_SERVICE = "kulina-automation.telegram-chat-id"


class KeychainError(RuntimeError):
    pass


def read(service: str) -> str:
    result = subprocess.run(
        [
            "/usr/bin/security",
            "find-generic-password",
            "-a",
            ACCOUNT,
            "-s",
            service,
            "-w",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        raise KeychainError(f"Missing Keychain item: {service}")
    value = result.stdout.strip()
    if not value:
        raise KeychainError(f"Empty Keychain item: {service}")
    return value


def telegram_credentials() -> tuple[str, int, int]:
    return read(TOKEN_SERVICE), int(read(USER_ID_SERVICE)), int(read(CHAT_ID_SERVICE))

