from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import html
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request

from .assistant_formats import format_with_evidence
from .audit import audit
from .models import MenuCandidate, Proposal


LOG = logging.getLogger("kulina.telegram")


class TelegramError(RuntimeError):
    pass


class ActionName(StrEnum):
    GO = "go"
    CANCEL = "cancel"
    REPLACE = "replace"
    FORGET_MEMORY = "forget_memory"
    REFRESH = "refresh"
    DISCARD = "discard"
    DISMISS = "dismiss"


_ACTION_CODES = {
    ActionName.GO: "g",
    ActionName.CANCEL: "c",
    ActionName.REPLACE: "r",
    ActionName.FORGET_MEMORY: "m",
    ActionName.DISMISS: "x",
}
_CODE_ACTIONS = {value: key for key, value in _ACTION_CODES.items()}
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
_SAFE_DIGEST = re.compile(r"^[a-fA-F0-9]{8,32}$")


def _base36(value: int) -> str:
    if value < 0:
        raise ValueError("base36 value must not be negative")
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"
    result = ""
    while value:
        value, remainder = divmod(value, 36)
        result = alphabet[remainder] + result
    return result


def _from_base36(value: str) -> int:
    if not re.fullmatch(r"[0-9a-z]+", value):
        raise ValueError("Invalid base36 value")
    return int(value, 36)


@dataclass(frozen=True, slots=True)
class ActionCallback:
    """A parsed Telegram action reference; callers must still check durable state."""

    action: ActionName
    action_token: str
    approval_digest: str | None = None
    expires_at: datetime | None = None
    legacy: bool = False

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        return current.astimezone(timezone.utc) >= self.expires_at

    def matches(self, action_id: str, approval_hash: str | None = None) -> bool:
        if self.action_token != action_id[: len(self.action_token)]:
            return False
        if self.approval_digest is None:
            return approval_hash is None
        return bool(
            approval_hash
            and self.approval_digest.casefold()
            == approval_hash[: len(self.approval_digest)].casefold()
        )


@dataclass(frozen=True, slots=True)
class LiveQueryCallback:
    turn_id: int
    expires_at: datetime

    def is_expired(self, now: datetime | None = None) -> bool:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        return current.astimezone(timezone.utc) >= self.expires_at


def live_query_callback_data(turn_id: int, expires_at: datetime) -> str:
    if turn_id <= 0:
        raise ValueError("turn_id must be positive")
    if expires_at.tzinfo is None:
        raise ValueError("expires_at must be timezone-aware")
    encoded = (
        f"lq1:{_base36(turn_id)}:"
        f"{_base36(int(expires_at.astimezone(timezone.utc).timestamp()))}"
    )
    if len(encoded.encode("utf-8")) > 64:
        raise ValueError("Telegram callback_data exceeds 64 bytes")
    return encoded


def parse_live_query_callback(data: str) -> LiveQueryCallback | None:
    match = re.fullmatch(
        r"lq1:(?P<turn>[0-9a-z]+):(?P<expiry>[0-9a-z]+)",
        data,
    )
    if not match:
        return None
    try:
        return LiveQueryCallback(
            turn_id=_from_base36(match.group("turn")),
            expires_at=datetime.fromtimestamp(
                _from_base36(match.group("expiry")),
                tz=timezone.utc,
            ),
        )
    except (OverflowError, OSError, ValueError):
        return None


def live_query_keyboard(
    turn_id: int,
    expires_at: datetime,
) -> dict[str, object]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": "📱 Check Live",
                    "callback_data": live_query_callback_data(turn_id, expires_at),
                }
            ]
        ]
    }


def action_callback_data(
    action: ActionName | str,
    action_id: str,
    approval_hash: str | None = None,
    expires_at: datetime | None = None,
) -> str:
    """Encode a compact hash-bound action reference under Telegram's 64-byte cap.

    Legacy proposal actions deliberately keep their existing wire format when no
    expiry is supplied. New destructive confirmations require both a digest and an
    expiry, and use the versioned ``a1`` format.
    """

    action_name = ActionName(action)
    digest = approval_hash[:12] if approval_hash else None
    if digest is not None and not _SAFE_DIGEST.fullmatch(digest):
        raise ValueError("approval_hash must start with a hexadecimal digest")

    if expires_at is None:
        token = action_id[:8]
        if not _SAFE_TOKEN.fullmatch(token):
            raise ValueError("action_id must start with a safe non-empty token")
        if action_name is ActionName.GO and digest:
            return f"go:{token}:{digest}"
        if action_name in {ActionName.REFRESH, ActionName.DISCARD}:
            return f"{action_name.value}:{token}"
        raise ValueError("This action requires a hash and timezone-aware expiry")

    if action_name not in _ACTION_CODES:
        raise ValueError("Unsupported expiring action")
    token = action_id[:16]
    if not _SAFE_TOKEN.fullmatch(token):
        raise ValueError("action_id must start with a safe non-empty token")
    if digest is None:
        raise ValueError("Expiring actions require approval_hash")
    if expires_at.tzinfo is None:
        raise ValueError("expires_at must be timezone-aware")
    expires_epoch = int(expires_at.astimezone(timezone.utc).timestamp())
    encoded = (
        f"a1:{_ACTION_CODES[action_name]}:{token}:{digest}:{_base36(expires_epoch)}"
    )
    if len(encoded.encode("utf-8")) > 64:
        raise ValueError("Telegram callback_data exceeds 64 bytes")
    return encoded


def parse_action_callback(data: str) -> ActionCallback | None:
    """Parse both current expiring actions and backward-compatible proposal data."""

    match = re.fullmatch(
        r"a1:(?P<action>[gcrmx]):(?P<token>[A-Za-z0-9_-]{1,16}):"
        r"(?P<digest>[a-fA-F0-9]{8,32}):(?P<expiry>[0-9a-z]+)",
        data,
    )
    if match:
        try:
            expires_at = datetime.fromtimestamp(
                _from_base36(match.group("expiry")),
                tz=timezone.utc,
            )
        except (OverflowError, OSError, ValueError):
            return None
        return ActionCallback(
            action=_CODE_ACTIONS[match.group("action")],
            action_token=match.group("token"),
            approval_digest=match.group("digest").casefold(),
            expires_at=expires_at,
        )

    legacy_go = re.fullmatch(
        r"go:(?P<token>[A-Za-z0-9_-]{1,16}):"
        r"(?P<digest>[a-fA-F0-9]{8,32})",
        data,
    )
    if legacy_go:
        return ActionCallback(
            ActionName.GO,
            legacy_go.group("token"),
            legacy_go.group("digest").casefold(),
            legacy=True,
        )
    legacy_simple = re.fullmatch(
        r"(?P<action>refresh|discard):(?P<token>[A-Za-z0-9_-]{1,16})",
        data,
    )
    if legacy_simple:
        return ActionCallback(
            ActionName(legacy_simple.group("action")),
            legacy_simple.group("token"),
            legacy=True,
        )
    return None


def action_confirmation_keyboard(
    action: ActionName | str,
    action_id: str,
    approval_hash: str,
    expires_at: datetime,
) -> dict[str, object]:
    action_name = ActionName(action)
    labels = {
        ActionName.CANCEL: "⚠️ Confirm Cancel",
        ActionName.REPLACE: "⚠️ Confirm Replace",
        ActionName.FORGET_MEMORY: "⚠️ Clear Scanned Memory",
        ActionName.GO: "✅ GO — order this plan",
    }
    if action_name not in labels:
        raise ValueError(
            "Only GO, cancel, replace, and memory clearing can be confirmed"
        )
    confirm = action_callback_data(
        action_name,
        action_id,
        approval_hash,
        expires_at,
    )
    dismiss = action_callback_data(
        ActionName.DISMISS,
        action_id,
        approval_hash,
        expires_at,
    )
    dismiss_label = (
        "↩ Keep memory"
        if action_name is ActionName.FORGET_MEMORY
        else "↩ Keep current order"
    )
    return {
        "inline_keyboard": [
            [{"text": labels[action_name], "callback_data": confirm}],
            [{"text": dismiss_label, "callback_data": dismiss}],
        ]
    }


def cancel_confirmation_keyboard(
    action_id: str,
    approval_hash: str,
    expires_at: datetime,
) -> dict[str, object]:
    return action_confirmation_keyboard(
        ActionName.CANCEL,
        action_id,
        approval_hash,
        expires_at,
    )


def replace_confirmation_keyboard(
    action_id: str,
    approval_hash: str,
    expires_at: datetime,
) -> dict[str, object]:
    return action_confirmation_keyboard(
        ActionName.REPLACE,
        action_id,
        approval_hash,
        expires_at,
    )


def memory_clear_confirmation_keyboard(
    action_id: str,
    approval_hash: str,
    expires_at: datetime,
) -> dict[str, object]:
    return action_confirmation_keyboard(
        ActionName.FORGET_MEMORY,
        action_id,
        approval_hash,
        expires_at,
    )


class TelegramClient:
    def __init__(self, token: str, allowed_user_id: int, allowed_chat_id: int):
        self.token = token
        self.allowed_user_id = allowed_user_id
        self.allowed_chat_id = allowed_chat_id

    def call(
        self,
        method: str,
        data: dict[str, object] | None = None,
        *,
        request_timeout: int = 30,
    ) -> object:
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=urllib.parse.urlencode(data or {}).encode(),
            method="POST",
        )
        started = datetime.now(timezone.utc)
        # Record only method and result; never the bot token, message text, or chat ID.
        audit("telegram.request.started", method=method)
        try:
            with urllib.request.urlopen(request, timeout=request_timeout) as response:
                payload = json.load(response)
        except (urllib.error.URLError, TimeoutError) as error:
            audit("telegram.request.failed", method=method, error=type(error).__name__)
            raise TelegramError(f"Telegram {method} unavailable") from error
        if not payload.get("ok"):
            audit("telegram.request.failed", method=method, error="telegram_not_ok")
            raise TelegramError(f"Telegram {method} failed")
        audit("telegram.request.succeeded", method=method, duration_ms=round((datetime.now(timezone.utc) - started).total_seconds() * 1000))
        return payload.get("result")

    def identity(self) -> dict[str, object]:
        result = self.call("getMe")
        if not isinstance(result, dict):
            raise TelegramError("Invalid getMe response")
        return result

    def get_updates(
        self,
        offset: int | None,
        timeout: int = 0,
    ) -> list[dict[str, object]]:
        timeout = max(0, min(int(timeout), 50))
        data: dict[str, object] = {
            "timeout": timeout,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        }
        if offset is not None:
            data["offset"] = offset
        result = self.call(
            "getUpdates",
            data,
            request_timeout=max(30, timeout + 10),
        )
        return result if isinstance(result, list) else []

    def send_message(
        self,
        text: str,
        *,
        reply_markup: dict[str, object] | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> int:
        data: dict[str, object] = {
            "chat_id": self.allowed_chat_id,
            "text": text,
            "disable_web_page_preview": "true",
        }
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup, separators=(",", ":"))
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_to_message_id is not None:
            data["reply_parameters"] = json.dumps(
                {"message_id": reply_to_message_id},
                separators=(",", ":"),
            )
        result = self.call("sendMessage", data)
        if not isinstance(result, dict) or "message_id" not in result:
            raise TelegramError("sendMessage returned no message ID")
        return int(result["message_id"])

    def send_chat_action(self, action: str = "typing") -> None:
        self.call(
            "sendChatAction",
            {"chat_id": self.allowed_chat_id, "action": action},
        )

    def set_commands(self) -> None:
        commands = [
            {"command": "start", "description": "Show bot help"},
            {"command": "help", "description": "Show questions and commands"},
            {"command": "orders", "description": "Show remembered active orders"},
            {"command": "transactions", "description": "Show remembered transactions"},
            {"command": "status", "description": "Show remembered orders and proposal"},
            {"command": "memory", "description": "Ask from local Kulina memory"},
            {"command": "live", "description": "Check Kulina live for a question"},
            {"command": "refresh", "description": "Recheck Kulina and replace proposal"},
            {"command": "discard", "description": "Discard the current proposal"},
            {"command": "forget", "description": "Forget saved chat preferences"},
            {
                "command": "cancel",
                "description": "Discard proposal; add a date to cancel food",
            },
        ]
        self.call(
            "setMyCommands",
            {"commands": json.dumps(commands, separators=(",", ":"))},
        )

    def answer_callback(self, callback_id: str, text: str) -> bool:
        try:
            self.call(
                "answerCallbackQuery",
                {"callback_query_id": callback_id, "text": text[:200]},
            )
        except TelegramError:
            # Telegram accepts callbacks only for a short window. The durable
            # approval state must not be rolled back or execution interrupted
            # merely because the transient button acknowledgement expired.
            LOG.warning("Unable to acknowledge Telegram callback", exc_info=True)
            return False
        return True

    def authorized_callback(self, callback: dict[str, object]) -> bool:
        sender = callback.get("from")
        message = callback.get("message")
        if not isinstance(sender, dict) or not isinstance(message, dict):
            return False
        chat = message.get("chat")
        return (
            isinstance(chat, dict)
            and int(sender.get("id", -1)) == self.allowed_user_id
            and int(chat.get("id", -1)) == self.allowed_chat_id
            and chat.get("type") == "private"
        )

    def authorized_message(self, message: dict[str, object]) -> bool:
        sender = message.get("from")
        chat = message.get("chat")
        return (
            isinstance(sender, dict)
            and isinstance(chat, dict)
            and int(sender.get("id", -1)) == self.allowed_user_id
            and int(chat.get("id", -1)) == self.allowed_chat_id
            and chat.get("type") == "private"
        )


def proposal_message(
    proposal: Proposal,
    *,
    source_label: str | None = None,
) -> tuple[str, dict[str, object]]:
    """Render a proposal with an optional immutable evidence label.

    ``source_label`` is keyword-only and optional so existing callers remain
    compatible. When supplied, it is escaped and reserved at the beginning of
    the Telegram HTML message.
    """

    candidates: dict[str, MenuCandidate] = {
        candidate.candidate_id: candidate for candidate in proposal.candidates
    }
    lines = [
        "<b>🍱 Kulina plan ready</b>",
        f"Approval expires: <b>{html.escape(proposal.expires_at.strftime('%a, %d %b %Y %H:%M WIB'))}</b>",
        f"Recommender: <code>{html.escape(proposal.recommender)}</code>",
        "",
    ]
    if proposal.history_summary:
        lines.extend(
            [
                "<b>Recent ordering pattern</b>",
                html.escape(proposal.history_summary),
                "",
            ]
        )
    for recommendation in sorted(
        proposal.recommendations, key=lambda item: item.delivery_date
    ):
        primary = candidates[recommendation.primary_candidate_id]
        backup = candidates[recommendation.backup_candidate_id]
        lines.extend(
            [
                f"<b>{recommendation.delivery_date.strftime('%A, %d %b')}</b>",
                f"Primary: {html.escape(primary.name)} — Rp{primary.price:,}",
                f"Backup: {html.escape(backup.name)} — Rp{backup.price:,}",
                f"<i>{html.escape(recommendation.reason)}</i>",
                "",
            ]
        )
    if proposal.skipped_dates:
        lines.append(
            "Already scheduled: "
            + ", ".join(item.strftime("%a %d %b") for item in proposal.skipped_dates)
        )
    lines.extend(
        [
            "",
            "You can reply with questions about this proposal, for example: "
            "“What other menus are available for Tuesday?” Menu answers use this "
            "saved snapshot; /refresh checks Kulina live.",
            "",
            "GO authorizes only the primaries and shown backups above. "
            "If both sell out, that date will be skipped.",
        ]
    )
    keyboard = {
        "inline_keyboard": [
            [
                {
                    "text": "✅ GO — order this plan",
                    "callback_data": action_callback_data(
                        ActionName.GO,
                        proposal.run_id,
                        proposal.approval_hash,
                    ),
                }
            ],
            [
                {
                    "text": "🔄 Refresh",
                    "callback_data": action_callback_data(
                        ActionName.REFRESH,
                        proposal.run_id,
                    ),
                },
                {
                    "text": "🗑 Discard",
                    "callback_data": action_callback_data(
                        ActionName.DISCARD,
                        proposal.run_id,
                    ),
                },
            ],
        ]
    }
    body = "\n".join(lines)
    text = (
        format_with_evidence(
            body,
            source_label=html.escape(source_label),
            limit=3_500,
        )
        if source_label
        else body
    )
    return text, keyboard


def help_message() -> str:
    return "\n".join(
        [
            "🍱 Kulina bot",
            "",
            "Send a normal Kulina question anytime, such as:",
            "• Is Friday already ordered?",
            "• Please order a menu for Friday.",
            "• What other menus are available for Tuesday?",
            "• Show my recent transactions.",
            "• Cancel Friday’s order.",
            "• Replace Friday with another menu.",
            "• Why did you select this menu?",
            "• Which options are spicy?",
            "",
            "Read-only questions use timestamped local memory by default and do not "
            "open the iPhone. Ask for “latest”, “check live”, or use /live when you "
            "want Kulina checked now.",
            "An order request always checks live for duplicates; if a date is missing, "
            "I prepare a primary and backup proposal. Only your GO can place it.",
            "Cancelling or replacing food always shows the exact target and requires "
            "a separate Confirm button. Confirmations expire after 15 minutes.",
            "/memory <question> — answer only from local memory",
            "/live <question> — open Kulina and check the latest state",
            "/refresh — recheck Kulina live and replace the proposal",
            "/orders — show remembered Orders schedule",
            "/transactions — show remembered rolling 12-week transactions",
            "/status — show remembered orders and proposal status",
            "/discard — discard the current proposal",
            "/forget — clear saved conversational preferences",
            "/forget memory — confirm clearing scanned local state",
            "/cancel — discard the proposal (add a date to cancel food)",
            "GO — only via the proposal button or a direct reply to that proposal",
        ]
    )
