from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import logging
from pathlib import Path
import re
import threading
import time
import uuid
from zoneinfo import ZoneInfo

from .assistant_formats import (
    active_orders_from_payload,
    active_orders_payload,
    format_evidence_source,
    format_with_evidence,
    format_menu_detail,
    format_transactions,
    menu_candidates_from_payload,
    menu_candidates_payload,
    menu_detail_from_payload,
    menu_detail_payload,
    rupiah,
    transaction_payload,
    transactions_from_payload,
)
from .audit import audit
from .assistant_intent import (
    IntentEnvelope,
    IntentName,
    READ_ONLY_INTENTS,
    ReadMode,
    classify_intent,
    extract_dates,
)
from .config import Config
from .keychain import telegram_credentials
from .models import ActiveOrder, DayRecommendation, MenuCandidate, Proposal
from .portal import KulinaDriver, PortalClient
from .proposal_qa import (
    answer_memory_question,
    answer_proposal_question,
    format_active_orders,
    format_live_menus,
    is_other_menu_question,
)
from .recommender import (
    RecommendationError,
    format_history_summary,
    format_preference_summary,
    recommend,
)
from .store import Store, pending_action_identity
from .telegram import (
    ActionName,
    TelegramClient,
    cancel_confirmation_keyboard,
    help_message,
    live_query_keyboard,
    memory_clear_confirmation_keyboard,
    parse_action_callback,
    parse_live_query_callback,
    proposal_message,
    replace_confirmation_keyboard,
)
from .doctor import run_doctor


LOG = logging.getLogger("kulina")
TELEGRAM_UPDATE_MAX_ATTEMPTS = 3
LIVE_QUERY_TTL_HOURS = 24


class DurableReplyPending(RuntimeError):
    """A reply is persisted but Telegram has not accepted it yet."""


def next_monday(today: date) -> date:
    delta = (7 - today.weekday()) % 7
    if delta == 0:
        delta = 7
    return today + timedelta(days=delta)


def next_workweek(today: date) -> list[date]:
    monday = next_monday(today)
    return [monday + timedelta(days=offset) for offset in range(5)]


class WorkerLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self) -> "WorkerLock":
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.handle = self.path.open("a+")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.handle.close()
            raise RuntimeError("Another Kulina worker is active")
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if self.handle:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()


class Workflow:
    def __init__(self, config: Config, store: Store):
        self.config = config
        self.store = store
        token, user_id, chat_id = telegram_credentials()
        self.telegram = TelegramClient(token, user_id, chat_id)
        self.portal = PortalClient(config)
        self.driver = KulinaDriver(self.portal, config)
        self.zone = ZoneInfo(config.timezone)
        self._active_update_id: int | None = None
        self._active_reply_sequence = 0
        self._active_live_query_key: str | None = None

    def _capture_failure(self, run_id: str) -> None:
        directory = self.config.artifacts_dir / run_id
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            tree, _ = self.portal.state()
            state_path = directory / "a11y.txt"
            state_path.write_text(tree)
            state_path.chmod(0o600)
            screenshot_path = directory / "screen.png"
            screenshot_path.write_bytes(self.portal.screenshot())
            screenshot_path.chmod(0o600)
        except Exception:
            LOG.exception("Unable to capture failure diagnostics")

    def _prune_artifacts(self) -> None:
        cutoff = time.time() - self.config.artifact_retention_days * 86_400
        if not self.config.artifacts_dir.exists():
            return
        for directory in self.config.artifacts_dir.iterdir():
            if not directory.is_dir() or directory.stat().st_mtime >= cutoff:
                continue
            for child in directory.iterdir():
                if child.is_file():
                    child.unlink()
            try:
                directory.rmdir()
            except OSError:
                LOG.warning("Could not remove old artifact directory %s", directory)

    def preflight(self, *, notify: bool = True) -> bool:
        # Reuse the daemon's already-loaded Telegram credentials. The login
        # Keychain may lock after startup, but that must not make a healthy
        # long-running bot fail its Friday preflight.
        result = run_doctor(self.config, telegram_client=self.telegram)
        if not result["overall_healthy"]:
            if notify:
                self.telegram.send_message(
                    "🛑 Friday Kulina preflight failed. No proposal or order will run "
                    "until the Mac/iPhone checks recover."
                )
            return False
        profile_expiry = result["portal_supervisor"].get("profile_expires_at")
        if profile_expiry:
            expiry = datetime.fromisoformat(str(profile_expiry).replace("Z", "+00:00"))
            remaining = expiry - datetime.now(expiry.tzinfo)
            if remaining <= timedelta(hours=48):
                self.telegram.send_message(
                    "⚠️ iPhone automation provisioning expires at "
                    f"{expiry.astimezone(self.zone).strftime('%a %d %b %H:%M WIB')}. "
                    "Renew ios-portal while physically present."
                )
        return True

    def _daily_preflight(self, date_key: str) -> bool:
        alert_key = f"preflight_alert:{date_key}"
        healthy = self.preflight(
            notify=self.store.meta_get(alert_key) is None,
        )
        self.store.meta_set("last_preflight", date_key)
        self.store.meta_set(
            "last_preflight_ok",
            date_key if healthy else f"failed:{date_key}",
        )
        if not healthy:
            self.store.meta_set(alert_key, "sent")
        return healthy

    def collect(self, *, send: bool) -> Proposal | None:
        audit("workflow.collect.started", send=send)
        target_dates = next_workweek(datetime.now(self.zone).date())
        scheduled_statuses = {"scheduled", "terjadwal", "paid", "dibayar"}
        candidates: dict[date, list[MenuCandidate]] = {}
        catalog_failures: dict[date, Exception] = {}
        history_warning: str | None = None
        with self.driver.read_session():
            try:
                history_capture = self._capture_verified_history_in_session(
                    source="weekly_scan"
                )
                if history_capture and not history_capture["complete"]:
                    history_warning = (
                        "⚠️ The 12-week order-history scan reached its safety "
                        "limit; verified captured items were kept, but coverage "
                        "is partial."
                    )
            except Exception:
                LOG.warning("Weekly history refresh failed", exc_info=True)
                history_warning = (
                    "⚠️ The 12-week order-history refresh failed; recommendations "
                    "use the last verified local history."
                )
            active, orders_snapshot = self._capture_active_orders_in_session(
                source="weekly_scan",
                requested_dates=target_dates,
            )
            candidates, _menu_snapshots, catalog_failures = (
                self._capture_menu_offers_in_session(
                    target_dates,
                    source="weekly_scan",
                    operation_id=(
                        f"weekly:{target_dates[0].isoformat()}"
                    ),
                )
            )

        scheduled = {
            order.delivery_date
            for order in active
            if order.status.casefold() in scheduled_statuses
        }
        missing = [item for item in target_dates if item not in scheduled]
        blocking_failures = [
            item for item in missing if item in catalog_failures
        ]
        if blocking_failures:
            audit("workflow.collect.failed", reason="menu_capture", missing_dates=[item.isoformat() for item in blocking_failures])
            raise RecommendationError(
                "Live menu capture failed for missing order dates: "
                + ", ".join(item.isoformat() for item in blocking_failures)
            )

        coverage_warning = (
            "⚠️ Menu memory was not refreshed for "
            + ", ".join(
                item.strftime("%A, %d %b %Y")
                for item in sorted(catalog_failures)
            )
            + "; any older remembered catalogs were preserved."
            if catalog_failures
            else None
        )
        unavailable_dates = [
            item for item in missing if not candidates.get(item)
        ]
        unavailable_warning = (
            "ℹ️ Kulina did not offer a menu for "
            + ", ".join(
                item.strftime("%A, %d %b %Y")
                for item in unavailable_dates
            )
            + "; that date was skipped."
            if unavailable_dates
            else None
        )
        if history_warning:
            coverage_warning = (
                history_warning
                if not coverage_warning
                else history_warning + "\n" + coverage_warning
            )
        if unavailable_warning:
            coverage_warning = (
                unavailable_warning
                if not coverage_warning
                else coverage_warning + "\n" + unavailable_warning
            )
        proposal = self._collect_for_dates(
            target_dates,
            active,
            candidates={item: candidates[item] for item in missing},
            send=send,
            coverage_warning=coverage_warning,
        )
        if proposal is None and send:
            answer = (
                "ℹ️ Kulina did not offer menus for the remaining unscheduled "
                "date(s), so no plan was created.\n\n"
                if unavailable_dates
                else "✅ All next-week weekdays already have active Kulina orders. "
                "No action taken.\n\n"
            ) + format_active_orders(
                    active,
                    target_dates,
                    duplicate_safe=True,
                    source_label=format_evidence_source(
                        live=True,
                        captured_at=str(orders_snapshot["captured_at"]),
                        subject="Kulina Orders",
                        timezone_name=self.config.timezone,
                    ),
                )
            if coverage_warning:
                answer += "\n\n" + coverage_warning
            self.telegram.send_message(answer)
        audit("workflow.collect.completed", run_id=proposal.run_id if proposal else None)
        return proposal

    def _candidate_snapshot(
        self,
        target_dates: list[date] | tuple[date, ...],
        active: list[ActiveOrder],
    ) -> dict[date, list[MenuCandidate]]:
        scheduled = {
            order.delivery_date
            for order in active
            if order.status.casefold()
            in {"scheduled", "terjadwal", "paid", "dibayar"}
        }
        missing = [item for item in target_dates if item not in scheduled]
        return self.driver.collect_candidates(missing) if missing else {}

    def _proposal_run_id(
        self,
        target_dates: list[date] | tuple[date, ...],
    ) -> str:
        active_update_id = getattr(self, "_active_update_id", None)
        source = (
            f"telegram-update:{active_update_id}"
            if active_update_id is not None
            else "weekly:" + min(target_dates).isoformat()
        )
        dates = ",".join(item.isoformat() for item in target_dates)
        digest = hashlib.sha256(f"{source}\0{dates}".encode()).hexdigest()
        return f"run_{digest[:24]}"

    def _collect_for_dates(
        self,
        target_dates: list[date] | tuple[date, ...],
        active: list[ActiveOrder],
        *,
        candidates: dict[date, list[MenuCandidate]] | None = None,
        send: bool,
        reply_to_message_id: int | None = None,
        coverage_warning: str | None = None,
    ) -> Proposal | None:
        now = datetime.now(self.zone)
        scheduled = {
            order.delivery_date
            for order in active
            if order.status.casefold()
            in {"scheduled", "terjadwal", "paid", "dibayar"}
        }
        missing = [item for item in target_dates if item not in scheduled]
        if not missing:
            return None
        run_id = self._proposal_run_id(target_dates) if send else uuid.uuid4().hex
        existing = self.store.get(run_id) if send else None
        if existing:
            proposal = self.store.proposal(run_id)
            text, keyboard = proposal_message(
                proposal,
                source_label=format_evidence_source(
                    live=False,
                    captured_at=proposal.created_at,
                    subject="proposal menu inventory",
                    timezone_name=self.config.timezone,
                ),
            )
            if coverage_warning:
                text += "\n\n" + coverage_warning
            message_id = self._reply(
                text,
                reply_to_message_id,
                reply_markup=keyboard,
                parse_mode="HTML",
                metadata={
                    "run_id": proposal.run_id,
                    "kind": "proposal",
                    "intent": IntentName.RECOMMENDATION.value,
                    "read_mode": ReadMode.MEMORY.value,
                    "dates": [
                        item.delivery_date.isoformat()
                        for item in proposal.recommendations
                    ],
                    "resolved_entities": self._proposal_entities(proposal),
                },
                projection={"run_id": proposal.run_id},
            )
            self.store.update_run(
                run_id,
                str(existing["status"]),
                telegram_message_id=message_id,
            )
            return proposal
        if candidates is None:
            candidates = self.driver.collect_candidates(missing)
        if set(candidates) != set(missing):
            raise RecommendationError(
                "Live candidate snapshot did not cover exactly the missing dates"
            )
        eligible = {
            day: [
                candidate
                for candidate in values
                if candidate.price <= self.config.max_daily_price
            ]
            for day, values in candidates.items()
            if values
        }
        insufficient = [day for day, values in eligible.items() if len(values) < 2]
        if insufficient:
            raise RecommendationError(
                "Fewer than two eligible menus for "
                + ", ".join(item.isoformat() for item in insufficient)
            )
        if not eligible:
            return None
        history_inputs = self.store.verified_history(
            now=now,
            weeks=self.config.history_weeks,
        )
        recommendations, recommender_name = recommend(
            self.config,
            eligible,
            history_inputs,
            self.store.recommendation_preferences(),
        )
        proposal = Proposal(
            run_id=run_id,
            created_at=now,
            expires_at=now + timedelta(hours=self.config.approval_ttl_hours),
            recommendations=recommendations,
            candidates=tuple(
                candidate for values in eligible.values() for candidate in values
            ),
            skipped_dates=tuple(sorted(scheduled & set(target_dates))),
            recommender=recommender_name,
            history_summary=format_history_summary(history_inputs),
        )
        if send:
            current = self.store.current()
            self.store.put_proposal(proposal)
            if current:
                self.store.update_run(current["run_id"], "superseded")
            text, keyboard = proposal_message(
                proposal,
                source_label=format_evidence_source(
                    live=True,
                    captured_at=proposal.created_at,
                    subject="proposal menu inventory",
                    timezone_name=self.config.timezone,
                ),
            )
            if coverage_warning:
                text += "\n\n" + coverage_warning
            message_id = self._reply(
                text,
                reply_to_message_id,
                reply_markup=keyboard,
                parse_mode="HTML",
                metadata={
                    "run_id": proposal.run_id,
                    "kind": "proposal",
                    "intent": IntentName.RECOMMENDATION.value,
                    "read_mode": ReadMode.LIVE.value,
                    "dates": [
                        item.delivery_date.isoformat()
                        for item in proposal.recommendations
                    ],
                    "resolved_entities": self._proposal_entities(proposal),
                },
                projection={"run_id": proposal.run_id},
            )
            self.store.update_run(
                proposal.run_id,
                "awaiting_approval",
                telegram_message_id=message_id,
            )
        return proposal

    def _expire_if_needed(self, row: dict[str, object]) -> bool:
        expires = datetime.fromisoformat(str(row["expires_at"]))
        if datetime.now(self.zone) <= expires:
            return False
        self.store.update_run(str(row["run_id"]), "expired")
        self.telegram.send_message("⌛ The Kulina proposal expired. Nothing was ordered.")
        return True

    def _execute(self, run_id: str) -> None:
        audit("workflow.checkout.started", run_id=run_id)
        proposal = self.store.proposal(run_id)
        proposal_dates = tuple(
            sorted(
                {
                    recommendation.delivery_date
                    for recommendation in proposal.recommendations
                }
            )
        )
        if not self.config.live_ordering_enabled:
            self.store.update_run(run_id, "blocked")
            self.telegram.send_message(
                "🧪 Approval verified, but live ordering is still disabled during qualification. "
                "Nothing was added or paid."
            )
            return
        self.store.update_run(run_id, "executing")
        try:
            selected, skipped, order_id = self.driver.execute_proposal(proposal)
        except Exception as error:
            audit("workflow.checkout.failed", run_id=run_id, error=type(error).__name__)
            LOG.exception("Live execution failed")
            self._capture_failure(run_id)
            self._invalidate_action_memory(proposal_dates)
            self.store.update_run(
                run_id,
                "failed",
                error=f"{type(error).__name__}: {str(error)[:300]}",
            )
            self.telegram.send_message(
                "🛑 Kulina ordering stopped without a verified final outcome. "
                f"Reason: {type(error).__name__}. Saved Orders/menu state was "
                "invalidated; check Kulina live before trying again."
            )
            return

        # execute_proposal returned a verified terminal result. From here onward,
        # bookkeeping failures must never cause a retry of a payment.
        self.store.update_run(run_id, "completed")
        audit("workflow.checkout.completed", run_id=run_id, order_id=order_id or None, selected_count=len(selected), skipped_count=len(skipped))
        bookkeeping_errors: list[str] = []
        if order_id:
            try:
                self.store.add_verified_order(
                    order_id,
                    datetime.now(self.zone),
                    selected,
                    source=f"verified_checkout:{run_id}",
                )
            except Exception as error:
                LOG.exception("Unable to save verified recommendation history")
                bookkeeping_errors.append(type(error).__name__)
            for candidate in selected:
                try:
                    self.store.add_history(
                        candidate.delivery_date.isoformat(),
                        candidate.name,
                        candidate.vendor,
                        candidate.price,
                        run_id,
                    )
                except Exception as error:
                    LOG.exception("Unable to save completed order history")
                    bookkeeping_errors.append(type(error).__name__)
        try:
            self._put_receipt_memory(
                operation_id=run_id,
                order_id=order_id,
                selected=selected,
                skipped=skipped,
            )
        except Exception as error:
            LOG.exception("Unable to save verified order receipt")
            bookkeeping_errors.append(type(error).__name__)
        orders_refreshed = self._refresh_orders_after_action(
            proposal_dates,
            source="post_order",
        )
        if not orders_refreshed:
            bookkeeping_errors.append("OrdersRefreshFailed")

        if order_id:
            lines = [
                "✅ Kulina order completed",
                f"Order ID: {order_id}",
                *[
                    f"{item.delivery_date.strftime('%a %d %b')}: {item.name}"
                    for item in selected
                ],
            ]
            if skipped:
                lines.append(
                    "Skipped: "
                    + ", ".join(item.strftime("%a %d %b") for item in skipped)
                )
        else:
            lines = [
                "ℹ️ No payment was needed. All approved dates were already ordered "
                "or both shown choices were unavailable."
            ]
        if bookkeeping_errors:
            lines.append(
                "⚠️ The action result is terminal, but some local memory/audit "
                "bookkeeping needs review: "
                + ", ".join(bookkeeping_errors)
            )
        self.telegram.send_message("\n".join(lines))

    def _reply(
        self,
        text: str,
        reply_to_message_id: int | None = None,
        *,
        reply_markup: dict[str, object] | None = None,
        parse_mode: str | None = None,
        metadata: dict[str, object] | None = None,
        projection: dict[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        sequence = getattr(self, "_active_reply_sequence", 0)
        active_update_id = getattr(self, "_active_update_id", None)
        self._active_reply_sequence = sequence + 1
        durable_key = idempotency_key or (
            f"telegram:update:{active_update_id}:reply:{sequence}"
            if active_update_id is not None
            else f"telegram:assistant:{uuid.uuid4().hex}"
        )
        payload: dict[str, object] = {
            "text": text,
            "reply_markup": reply_markup,
            "parse_mode": parse_mode,
            "reply_to_message_id": reply_to_message_id,
            "conversation_metadata": metadata,
            "projection": projection,
        }
        outbox_id = self.store.enqueue_outbox(
            durable_key,
            "send_message",
            payload,
        )
        active_live_query_key = getattr(
            self,
            "_active_live_query_key",
            None,
        )
        if (
            active_live_query_key
            and isinstance(metadata, dict)
            and (
                metadata.get("requested_read_mode")
                or metadata.get("read_mode")
            )
            == ReadMode.LIVE.value
        ):
            live_query = self.store.live_query(active_live_query_key)
            if live_query and str(live_query["status"]) == "running":
                evidence_ids = [
                    str(item)
                    for item in metadata.get("evidence_ids", [])
                    if item
                ]
                live_evidence_ids = [
                    str(item)
                    for item in metadata.get("live_evidence_ids", [])
                    if item
                ]
                memory_evidence_ids = [
                    str(item)
                    for item in metadata.get("memory_evidence_ids", [])
                    if item
                ]
                derived_evidence_ids = [
                    str(item)
                    for item in metadata.get("derived_evidence_ids", [])
                    if item
                ]
                self.store.complete_live_query(
                    active_live_query_key,
                    snapshot_id=(
                        live_evidence_ids[0]
                        if len(live_evidence_ids) == 1
                        else None
                    ),
                    result={
                        "rendered_answer": text,
                        "outbox_id": outbox_id,
                        "evidence_ids": evidence_ids,
                        "live_evidence_ids": live_evidence_ids,
                        "memory_evidence_ids": memory_evidence_ids,
                        "derived_evidence_ids": derived_evidence_ids,
                        "intent": metadata.get("intent"),
                        "dates": metadata.get("dates", []),
                        "requested_read_mode": ReadMode.LIVE.value,
                        "live_succeeded": metadata.get(
                            "live_succeeded",
                            False,
                        )
                        is True,
                        "result_sources": metadata.get(
                            "result_sources",
                            [],
                        ),
                    },
                )
        existing = self.store.outbox(outbox_id)
        was_sent = bool(existing and existing["status"] == "sent")
        if not was_sent:
            try:
                self._flush_outbox()
            except Exception as error:
                raise DurableReplyPending(
                    "Telegram reply is durably queued but not delivered yet"
                ) from error
        delivered = self.store.outbox(outbox_id)
        if not delivered or delivered["status"] != "sent":
            raise DurableReplyPending(
                "Telegram reply is durably queued but not delivered yet"
            )
        message_id = int(delivered["telegram_message_id"] or 0)
        if not was_sent:
            delivered_payload = delivered["payload"]
            self.store.add_conversation_turn(
                "assistant",
                str(delivered_payload["text"]),
                telegram_message_id=message_id or None,
                metadata=delivered_payload.get("conversation_metadata"),
            )
        return message_id

    def _flush_outbox(self) -> int:
        """Deliver ready Telegram responses persisted in SQLite."""
        sent = 0
        while (outgoing := self.store.claim_outbox()) is not None:
            outbox_id = int(outgoing["outbox_id"])
            audit("workflow.outbox.started", outbox_id=outbox_id, method=str(outgoing["method"]))
            try:
                if outgoing["method"] != "send_message":
                    raise RuntimeError(
                        f"Unsupported Telegram outbox method: {outgoing['method']}"
                    )
                payload = outgoing["payload"]
                message_id = self.telegram.send_message(
                    str(payload["text"]),
                    reply_markup=payload.get("reply_markup"),
                    parse_mode=payload.get("parse_mode"),
                    reply_to_message_id=payload.get("reply_to_message_id"),
                )
                self.store.complete_outbox(
                    outbox_id,
                    message_id,
                    projection=payload.get("projection"),
                )
                sent += 1
                audit("workflow.outbox.completed", outbox_id=outbox_id, telegram_message_id=message_id)
            except Exception as error:
                audit("workflow.outbox.failed", outbox_id=outbox_id, error=type(error).__name__)
                attempts = int(outgoing.get("attempts", 1))
                retry_at = datetime.now(timezone.utc) + timedelta(
                    seconds=min(60, 2 ** min(attempts, 5))
                )
                self.store.fail_outbox(
                    outbox_id,
                    f"{type(error).__name__}: {str(error)[:300]}",
                    retry_at,
                )
                raise
        return sent

    @staticmethod
    def _active_order_payload(order: ActiveOrder) -> dict[str, object]:
        return {
            "delivery_date": order.delivery_date.isoformat(),
            "menu_name": order.menu_name,
            "status": order.status,
        }

    def _put_active_orders_memory(
        self,
        active: list[ActiveOrder],
        *,
        source: str,
        requested_dates: tuple[date, ...] | list[date] = (),
        captured_at: datetime | None = None,
        capture_id: str | None = None,
    ) -> dict[str, object]:
        observed = captured_at or datetime.now(timezone.utc)
        snapshot_id = self.store.put_snapshot(
            "orders",
            active_orders_payload(active),
            source=source,
            captured_at=observed,
            expires_at=observed
            + timedelta(seconds=self.config.live_snapshot_ttl_seconds),
            scope="active_schedule",
            capture_id=capture_id,
            complete=True,
            locale="id-ID",
            provenance={
                "requested_dates": [
                    item.isoformat() for item in requested_dates
                ],
                "coverage": "complete_active_orders_schedule",
                "all_active_orders": True,
            },
        )
        self.store.meta_set("memory_invalidated:orders:active_schedule", "")
        snapshot = self.store.latest_memory_snapshot(
            "orders",
            scope="active_schedule",
        )
        if snapshot is None or snapshot["snapshot_id"] != snapshot_id:
            raise RuntimeError("Saved Orders memory could not be reloaded")
        return snapshot

    def _capture_active_orders_in_session(
        self,
        *,
        source: str,
        requested_dates: tuple[date, ...] | list[date] = (),
    ) -> tuple[list[ActiveOrder], dict[str, object]]:
        capture_id = self.store.start_capture_session(
            "orders",
            scope="active_schedule",
            source=source,
            locale="id-ID",
            provenance={
                "requested_dates": [
                    item.isoformat() for item in requested_dates
                ],
                "coverage_contract": "complete_active_orders_schedule",
            },
        )
        try:
            active = self.driver.active_orders()
            snapshot = self._put_active_orders_memory(
                active,
                source=source,
                requested_dates=requested_dates,
                capture_id=capture_id,
            )
            return active, snapshot
        except Exception as error:
            self.store.complete_capture_session(
                capture_id,
                complete=False,
                status="failed",
                error=f"{type(error).__name__}: {str(error)[:1000]}",
            )
            raise

    def _read_active_orders(
        self,
        *,
        source: str = "explicit_live",
        requested_dates: tuple[date, ...] | list[date] = (),
    ) -> list[ActiveOrder]:
        with self.driver.read_session():
            active, _snapshot = self._capture_active_orders_in_session(
                source=source,
                requested_dates=requested_dates,
            )
        return active

    def _put_transactions_memory(
        self,
        transactions,
        *,
        source: str,
        captured_at: datetime | None = None,
        capture_id: str | None = None,
        complete: bool = True,
    ) -> dict[str, object]:
        observed = captured_at or datetime.now(timezone.utc)
        snapshot_id = self.store.put_snapshot(
            "transactions",
            {"items": [transaction_payload(item) for item in transactions]},
            source=source,
            captured_at=observed,
            expires_at=observed
            + timedelta(seconds=self.config.live_snapshot_ttl_seconds),
            scope="recent_visible",
            capture_id=capture_id,
            complete=complete,
            locale="id-ID",
            provenance={
                "coverage": (
                    f"rolling_{self.config.history_weeks}_week_transaction_cards"
                ),
                "date_semantics": "purchase_date",
            },
        )
        snapshot = self.store.latest_memory_snapshot(
            "transactions",
            scope="recent_visible",
        )
        if snapshot is None or snapshot["snapshot_id"] != snapshot_id:
            raise RuntimeError("Saved Transactions memory could not be reloaded")
        return snapshot

    def _capture_verified_history_in_session(
        self,
        *,
        source: str,
    ) -> dict[str, object] | None:
        reader = getattr(self.driver, "transaction_history", None)
        if reader is None:
            return None
        observed = datetime.now(timezone.utc)
        cutoff = datetime.now(self.zone) - timedelta(
            weeks=self.config.history_weeks
        )
        scope = f"rolling_{self.config.history_weeks}_weeks"
        capture_id = self.store.start_capture_session(
            "order_history",
            scope=scope,
            source=source,
            locale="id-ID",
            provenance={
                "coverage": "transaction_cards_scrolled_to_cutoff_or_boundary",
                "cutoff": cutoff.isoformat(),
                "date_semantics": "purchase_date",
            },
        )
        try:
            transactions, complete = reader(cutoff)
            item_count = self.store.upsert_transaction_history(
                transactions,
                source=source,
                capture_id=capture_id,
            )
            snapshot_id = self.store.put_snapshot(
                "order_history",
                {
                    "transaction_count": len(transactions),
                    "verified_item_count": item_count,
                    "cutoff": cutoff.isoformat(),
                },
                source=source,
                captured_at=observed,
                expires_at=None,
                scope=scope,
                capture_id=capture_id,
                complete=complete,
                locale="id-ID",
                provenance={
                    "coverage": (
                        "complete_to_cutoff_or_visible_boundary"
                        if complete
                        else "partial_max_swipes_reached"
                    ),
                    "cutoff": cutoff.isoformat(),
                    "date_semantics": "purchase_date",
                },
            )
            self.store.complete_capture_session(
                capture_id,
                complete=complete,
                observed_at=observed,
                status="completed" if complete else "partial",
            )
            return {
                "snapshot_id": snapshot_id,
                "capture_id": capture_id,
                "complete": complete,
                "transaction_count": len(transactions),
                "verified_item_count": item_count,
            }
        except Exception as error:
            self.store.complete_capture_session(
                capture_id,
                complete=False,
                status="failed",
                error=f"{type(error).__name__}: {str(error)[:1000]}",
            )
            raise

    def _read_transactions(self, *, source: str = "explicit_live"):
        with self.driver.read_session():
            capture_id = self.store.start_capture_session(
                "transactions",
                scope="recent_visible",
                source=source,
                locale="id-ID",
                provenance={
                    "coverage": (
                        f"rolling_{self.config.history_weeks}_week_transaction_cards"
                    ),
                    "date_semantics": "purchase_date",
                },
            )
            try:
                history_reader = getattr(
                    self.driver, "transaction_history", None
                )
                if history_reader is None:
                    transactions = self.driver.transactions()
                    history_complete = True
                else:
                    cutoff = datetime.now(self.zone) - timedelta(
                        weeks=self.config.history_weeks
                    )
                    transactions, history_complete = history_reader(cutoff)
                    self.store.upsert_transaction_history(
                        transactions,
                        source=source,
                        capture_id=capture_id,
                    )
                self._put_transactions_memory(
                    transactions,
                    source=source,
                    capture_id=capture_id,
                    complete=history_complete,
                )
                if not history_complete:
                    raise RuntimeError(
                        "Transaction history did not reach the 12-week cutoff "
                        "or visible-list boundary"
                    )
            except Exception as error:
                self.store.complete_capture_session(
                    capture_id,
                    complete=False,
                    status="failed",
                    error=f"{type(error).__name__}: {str(error)[:1000]}",
                )
                raise
        return transactions

    def _put_menu_offers_memory(
        self,
        delivery_date: date,
        candidates: list[MenuCandidate],
        *,
        source: str,
        captured_at: datetime | None = None,
        operation_id: str | None = None,
        capture_id: str | None = None,
    ) -> dict[str, object]:
        observed = captured_at or datetime.now(timezone.utc)
        snapshot_id = self.store.put_snapshot(
            "menu_offers",
            menu_candidates_payload(candidates),
            source=source,
            captured_at=observed,
            expires_at=observed
            + timedelta(seconds=self.config.live_snapshot_ttl_seconds),
            scope=delivery_date.isoformat(),
            capture_id=capture_id,
            complete=True,
            locale="id-ID",
            provenance={
                "delivery_date": delivery_date.isoformat(),
                "semantic_date_verified": True,
                "operation_id": operation_id,
            },
        )
        self.store.meta_set(
            f"memory_invalidated:menu_offers:{delivery_date.isoformat()}",
            "",
        )
        snapshot = self.store.latest_memory_snapshot(
            "menu_offers",
            scope=delivery_date.isoformat(),
        )
        if snapshot is None or snapshot["snapshot_id"] != snapshot_id:
            raise RuntimeError("Saved menu-offer memory could not be reloaded")
        return snapshot

    def _capture_menu_offers_in_session(
        self,
        dates: tuple[date, ...] | list[date],
        *,
        source: str,
        operation_id: str,
    ) -> tuple[
        dict[date, list[MenuCandidate]],
        dict[date, dict[str, object]],
        dict[date, Exception],
    ]:
        captured_by_date: dict[date, list[MenuCandidate]] = {}
        snapshots: dict[date, dict[str, object]] = {}
        failures: dict[date, Exception] = {}
        for delivery_date in dates:
            capture_id = self.store.start_capture_session(
                "menu_offers",
                scope=delivery_date.isoformat(),
                source=source,
                locale="id-ID",
                provenance={
                    "delivery_date": delivery_date.isoformat(),
                    "semantic_date_verified": False,
                    "operation_id": operation_id,
                },
            )
            try:
                captured = self.driver.collect_candidates([delivery_date])
                if set(captured) != {delivery_date}:
                    raise RecommendationError(
                        "Live candidate snapshot did not cover exactly "
                        f"{delivery_date.isoformat()}"
                    )
                candidates = captured[delivery_date]
                if any(
                    candidate.delivery_date != delivery_date
                    for candidate in candidates
                ):
                    raise RecommendationError(
                        "Live candidate snapshot contained a menu "
                        f"for the wrong delivery date: {delivery_date.isoformat()}"
                    )
                captured_by_date[delivery_date] = candidates
                snapshots[delivery_date] = self._put_menu_offers_memory(
                    delivery_date,
                    candidates,
                    source=source,
                    operation_id=operation_id,
                    capture_id=capture_id,
                )
            except Exception as error:
                self.store.complete_capture_session(
                    capture_id,
                    complete=False,
                    status="failed",
                    error=f"{type(error).__name__}: {str(error)[:1000]}",
                )
                failures[delivery_date] = error
                LOG.warning(
                    "Menu capture failed for %s; older memory was preserved",
                    delivery_date.isoformat(),
                    exc_info=True,
                )
        return captured_by_date, snapshots, failures

    def _put_menu_detail_memory(
        self,
        detail,
        candidate: MenuCandidate,
        *,
        source: str,
        captured_at: datetime | None = None,
        capture_id: str | None = None,
    ) -> dict[str, object]:
        observed = captured_at or datetime.now(timezone.utc)
        scope = (
            f"{candidate.delivery_date.isoformat()}:{candidate.candidate_id}"
        )
        snapshot_id = self.store.put_snapshot(
            "menu_detail",
            menu_detail_payload(detail),
            source=source,
            captured_at=observed,
            expires_at=observed
            + timedelta(seconds=self.config.live_snapshot_ttl_seconds),
            scope=scope,
            capture_id=capture_id,
            complete=True,
            locale="id-ID",
            provenance={
                "delivery_date": candidate.delivery_date.isoformat(),
                "candidate_id": candidate.candidate_id,
                "semantic_date_verified": True,
            },
        )
        snapshot = self.store.latest_memory_snapshot(
            "menu_detail",
            scope=scope,
        )
        if snapshot is None or snapshot["snapshot_id"] != snapshot_id:
            raise RuntimeError("Saved menu-detail memory could not be reloaded")
        return snapshot

    def _put_receipt_memory(
        self,
        *,
        operation_id: str,
        order_id: str | None,
        selected: tuple[MenuCandidate, ...] = (),
        skipped: tuple[date, ...] = (),
        action_type: str = "order",
        result: object | None = None,
    ) -> str:
        captured_at = datetime.now(timezone.utc)
        return self.store.put_snapshot(
            "receipt",
            {
                "operation_id": operation_id,
                "action_type": action_type,
                "order_id": order_id,
                "selected": [item.to_dict() for item in selected],
                "skipped_dates": [item.isoformat() for item in skipped],
                "result": json.loads(
                    json.dumps(result, ensure_ascii=False, default=str)
                ),
            },
            source="mutation_receipt",
            captured_at=captured_at,
            expires_at=None,
            scope=order_id or operation_id,
            complete=True,
            locale="id-ID",
            provenance={
                "operation_id": operation_id,
                "audit_record": True,
            },
        )

    def _invalidate_memory(
        self,
        kind: str,
        scope: str,
        *,
        captured_at: datetime | None = None,
    ) -> None:
        self.store.meta_set(
            f"memory_invalidated:{kind}:{scope}",
            (captured_at or datetime.now(timezone.utc)).isoformat(),
        )

    def _invalidate_action_memory(
        self,
        dates: tuple[date, ...] | list[date],
    ) -> None:
        invalidated_at = datetime.now(timezone.utc)
        self._invalidate_memory(
            "orders",
            "active_schedule",
            captured_at=invalidated_at,
        )
        for delivery_date in dates:
            self._invalidate_memory(
                "menu_offers",
                delivery_date.isoformat(),
                captured_at=invalidated_at,
            )

    def _refresh_orders_after_action(
        self,
        dates: tuple[date, ...] | list[date],
        *,
        source: str,
    ) -> bool:
        try:
            self._capture_active_orders_in_session(
                source=source,
                requested_dates=dates,
            )
            return True
        except Exception:
            LOG.exception("Post-action Orders observation failed")
            self._invalidate_action_memory(dates)
            return False

    def _latest_memory_snapshot(
        self,
        kind: str,
        *,
        scope: str,
    ) -> dict[str, object] | None:
        snapshot = self.store.latest_memory_snapshot(kind, scope=scope)
        if snapshot is None and scope != "global":
            # Schema-v2 observations were migrated with the legacy global scope.
            snapshot = self.store.latest_memory_snapshot(kind, scope="global")
        if snapshot is None:
            return None
        invalidated = self.store.meta_get(f"memory_invalidated:{kind}:{scope}")
        if invalidated:
            if datetime.fromisoformat(str(snapshot["captured_at"])) <= datetime.fromisoformat(
                invalidated
            ):
                return None
        return snapshot

    def _orders_memory(
        self,
        dates: tuple[date, ...] | list[date] = (),
    ) -> tuple[list[ActiveOrder], dict[str, object]] | None:
        snapshot = self._latest_memory_snapshot(
            "orders",
            scope="active_schedule",
        )
        if snapshot is None:
            return None
        try:
            active = active_orders_from_payload(snapshot["payload"])
            requested = set(dates)
            observed_dates = {item.delivery_date for item in active}
            provenance = snapshot.get("provenance")
            proves_complete_schedule = (
                isinstance(provenance, dict)
                and (
                    provenance.get("all_active_orders") is True
                    or provenance.get("coverage")
                    == "complete_active_orders_schedule"
                )
            )
            if (
                requested - observed_dates
                or (not requested and not active)
            ) and not proves_complete_schedule:
                return None
            return active, snapshot
        except (KeyError, TypeError, ValueError):
            LOG.warning("Ignoring corrupt Orders memory snapshot", exc_info=True)
            return None

    def _transactions_memory(
        self,
        *,
        order_id: str | None = None,
        dates: tuple[date, ...] | list[date] = (),
    ):
        snapshot = self._latest_memory_snapshot(
            "transactions",
            scope="recent_visible",
        )
        if snapshot is None:
            return None
        try:
            transactions = transactions_from_payload(snapshot["payload"])
            provenance = snapshot.get("provenance")
            proves_visible_list = (
                isinstance(provenance, dict)
                and provenance.get("coverage")
                in {
                    "recent_visible_transaction_cards",
                    f"rolling_{self.config.history_weeks}_week_transaction_cards",
                }
            )
            has_match = any(
                (
                    not order_id
                    or item.transaction_id.casefold()
                    == order_id.casefold()
                )
                and (
                    not dates
                    or (
                        item.created_at is not None
                        and item.created_at.astimezone(self.zone).date()
                        in set(dates)
                    )
                )
                for item in transactions
            )
            if (
                (order_id or dates) and not has_match
                or (not order_id and not dates and not transactions)
            ) and not proves_visible_list:
                return None
            return transactions, snapshot
        except (KeyError, TypeError, ValueError):
            LOG.warning("Ignoring corrupt Transactions memory snapshot", exc_info=True)
            return None

    def _proposal_offer_memory(
        self,
        delivery_date: date,
    ) -> tuple[list[MenuCandidate], dict[str, object]] | None:
        rows = self.store.connection.execute(
            """
            SELECT run_id,created_at,proposal_json FROM runs
            ORDER BY created_at DESC LIMIT 100
            """
        ).fetchall()
        invalidated = self.store.meta_get(
            f"memory_invalidated:menu_offers:{delivery_date.isoformat()}"
        )
        invalidated_at = (
            datetime.fromisoformat(invalidated) if invalidated else None
        )
        for row in rows:
            try:
                proposal = Proposal.from_dict(json.loads(row["proposal_json"]))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
            candidates = [
                item
                for item in proposal.candidates
                if item.delivery_date == delivery_date
            ]
            if not candidates:
                continue
            captured_at = proposal.created_at
            comparable = (
                captured_at.replace(tzinfo=self.zone)
                if captured_at.tzinfo is None
                else captured_at
            ).astimezone(timezone.utc)
            if invalidated_at and comparable <= invalidated_at.astimezone(
                timezone.utc
            ):
                continue
            return candidates, {
                "snapshot_id": f"proposal:{proposal.run_id}",
                "capture_id": f"proposal:{proposal.run_id}",
                "kind": "menu_offers",
                "scope": delivery_date.isoformat(),
                "source": "legacy_proposal",
                "captured_at": captured_at.isoformat(),
                "expires_at": proposal.expires_at.isoformat(),
                "complete": 1,
                "payload_schema_version": 1,
                "locale": "id-ID",
                "payload": menu_candidates_payload(candidates),
                "provenance": {
                    "proposal_run_id": proposal.run_id,
                    "legacy_proposal_adapter": True,
                    "semantic_date_verified": True,
                },
            }
        return None

    def _captured_at_utc(
        self,
        observation: dict[str, object],
    ) -> datetime:
        value = datetime.fromisoformat(str(observation["captured_at"]))
        if value.tzinfo is None:
            value = value.replace(tzinfo=self.zone)
        return value.astimezone(timezone.utc)

    def _offers_memory(
        self,
        dates: tuple[date, ...] | list[date],
    ) -> tuple[
        dict[date, list[MenuCandidate]],
        dict[date, dict[str, object]],
        tuple[date, ...],
    ]:
        offers: dict[date, list[MenuCandidate]] = {}
        snapshots: dict[date, dict[str, object]] = {}
        missing: list[date] = []
        for delivery_date in dates:
            snapshot = self._latest_memory_snapshot(
                "menu_offers",
                scope=delivery_date.isoformat(),
            )
            proposal_memory = self._proposal_offer_memory(delivery_date)
            if proposal_memory and (
                snapshot is None
                or self._captured_at_utc(proposal_memory[1])
                > self._captured_at_utc(snapshot)
            ):
                offers[delivery_date] = proposal_memory[0]
                snapshots[delivery_date] = proposal_memory[1]
                continue
            if snapshot is None:
                missing.append(delivery_date)
                continue
            try:
                decoded = menu_candidates_from_payload(snapshot["payload"])
                candidates = decoded.get(delivery_date)
                if candidates is None:
                    raise ValueError("Offer snapshot does not cover its scope")
                offers[delivery_date] = candidates
                snapshots[delivery_date] = snapshot
            except (KeyError, TypeError, ValueError):
                LOG.warning(
                    "Ignoring corrupt menu-offer memory for %s",
                    delivery_date,
                    exc_info=True,
                )
                missing.append(delivery_date)
        return offers, snapshots, tuple(missing)

    def _evidence_label(
        self,
        snapshot: dict[str, object],
        *,
        live: bool,
        subject: str,
    ) -> str:
        label = format_evidence_source(
            live=live,
            captured_at=str(snapshot["captured_at"]),
            subject=subject,
            timezone_name=self.config.timezone,
        )
        kind = snapshot.get("kind")
        scope = snapshot.get("scope")
        if kind and scope:
            attempt = self.store.latest_capture_session(
                str(kind),
                scope=str(scope),
            )
            if (
                attempt
                and not bool(attempt.get("complete"))
                and datetime.fromisoformat(str(attempt["started_at"]))
                > self._captured_at_utc(snapshot)
            ):
                attempted = datetime.fromisoformat(
                    str(attempt["started_at"])
                ).astimezone(self.zone)
                label += (
                    "\n⚠️ COVERAGE — a newer "
                    f"{attempted.strftime('%d %b %Y, %H:%M WIB')} scan "
                    f"{str(attempt.get('status') or 'did not complete')}; "
                    "the last successful observation is shown."
                )
        return label

    def _menu_evidence_label(
        self,
        snapshots: dict[date, dict[str, object]],
        *,
        live: bool,
    ) -> str:
        return "\n".join(
            self._evidence_label(
                snapshot,
                live=live,
                subject=(
                    delivery_date.strftime("%a %d %b")
                    + (
                        " legacy proposal candidates (not a full catalog)"
                        if isinstance(snapshot.get("provenance"), dict)
                        and snapshot["provenance"].get(
                            "legacy_proposal_adapter"
                        )
                        else " menus"
                    )
                ),
            )
            for delivery_date, snapshot in sorted(snapshots.items())
        )

    @staticmethod
    def _live_query_scope(intent: IntentEnvelope) -> str:
        if intent.dates:
            return ",".join(item.isoformat() for item in intent.dates)
        if intent.order_id:
            return intent.order_id
        if intent.menu_name:
            return intent.menu_name
        return "global"

    def _offer_live_check(
        self,
        *,
        turn_id: int,
        intent: IntentEnvelope,
        question: str,
        reply_to_message_id: int | None,
        reason: str,
        resolved_entities: list[dict[str, object]] | None = None,
    ) -> None:
        query_key = f"turn:{turn_id}"
        live_query = self.store.put_live_query(
            query_key,
            intent.intent.value,
            self._live_query_scope(intent),
            {
                "question": question,
                "intent": intent.to_dict(),
                "reply_to_message_id": reply_to_message_id,
                "turn_id": turn_id,
            },
            ttl_hours=LIVE_QUERY_TTL_HOURS,
        )
        expires_at = datetime.fromisoformat(str(live_query["expires_at"]))
        self._reply(
            reason
            + "\n\nThe iPhone was not opened. Tap below or ask with /live "
            "to fetch the latest Kulina state.",
            reply_to_message_id,
            reply_markup=live_query_keyboard(turn_id, expires_at),
            metadata={
                "intent": intent.intent.value,
                "read_mode": ReadMode.MEMORY.value,
                "memory_missing": True,
                "live_query_key": query_key,
                "dates": [item.isoformat() for item in intent.dates],
                "resolved_entities": resolved_entities or [],
            },
        )

    def _memory_overview(self, reply_to_message_id: int | None) -> None:
        rows: list[str] = ["🧠 Local Kulina memory"]
        observations = (
            ("orders", "active_schedule", "Orders"),
            ("transactions", "recent_visible", "Transactions"),
        )
        for kind, scope, label in observations:
            snapshot = self._latest_memory_snapshot(kind, scope=scope)
            if snapshot:
                rows.append(
                    "• "
                    + self._evidence_label(
                        snapshot,
                        live=False,
                        subject=label,
                    )
                )
            else:
                attempt = self.store.latest_capture_session(kind, scope=scope)
                if attempt and not bool(attempt.get("complete")):
                    attempted = datetime.fromisoformat(
                        str(attempt["started_at"])
                    ).astimezone(self.zone)
                    rows.append(
                        f"• {label}: no successful saved scan; last attempt "
                        f"{str(attempt.get('status') or 'incomplete')} at "
                        f"{attempted.strftime('%d %b %Y, %H:%M WIB')}"
                    )
                else:
                    rows.append(f"• {label}: no saved scan")
        menu_rows = self.store.snapshot_observations(
            "menu_offers",
            include_expired=True,
            complete_only=True,
            limit=100,
        )
        latest_by_scope: dict[str, dict[str, object]] = {}
        for row in menu_rows:
            scope = str(row["scope"])
            if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", scope):
                continue
            visible = self._latest_memory_snapshot(
                "menu_offers",
                scope=scope,
            )
            if visible is not None:
                latest_by_scope.setdefault(scope, visible)
        if latest_by_scope:
            dates = ", ".join(
                date.fromisoformat(item).strftime("%a %d %b")
                for item in sorted(latest_by_scope)
            )
            rows.append(f"• Saved menu dates: {dates}")
        else:
            rows.append("• Saved menu dates: none")
        failed_menu_attempts = self.store.connection.execute(
            """
            SELECT scope,MAX(started_at) AS started_at
            FROM capture_sessions
            WHERE kind='menu_offers' AND complete=0
              AND memory_cleared_at IS NULL
            GROUP BY scope
            ORDER BY scope
            """
        ).fetchall()
        failed_scopes: list[str] = []
        for row in failed_menu_attempts:
            scope = str(row["scope"])
            if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", scope):
                continue
            latest = self._latest_memory_snapshot(
                "menu_offers",
                scope=scope,
            )
            if (
                latest is None
                or datetime.fromisoformat(str(row["started_at"]))
                > self._captured_at_utc(latest)
            ):
                failed_scopes.append(scope)
        if failed_scopes:
            rows.append(
                "• Menu coverage gaps: "
                + ", ".join(
                    date.fromisoformat(item).strftime("%a %d %b")
                    for item in failed_scopes
                )
            )
        rows.extend(
            [
                "",
                "Normal read-only questions use this memory without opening the "
                "iPhone. Use /live <question> for a fresh check.",
            ]
        )
        self._reply("\n".join(rows), reply_to_message_id)

    def _prepare_forget_memory(
        self,
        reply_to_message_id: int | None,
    ) -> None:
        request_key = f"forget-memory:{reply_to_message_id or 'manual'}"
        existing = self.store.pending_action_by_idempotency_key(request_key)
        if existing:
            action = existing
        else:
            snapshot_count = int(
                self.store.connection.execute(
                    """
                    SELECT COUNT(*) FROM snapshots
                    WHERE kind IN (
                        'orders','transactions','menu_offers','menu_detail'
                    )
                    """
                ).fetchone()[0]
            )
            expires_at = datetime.now(timezone.utc) + timedelta(
                minutes=self.config.action_confirmation_ttl_minutes
            )
            payload = {
                "snapshot_count": snapshot_count,
                "preserves_audit": True,
            }
            action_id, approval_hash = pending_action_identity(
                "forget_memory",
                payload,
                expires_at,
                request_key,
            )
            action = self.store.put_pending_action(
                action_id,
                "forget_memory",
                approval_hash,
                payload,
                expires_at,
                request_key,
            )
        expires_at = datetime.fromisoformat(str(action["expires_at"]))
        message_id = self._reply(
            "⚠️ Clear scanned Kulina memory?\n"
            f"This will delete {action['payload']['snapshot_count']} saved "
            "Orders, Transactions, menu-offer, and menu-detail observations.\n\n"
            "Operational audit, idempotency records, proposals, order history, "
            "and preferences will remain.",
            reply_to_message_id,
            reply_markup=memory_clear_confirmation_keyboard(
                str(action["action_id"]),
                str(action["approval_hash"]),
                expires_at,
            ),
            metadata={
                "action_id": str(action["action_id"]),
                "action_type": "forget_memory",
            },
            projection={"pending_action_id": str(action["action_id"])},
        )
        self.store.update_pending_action(
            str(action["action_id"]),
            str(action["status"]),
            telegram_message_id=message_id,
        )

    def _handle_live_query_callback(
        self,
        callback: dict[str, object],
        data: str,
    ) -> bool:
        parsed = parse_live_query_callback(data)
        if parsed is None:
            return False
        callback_id = str(callback["id"])
        query_key = f"turn:{parsed.turn_id}"
        row = self.store.live_query(query_key)
        if row is None or parsed.is_expired():
            self.store.expire_live_queries()
            self.telegram.answer_callback(callback_id, "Live-check request expired")
            return True
        if str(row["status"]) == "completed":
            try:
                self._flush_outbox()
            except Exception:
                LOG.warning(
                    "Completed live-check result remains queued",
                    exc_info=True,
                )
            result = row.get("result")
            live_succeeded = (
                isinstance(result, dict)
                and result.get("live_succeeded") is True
            )
            self.telegram.answer_callback(
                callback_id,
                (
                    "Already checked"
                    if live_succeeded
                    else "Already answered; live check did not succeed"
                ),
            )
            return True
        if str(row["status"]) == "failed":
            self.telegram.answer_callback(
                callback_id,
                "Previous check failed; use /live to try again",
            )
            return True
        claimed = self.store.claim_live_query(query_key)
        if claimed is None:
            self.telegram.answer_callback(
                callback_id,
                "Already running or expired",
            )
            return True
        try:
            request = claimed["request"]
            if not isinstance(request, dict):
                raise ValueError("Live-check request payload is not an object")
            stored_intent = request.get("intent")
            if not isinstance(stored_intent, dict):
                raise ValueError("Live-check intent payload is not an object")
            intent_data = dict(stored_intent)
            intent_data["read_mode"] = ReadMode.LIVE.value
            intent = IntentEnvelope.from_dict(intent_data)
            if (
                intent.intent not in READ_ONLY_INTENTS
                or len(intent.dates) > 5
                or intent.needs_clarification
            ):
                raise ValueError(
                    "Saved live-check intent is no longer safe to execute"
                )
            question = request.get("question")
            if not isinstance(question, str) or not question.strip():
                raise ValueError("Saved live-check question is missing")
        except (KeyError, TypeError, ValueError) as error:
            self.store.fail_live_query(
                query_key,
                f"{type(error).__name__}: {str(error)[:300]}",
            )
            self.telegram.answer_callback(
                callback_id,
                "Saved check is invalid; send a new /live request",
            )
            return True
        self.telegram.answer_callback(callback_id, "Checking Kulina live")
        callback_message = callback.get("message")
        callback_message_id = (
            int(callback_message["message_id"])
            if isinstance(callback_message, dict)
            and "message_id" in callback_message
            else None
        )
        try:
            self._active_live_query_key = query_key
            self._answer_question(
                question,
                callback_message_id,
                intent_override=intent,
                record_user=False,
                existing_turn_id=parsed.turn_id,
            )
            latest = self.store.live_query(query_key)
            if latest and str(latest["status"]) != "completed":
                self.store.complete_live_query(
                    query_key,
                    result={
                        "answered": True,
                        "intent": intent.intent.value,
                        "requested_read_mode": ReadMode.LIVE.value,
                        "live_succeeded": False,
                        "result_sources": [],
                        "evidence_ids": [],
                        "live_evidence_ids": [],
                        "memory_evidence_ids": [],
                    },
                )
        except DurableReplyPending:
            latest = self.store.live_query(query_key)
            if not latest or str(latest["status"]) != "completed":
                self.store.fail_live_query(
                    query_key,
                    "Live result delivery was interrupted before it became durable.",
                )
            return True
        except Exception as error:
            latest = self.store.live_query(query_key)
            if latest and str(latest["status"]) == "running":
                self.store.fail_live_query(
                    query_key,
                    f"{type(error).__name__}: {str(error)[:300]}",
                )
            self._reply(
                "I couldn’t complete that live Kulina check. "
                f"Reason: {type(error).__name__}. No order was changed. "
                "Use a new /live request if you want to try again.",
                callback_message_id,
                metadata={
                    "intent": intent.intent.value,
                    "read_mode": ReadMode.LIVE.value,
                    "requested_read_mode": ReadMode.LIVE.value,
                    "live_succeeded": False,
                    "result_sources": [],
                    "live_evidence_ids": [],
                    "memory_evidence_ids": [],
                    "dates": [item.isoformat() for item in intent.dates],
                    "evidence_ids": [],
                },
            )
        finally:
            self._active_live_query_key = None
        return True

    @staticmethod
    def _matching_candidate(
        candidates: list[MenuCandidate],
        requested_name: str | None,
    ) -> MenuCandidate | None:
        if not candidates or not requested_name:
            return None
        needle = requested_name.casefold().strip()
        exact = next(
            (item for item in candidates if item.name.casefold() == needle),
            None,
        )
        if exact:
            return exact
        contains = [
            item
            for item in candidates
            if needle in item.name.casefold() or item.name.casefold() in needle
        ]
        return contains[0] if len(contains) == 1 else None

    @staticmethod
    def _candidate_entities(
        candidates_by_date: dict[date, list[MenuCandidate]],
    ) -> list[dict[str, object]]:
        return [
            {
                "candidate_id": candidate.candidate_id,
                "delivery_date": candidate.delivery_date.isoformat(),
                "menu_name": candidate.name,
                "vendor": candidate.vendor,
                "price": candidate.price,
                "position": position,
            }
            for position, candidate in enumerate(
                (
                    candidate
                    for delivery_date in sorted(candidates_by_date)
                    for candidate in sorted(
                        candidates_by_date[delivery_date],
                        key=lambda item: (
                            item.vendor.casefold(),
                            item.name.casefold(),
                        ),
                    )
                ),
                start=1,
            )
        ]

    @staticmethod
    def _order_entities(active: list[ActiveOrder]) -> list[dict[str, object]]:
        return [
            {
                "delivery_date": order.delivery_date.isoformat(),
                "menu_name": order.menu_name,
                "status": order.status,
                "position": position,
            }
            for position, order in enumerate(
                sorted(active, key=lambda item: item.delivery_date),
                start=1,
            )
        ]

    @staticmethod
    def _displayed_menu_candidates(
        candidates_by_date: dict[date, list[MenuCandidate]],
        active: list[ActiveOrder],
        question: str,
    ) -> dict[date, list[MenuCandidate]]:
        scheduled = {item.delivery_date: item for item in active}
        exclude_scheduled = is_other_menu_question(question)
        return {
            delivery_date: [
                candidate
                for candidate in sorted(
                    candidates,
                    key=lambda item: (
                        item.vendor.casefold(),
                        item.name.casefold(),
                    ),
                )
                if not (
                    exclude_scheduled
                    and (current := scheduled.get(delivery_date))
                    and candidate.name.casefold()
                    == current.menu_name.casefold()
                )
            ][:10]
            for delivery_date, candidates in candidates_by_date.items()
        }

    @staticmethod
    def _proposal_entities(
        proposal: Proposal,
        *,
        other_only: bool = False,
    ) -> list[dict[str, object]]:
        candidate_map = {
            item.candidate_id: item for item in proposal.candidates
        }
        selected_ids = {
            candidate_id
            for recommendation in proposal.recommendations
            for candidate_id in (
                recommendation.primary_candidate_id,
                recommendation.backup_candidate_id,
            )
        }
        ordered: list[tuple[str, MenuCandidate]] = []
        if other_only:
            for delivery_date in sorted(
                {item.delivery_date for item in proposal.candidates}
            ):
                ordered.extend(
                    ("other", candidate)
                    for candidate in sorted(
                        (
                            item
                            for item in proposal.candidates
                            if item.delivery_date == delivery_date
                            and item.candidate_id not in selected_ids
                        ),
                        key=lambda item: (
                            item.vendor.casefold(),
                            item.name.casefold(),
                        ),
                    )[:6]
                )
        else:
            for recommendation in sorted(
                proposal.recommendations,
                key=lambda item: item.delivery_date,
            ):
                ordered.extend(
                    [
                        (
                            "primary",
                            candidate_map[
                                recommendation.primary_candidate_id
                            ],
                        ),
                        (
                            "backup",
                            candidate_map[
                                recommendation.backup_candidate_id
                            ],
                        ),
                    ]
                )
        return [
            {
                "candidate_id": candidate.candidate_id,
                "delivery_date": candidate.delivery_date.isoformat(),
                "menu_name": candidate.name,
                "vendor": candidate.vendor,
                "price": candidate.price,
                "role": role,
                "position": position,
            }
            for position, (role, candidate) in enumerate(ordered, start=1)
        ]

    @staticmethod
    def _resolved_followup_entity(
        question: str,
        context: list[dict[str, object]],
    ) -> dict[str, object] | None:
        lowered = " ".join(question.casefold().split())
        ordinal_patterns = (
            (1, r"\b(?:first|1st|pertama|yang pertama)\b"),
            (2, r"\b(?:second|2nd|kedua|yang kedua)\b"),
            (3, r"\b(?:third|3rd|ketiga|yang ketiga)\b"),
            (4, r"\b(?:fourth|4th|keempat|yang keempat)\b"),
            (5, r"\b(?:fifth|5th|kelima|yang kelima)\b"),
        )
        requested_position = next(
            (
                position
                for position, pattern in ordinal_patterns
                if re.search(pattern, lowered)
            ),
            None,
        )
        if requested_position is None:
            return None
        for metadata in reversed(context):
            raw_entities = metadata.get("resolved_entities")
            if not isinstance(raw_entities, list):
                continue
            entities = [
                item for item in raw_entities if isinstance(item, dict)
            ]
            if requested_position <= len(entities):
                return dict(entities[requested_position - 1])
        return None

    def _menu_detail_memory(
        self,
        target: date,
        requested_name: str | None,
    ) -> tuple[
        object | None,
        dict[str, object] | None,
        MenuCandidate | None,
        dict[str, object] | None,
    ]:
        offers, offer_snapshots, _missing = self._offers_memory((target,))
        candidate = self._matching_candidate(
            offers.get(target, []),
            requested_name,
        )
        if candidate is None and requested_name:
            # A verified detail can remain useful after its catalog snapshot ages.
            for snapshot in self.store.snapshot_observations(
                "menu_detail",
                include_expired=True,
                complete_only=True,
                limit=100,
            ):
                try:
                    detail = menu_detail_from_payload(snapshot["payload"])
                except (KeyError, TypeError, ValueError):
                    continue
                if (
                    detail.delivery_date == target
                    and detail.name.casefold() == requested_name.casefold()
                ):
                    return detail, snapshot, None, offer_snapshots.get(target)
        if candidate is None:
            return None, None, None, offer_snapshots.get(target)
        scope = f"{target.isoformat()}:{candidate.candidate_id}"
        snapshot = self._latest_memory_snapshot("menu_detail", scope=scope)
        if snapshot is None:
            return None, None, candidate, offer_snapshots.get(target)
        try:
            return (
                menu_detail_from_payload(snapshot["payload"]),
                snapshot,
                candidate,
                offer_snapshots.get(target),
            )
        except (KeyError, TypeError, ValueError):
            LOG.warning("Ignoring corrupt menu-detail memory", exc_info=True)
            return None, None, candidate, offer_snapshots.get(target)

    def _recommendation_answer(
        self,
        candidates_by_date: dict[date, list[MenuCandidate]],
        *,
        inventory_label: str,
        live: bool,
        inventory_evidence_ids: tuple[str, ...] | list[str] = (),
    ) -> tuple[str, list[dict[str, object]], dict[str, object]]:
        eligible = {
            delivery_date: [
                candidate
                for candidate in candidates
                if candidate.price <= self.config.max_daily_price
            ]
            for delivery_date, candidates in candidates_by_date.items()
        }
        unavailable = [
            delivery_date
            for delivery_date, candidates in eligible.items()
            if len(candidates) < 2
        ]
        if unavailable:
            raise RecommendationError(
                "Fewer than two eligible menus for "
                + ", ".join(item.isoformat() for item in unavailable)
            )
        history_inputs = self.store.verified_history(
            now=datetime.now(self.zone),
            weeks=self.config.history_weeks,
        )
        preference_inputs = self.store.recommendation_preferences()
        recommendations, recommender_name = recommend(
            self.config,
            eligible,
            history_inputs,
            preference_inputs,
        )
        candidates_by_id = {
            candidate.candidate_id: candidate
            for candidates in eligible.values()
            for candidate in candidates
        }
        lines = [
            (
                "My live Kulina recommendation:"
                if live
                else "My remembered Kulina recommendation:"
            )
        ]
        entities: list[dict[str, object]] = []
        for recommendation in recommendations:
            primary = candidates_by_id[recommendation.primary_candidate_id]
            backup = candidates_by_id[recommendation.backup_candidate_id]
            lines.extend(
                [
                    "",
                    recommendation.delivery_date.strftime("%A, %d %b %Y"),
                    f"Primary: {primary.name} — {rupiah(primary.price)}",
                    f"Backup: {backup.name} — {rupiah(backup.price)}",
                    f"Why: {recommendation.reason}",
                ]
            )
            for role, candidate in (("primary", primary), ("backup", backup)):
                entities.append(
                    {
                        "candidate_id": candidate.candidate_id,
                        "delivery_date": candidate.delivery_date.isoformat(),
                        "menu_name": candidate.name,
                        "vendor": candidate.vendor,
                        "price": candidate.price,
                        "role": role,
                        "position": len(entities) + 1,
                    }
                )
        lines.extend(
            [
                "",
                inventory_label,
                "🧠 MEMORY — recommendation inputs use locally stored order "
                "history and preferences.",
                (
                    "Availability was checked live. These are recommendations "
                    "only; no order was changed."
                    if live
                    else "Availability is not confirmed now. Use /live with the "
                    "same question to recheck Kulina. No order was changed."
                ),
            ]
        )
        observed = datetime.now(self.zone)
        recommendation_proposal = Proposal(
            run_id=f"recommendation_{uuid.uuid4().hex[:20]}",
            created_at=observed,
            expires_at=observed,
            recommendations=recommendations,
            candidates=tuple(
                candidate
                for delivery_date in sorted(eligible)
                for candidate in eligible[delivery_date]
            ),
            skipped_dates=(),
            recommender=recommender_name,
            history_summary=format_history_summary(history_inputs),
        )
        scope = ",".join(
            item.isoformat() for item in sorted(eligible)
        )
        snapshot_id = self.store.put_snapshot(
            "recommendation",
            {
                "proposal": recommendation_proposal.to_dict(),
                "inventory_evidence_ids": list(inventory_evidence_ids),
                "history_inputs": history_inputs[:40],
                "preference_inputs": preference_inputs,
                "availability_checked_live": live,
            },
            source=(
                "explicit_live_recommendation"
                if live
                else "memory_recommendation"
            ),
            captured_at=observed,
            expires_at=None,
            scope=scope or "global",
            complete=True,
            locale="id-ID",
            provenance={
                "inventory_evidence_ids": list(inventory_evidence_ids),
                "history_source": "local_order_history",
                "preference_source": "local_explicit_preferences",
            },
        )
        snapshot = self.store.latest_memory_snapshot(
            "recommendation",
            scope=scope or "global",
        )
        if snapshot is None or snapshot["snapshot_id"] != snapshot_id:
            raise RuntimeError("Saved recommendation memory could not be reloaded")
        return "\n".join(lines), entities, snapshot

    def _recommendation_memory(
        self,
        dates: tuple[date, ...] | list[date],
        menu_name: str | None = None,
    ) -> tuple[Proposal, dict[str, object]] | None:
        requested_dates = set(dates)
        requested_name = menu_name.casefold() if menu_name else None
        for snapshot in self.store.snapshot_observations(
            "recommendation",
            include_expired=True,
            complete_only=True,
            limit=50,
        ):
            payload = snapshot.get("payload")
            if not isinstance(payload, dict):
                continue
            raw_proposal = payload.get("proposal")
            if not isinstance(raw_proposal, dict):
                continue
            try:
                proposal = Proposal.from_dict(raw_proposal)
            except (KeyError, TypeError, ValueError):
                continue
            proposal_dates = {
                item.delivery_date for item in proposal.recommendations
            }
            if requested_dates and not requested_dates.issubset(proposal_dates):
                continue
            if requested_name and not any(
                item.name.casefold() == requested_name
                for item in proposal.candidates
            ):
                continue
            return proposal, snapshot
        return None

    def _memory_bundle(self, dates: tuple[date, ...]) -> dict[str, object]:
        bundle: dict[str, object] = {
            "orders": None,
            "transactions": None,
            "menu_offers": {},
            "proposal": None,
            "recent_order_history": self.store.verified_history(
                now=datetime.now(self.zone),
                weeks=self.config.history_weeks,
            )[:40],
            "preferences": self.store.recommendation_preferences(),
        }
        remembered_orders = self._orders_memory(dates)
        if remembered_orders:
            orders, snapshot = remembered_orders
            bundle["orders"] = {
                "evidence_id": str(snapshot["snapshot_id"]),
                "captured_at": snapshot["captured_at"],
                "source_label": self._evidence_label(
                    snapshot,
                    live=False,
                    subject="Orders",
                ),
                "coverage": snapshot.get("provenance", {}).get(
                    "coverage", "observed_items_only"
                )
                if isinstance(snapshot.get("provenance"), dict)
                else "observed_items_only",
                "items": active_orders_payload(orders)["items"],
            }
        remembered_transactions = self._transactions_memory(dates=dates)
        if remembered_transactions:
            transactions, snapshot = remembered_transactions
            bundle["transactions"] = {
                "evidence_id": str(snapshot["snapshot_id"]),
                "captured_at": snapshot["captured_at"],
                "source_label": self._evidence_label(
                    snapshot,
                    live=False,
                    subject="recent-visible Transactions",
                ),
                "coverage": "recent_visible_only",
                "items": [transaction_payload(item) for item in transactions],
            }
        offer_dates = list(dates)
        if not offer_dates:
            rows = self.store.snapshot_observations(
                "menu_offers",
                include_expired=True,
                complete_only=True,
                limit=5,
            )
            offer_dates = [
                date.fromisoformat(str(row["scope"]))
                for row in rows
                if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", str(row["scope"]))
            ]
            latest_proposal_row = self.store.latest()
            if latest_proposal_row:
                try:
                    latest_proposal = self.store.proposal(
                        str(latest_proposal_row["run_id"])
                    )
                    offer_dates.extend(
                        item.delivery_date
                        for item in latest_proposal.candidates
                    )
                except (KeyError, TypeError, ValueError):
                    LOG.warning("Ignoring corrupt legacy proposal", exc_info=True)
        offer_dates = sorted(set(offer_dates))[:10]
        offers, snapshots, _missing = self._offers_memory(offer_dates)
        bundle["menu_offers"] = {
            delivery_date.isoformat(): {
                "evidence_id": str(
                    snapshots[delivery_date]["snapshot_id"]
                ),
                "captured_at": snapshots[delivery_date]["captured_at"],
                "source_label": self._menu_evidence_label(
                    {delivery_date: snapshots[delivery_date]},
                    live=False,
                ),
                "items": menu_candidates_payload(candidates)["items"],
            }
            for delivery_date, candidates in offers.items()
        }
        proposal_row = self.store.latest()
        if proposal_row:
            try:
                proposal = self.store.proposal(str(proposal_row["run_id"]))
                bundle["proposal"] = {
                    "evidence_id": f"proposal:{proposal.run_id}",
                    "captured_at": proposal.created_at.isoformat(),
                    "source_label": format_evidence_source(
                        live=False,
                        captured_at=proposal.created_at,
                        subject="proposal snapshot",
                        timezone_name=self.config.timezone,
                    ),
                    "snapshot": proposal.to_dict(),
                }
            except (KeyError, TypeError, ValueError):
                LOG.warning("Ignoring corrupt proposal memory", exc_info=True)
        return bundle

    @staticmethod
    def _select_memory_bundle(
        question: str,
        bundle: dict[str, object],
    ) -> dict[str, object]:
        def without_rendering_metadata(value: object) -> object:
            if isinstance(value, dict):
                return {
                    key: without_rendering_metadata(child)
                    for key, child in value.items()
                    if key != "source_label"
                }
            if isinstance(value, list):
                return [
                    without_rendering_metadata(child) for child in value
                ]
            return value

        lowered = " ".join(question.casefold().split())
        selected_keys: set[str] = set()
        if any(
            token in lowered
            for token in (
                "transaction",
                "transaksi",
                "purchase",
                "pembelian",
                "payment",
                "pembayaran",
            )
        ):
            selected_keys.add("transactions")
        if any(
            token in lowered
            for token in (
                "menu",
                "food",
                "makanan",
                "offer",
                "available",
                "tersedia",
                "spicy",
                "pedas",
            )
        ):
            selected_keys.add("menu_offers")
        if any(
            token in lowered
            for token in (
                "order",
                "ordered",
                "pesan",
                "pesanan",
                "scheduled",
                "jadwal",
                "delivery",
                "dikirim",
            )
        ):
            selected_keys.add("orders")
        if any(
            token in lowered
            for token in (
                "recommend",
                "rekomendasi",
                "proposal",
                "primary",
                "backup",
                "selected",
                "pilih",
            )
        ):
            selected_keys.update({"proposal", "menu_offers"})
        if not selected_keys:
            selected_keys.update(
                {"orders", "transactions", "menu_offers", "proposal"}
            )
        selected = {
            key: without_rendering_metadata(value)
            for key, value in bundle.items()
            if key in selected_keys and value
        }
        selected["recent_order_history"] = bundle.get(
            "recent_order_history", []
        )
        selected["preferences"] = bundle.get("preferences", {})
        return selected

    @staticmethod
    def _bundle_evidence(
        bundle: dict[str, object],
    ) -> dict[str, str]:
        evidence: dict[str, str] = {}
        orders = bundle.get("orders")
        if isinstance(orders, dict) and orders.get("evidence_id"):
            evidence[str(orders["evidence_id"])] = str(
                orders["source_label"]
            )
        transactions = bundle.get("transactions")
        if isinstance(transactions, dict) and transactions.get("evidence_id"):
            evidence[str(transactions["evidence_id"])] = str(
                transactions["source_label"]
            )
        offers = bundle.get("menu_offers")
        if isinstance(offers, dict):
            for delivery_date, payload in offers.items():
                if isinstance(payload, dict) and payload.get("evidence_id"):
                    evidence[str(payload["evidence_id"])] = str(
                        payload["source_label"]
                    )
        proposal = bundle.get("proposal")
        if isinstance(proposal, dict) and proposal.get("evidence_id"):
            evidence[str(proposal["evidence_id"])] = str(
                proposal["source_label"]
            )
        return evidence

    def _prepare_cancel_action(
        self,
        intent: IntentEnvelope,
        reply_to_message_id: int | None,
    ) -> None:
        if len(intent.dates) != 1:
            self._reply(
                "Which one delivery date should I cancel? I need one exact date per "
                "confirmation.",
                reply_to_message_id,
            )
            return
        target = intent.dates[0]
        request_key = (
            f"cancel:{reply_to_message_id or hashlib.sha256(intent.raw_text.encode()).hexdigest()[:12]}"
        )
        existing = self.store.pending_action_by_idempotency_key(request_key)
        if existing:
            self._send_cancel_confirmation(existing, reply_to_message_id)
            return
        active = self._read_active_orders(
            source="cancel_preflight",
            requested_dates=(target,),
        )
        orders_snapshot = self._latest_memory_snapshot(
            "orders",
            scope="active_schedule",
        )
        assert orders_snapshot is not None
        order = next((item for item in active if item.delivery_date == target), None)
        if not order:
            self._reply(
                f"No active Kulina order appears for {target.strftime('%a, %d %b %Y')}. "
                "Nothing was changed.\n\n"
                + self._evidence_label(
                    orders_snapshot,
                    live=True,
                    subject="Kulina Orders",
                ),
                reply_to_message_id,
            )
            return
        expires_at = datetime.now(timezone.utc) + timedelta(
            minutes=self.config.action_confirmation_ttl_minutes
        )
        payload = {
            "delivery_date": target.isoformat(),
            "menu_name": order.menu_name,
            "status": order.status,
        }
        action_id, approval_hash = pending_action_identity(
            "cancel_order",
            payload,
            expires_at,
            request_key,
        )
        action = self.store.put_pending_action(
            action_id,
            "cancel_order",
            approval_hash,
            payload,
            expires_at,
            request_key,
        )
        self._send_cancel_confirmation(action, reply_to_message_id)

    def _send_cancel_confirmation(
        self,
        action: dict[str, object],
        reply_to_message_id: int | None,
    ) -> None:
        payload = action["payload"]
        target = date.fromisoformat(str(payload["delivery_date"]))
        expires_at = datetime.fromisoformat(str(action["expires_at"]))
        text = "\n".join(
            [
                "⚠️ Cancel this active Kulina order?",
                f"{target.strftime('%a, %d %b %Y')}: {payload['menu_name']}",
                f"Current status: {payload['status']}",
                "",
                "This confirmation is only for the exact order above and expires "
                f"at {expires_at.astimezone(self.zone).strftime('%H:%M WIB')}.",
                "",
                format_evidence_source(
                    live=True,
                    captured_at=str(action["created_at"]),
                    subject="Kulina Orders",
                    timezone_name=self.config.timezone,
                ),
            ]
        )
        message_id = self._reply(
            text,
            reply_to_message_id,
            reply_markup=cancel_confirmation_keyboard(
                str(action["action_id"]),
                str(action["approval_hash"]),
                expires_at,
            ),
            metadata={
                "action_id": str(action["action_id"]),
                "action_type": "cancel_order",
            },
            projection={"pending_action_id": str(action["action_id"])},
        )
        self.store.update_pending_action(
            str(action["action_id"]),
            str(action["status"]),
            telegram_message_id=message_id,
        )

    def _prepare_replace_action(
        self,
        intent: IntentEnvelope,
        reply_to_message_id: int | None,
    ) -> None:
        if len(intent.dates) != 1:
            self._reply(
                "Which one delivery date should I replace? I need one exact date per "
                "confirmation.",
                reply_to_message_id,
            )
            return
        target = intent.dates[0]
        request_key = (
            f"replace:{reply_to_message_id or hashlib.sha256(intent.raw_text.encode()).hexdigest()[:12]}"
        )
        existing = self.store.pending_action_by_idempotency_key(request_key)
        if existing:
            self._send_replace_confirmation(existing, reply_to_message_id)
            return
        with self.driver.read_session():
            active, _orders_snapshot = self._capture_active_orders_in_session(
                source="replace_preflight",
                requested_dates=(target,),
            )
            order = next((item for item in active if item.delivery_date == target), None)
            if order:
                captured, captured_snapshots, failures = (
                    self._capture_menu_offers_in_session(
                        (target,),
                        source="replace_preflight",
                        operation_id=f"replace-preflight:{request_key}",
                    )
                )
                if failures:
                    raise next(iter(failures.values()))
                candidates = captured[target]
            else:
                candidates = []
                captured_snapshots = {}
        orders_snapshot = self._latest_memory_snapshot(
            "orders",
            scope="active_schedule",
        )
        assert orders_snapshot is not None
        offer_snapshot = captured_snapshots.get(target)
        if not order:
            self._reply(
                f"No active order appears for {target.strftime('%a, %d %b %Y')}; "
                "ask me to order that date instead.\n\n"
                + self._evidence_label(
                    orders_snapshot,
                    live=True,
                    subject="Kulina Orders",
                ),
                reply_to_message_id,
            )
            return
        eligible = [
            item
            for item in candidates
            if item.price <= self.config.max_daily_price
            and item.name.casefold() != order.menu_name.casefold()
        ]
        if len(eligible) < 2:
            self._reply(
                "I couldn’t find two eligible replacement choices under Rp36.000. "
                "The current order was not changed.\n\n"
                + (
                    self._evidence_label(
                        offer_snapshot,
                        live=True,
                        subject="Kulina menu catalog",
                    )
                    if offer_snapshot
                    else ""
                ),
                reply_to_message_id,
            )
            return
        recommendations, recommender_name = recommend(
            self.config,
            {target: eligible},
            self.store.verified_history(
                now=datetime.now(self.zone),
                weeks=self.config.history_weeks,
            ),
            self.store.recommendation_preferences(),
        )
        recommendation = recommendations[0]
        candidate_map = {item.candidate_id: item for item in eligible}
        if intent.menu_name:
            requested = self._matching_candidate(eligible, intent.menu_name)
            if not requested:
                self._reply(
                    f'I could not uniquely match “{intent.menu_name}” in the live '
                    "Kulina menus. Ask for the available alternatives first.\n\n"
                    + (
                        self._evidence_label(
                            offer_snapshot,
                            live=True,
                            subject="Kulina menu catalog",
                        )
                        if offer_snapshot
                        else ""
                    ),
                    reply_to_message_id,
                )
                return
            backup = next(
                (
                    item
                    for item in eligible
                    if item.candidate_id != requested.candidate_id
                ),
                None,
            )
            assert backup is not None
            recommendation = DayRecommendation(
                target,
                requested.candidate_id,
                backup.candidate_id,
                "Requested menu with a currently available guarded backup.",
            )
        proposal = Proposal(
            run_id=uuid.uuid4().hex,
            created_at=datetime.now(self.zone),
            expires_at=datetime.now(self.zone)
            + timedelta(minutes=self.config.action_confirmation_ttl_minutes),
            recommendations=(recommendation,),
            candidates=tuple(eligible),
            skipped_dates=(),
            recommender=recommender_name,
        )
        primary = candidate_map[recommendation.primary_candidate_id]
        backup = candidate_map[recommendation.backup_candidate_id]
        expires_at = datetime.now(timezone.utc) + timedelta(
            minutes=self.config.action_confirmation_ttl_minutes
        )
        payload = {
            "old_order": self._active_order_payload(order),
            "proposal": proposal.to_dict(),
        }
        action_id, approval_hash = pending_action_identity(
            "replace_order",
            payload,
            expires_at,
            request_key,
        )
        action = self.store.put_pending_action(
            action_id,
            "replace_order",
            approval_hash,
            payload,
            expires_at,
            request_key,
        )
        self._send_replace_confirmation(action, reply_to_message_id)

    def _send_replace_confirmation(
        self,
        action: dict[str, object],
        reply_to_message_id: int | None,
    ) -> None:
        payload = action["payload"]
        old_order = payload["old_order"]
        target = date.fromisoformat(str(old_order["delivery_date"]))
        proposal = Proposal.from_dict(payload["proposal"])
        candidate_map = {
            item.candidate_id: item for item in proposal.candidates
        }
        recommendation = proposal.recommendations[0]
        primary = candidate_map[recommendation.primary_candidate_id]
        backup = candidate_map[recommendation.backup_candidate_id]
        expires_at = datetime.fromisoformat(str(action["expires_at"]))
        text = "\n".join(
            [
                "⚠️ Replace this active Kulina order?",
                f"Current: {target.strftime('%a, %d %b')}: "
                f"{old_order['menu_name']}",
                f"Primary: {primary.name} — {rupiah(primary.price)}",
                f"Backup: {backup.name} — {rupiah(backup.price)}",
                "",
                "On confirmation I will recheck availability before cancelling. "
                "Cancellation can still leave the date unfilled if Kulina fails during "
                "the subsequent checkout.",
                "",
                format_evidence_source(
                    live=True,
                    captured_at=str(action["created_at"]),
                    subject="Kulina Orders and menu catalog",
                    timezone_name=self.config.timezone,
                ),
            ]
        )
        message_id = self._reply(
            text,
            reply_to_message_id,
            reply_markup=replace_confirmation_keyboard(
                str(action["action_id"]),
                str(action["approval_hash"]),
                expires_at,
            ),
            metadata={
                "action_id": str(action["action_id"]),
                "action_type": "replace_order",
            },
            projection={"pending_action_id": str(action["action_id"])},
        )
        self.store.update_pending_action(
            str(action["action_id"]),
            str(action["status"]),
            telegram_message_id=message_id,
        )

    def _execute_pending_action(self, action_id: str) -> None:
        action = self.store.claim_pending_action(action_id)
        if not action:
            self._reply("This action was already processed or is no longer active.")
            return
        action_type = str(action["action_type"])
        affected_dates: tuple[date, ...] = ()
        try:
            if action_type == "forget_memory":
                cleared = self.store.clear_scanned_memory()
                self.store.update_pending_action(
                    action_id,
                    "completed",
                    result={"changed": True, **cleared},
                )
                self._reply(
                    "🧠 Scanned Kulina memory cleared: "
                    f"{cleared['snapshots_deleted']} observations removed. "
                    "Operational audit, proposals, order history, and preferences "
                    "were preserved."
                )
                return

            if action_type == "cancel_order":
                if not self.config.live_cancellation_enabled:
                    self.store.update_pending_action(
                        action_id,
                        "blocked",
                        result={"changed": False},
                    )
                    self._reply(
                        "🧪 Cancellation confirmation was verified, but live "
                        "cancellation remains qualification-gated. No order changed."
                    )
                    return
                cancel = getattr(self.driver, "cancel_order", None)
                if cancel is None:
                    raise RuntimeError("Safe cancellation primitive is not qualified")
                payload = action["payload"]
                affected_dates = (
                    date.fromisoformat(str(payload["delivery_date"])),
                )
                with self.driver.mutation_session():
                    cancel(
                        affected_dates[0],
                        str(payload["menu_name"]),
                        str(payload["status"]),
                    )
                self.store.update_pending_action(
                    action_id,
                    "completed",
                    result={"changed": True, "cancelled": action["payload"]},
                )
                receipt_saved = True
                try:
                    self._put_receipt_memory(
                        operation_id=action_id,
                        order_id=None,
                        action_type="cancel_order",
                        result={"cancelled": action["payload"]},
                    )
                except Exception:
                    receipt_saved = False
                    LOG.exception("Unable to save cancellation receipt")
                refreshed = self._refresh_orders_after_action(
                    affected_dates,
                    source="post_cancel",
                )
                message = (
                    "✅ Kulina order cancelled\n"
                    f"{action['payload']['delivery_date']}: "
                    f"{action['payload']['menu_name']}"
                )
                if not receipt_saved or not refreshed:
                    message += (
                        "\n⚠️ The cancellation is terminal, but local "
                        "memory/audit refresh needs review."
                    )
                self._reply(message)
                return

            if action_type == "replace_order":
                if not (
                    self.config.live_cancellation_enabled
                    and self.config.live_replacement_enabled
                ):
                    self.store.update_pending_action(
                        action_id,
                        "blocked",
                        result={"changed": False},
                    )
                    self._reply(
                        "🧪 Replacement confirmation was verified, but live "
                        "cancellation/replacement remains qualification-gated. "
                        "The current order was not changed."
                    )
                    return
                replace = getattr(self.driver, "execute_replacement", None)
                if replace is None:
                    raise RuntimeError("Safe replacement primitive is not qualified")
                payload = action["payload"]
                proposal = Proposal.from_dict(payload["proposal"])
                old = payload["old_order"]
                affected_dates = (
                    date.fromisoformat(str(old["delivery_date"])),
                )
                with self.driver.mutation_session():
                    result = replace(
                        ActiveOrder(
                            affected_dates[0],
                            str(old["menu_name"]),
                            str(old["status"]),
                        ),
                        proposal,
                    )
                self.store.update_pending_action(
                    action_id,
                    "completed",
                    result={"changed": True, "result": result},
                )
                receipt_saved = True
                try:
                    self._put_receipt_memory(
                        operation_id=action_id,
                        order_id=(
                            str(result.get("order_id"))
                            if isinstance(result, dict) and result.get("order_id")
                            else None
                        ),
                        action_type="replace_order",
                        result=result,
                    )
                except Exception:
                    receipt_saved = False
                    LOG.exception("Unable to save replacement receipt")
                refreshed = self._refresh_orders_after_action(
                    affected_dates,
                    source="post_replace",
                )
                message = "✅ Kulina replacement completed and verified."
                if not receipt_saved or not refreshed:
                    message += (
                        "\n⚠️ The replacement is terminal, but local "
                        "memory/audit refresh needs review."
                    )
                self._reply(message)
                return

            raise RuntimeError(f"Unsupported pending action: {action_type}")
        except Exception as error:
            LOG.exception("Pending Kulina action failed")
            self._capture_failure(action_id)
            if action_type in {"cancel_order", "replace_order"}:
                if not affected_dates:
                    payload = action.get("payload")
                    if isinstance(payload, dict):
                        raw_date = payload.get("delivery_date")
                        old_order = payload.get("old_order")
                        if not raw_date and isinstance(old_order, dict):
                            raw_date = old_order.get("delivery_date")
                        if raw_date:
                            try:
                                affected_dates = (date.fromisoformat(str(raw_date)),)
                            except ValueError:
                                affected_dates = ()
                self._invalidate_action_memory(affected_dates)
            self.store.update_pending_action(
                action_id,
                "failed",
                error=f"{type(error).__name__}: {str(error)[:300]}",
            )
            self._reply(
                "🛑 The confirmed Kulina action stopped safely. "
                f"Reason: {type(error).__name__}. Check Kulina before trying again."
            )

    def _handle_pending_action_callback(
        self,
        callback: dict[str, object],
        data: str,
    ) -> bool:
        parsed = parse_action_callback(data)
        if not parsed or parsed.action not in {
            ActionName.CANCEL,
            ActionName.REPLACE,
            ActionName.FORGET_MEMORY,
            ActionName.DISMISS,
        }:
            return False
        callback_id = str(callback["id"])
        action = self.store.pending_action_by_token(parsed.action_token)
        if (
            not action
            or not parsed.matches(
                str(action["action_id"]),
                str(action["approval_hash"]),
            )
        ):
            self.telegram.answer_callback(callback_id, "Stale or invalid action")
            return True
        expected = (
            "cancel_order"
            if parsed.action is ActionName.CANCEL
            else "replace_order"
            if parsed.action is ActionName.REPLACE
            else "forget_memory"
            if parsed.action is ActionName.FORGET_MEMORY
            else str(action["action_type"])
        )
        if str(action["action_type"]) != expected:
            # A callback token is bound to both the action id and action type.
            # Never rewrite the durable audit row when a stale/mismatched button
            # is replayed.
            self.telegram.answer_callback(callback_id, "Stale or invalid action")
            return True
        if str(action["status"]) != "awaiting_confirmation":
            self.telegram.answer_callback(callback_id, "Already processed")
            return True
        if parsed.is_expired():
            expired = self.store.expire_pending_action_if_awaiting(
                str(action["action_id"])
            )
            self.telegram.answer_callback(
                callback_id,
                "Action expired" if expired else "Already processed",
            )
            return True
        if parsed.action is ActionName.DISMISS:
            self.store.update_pending_action(
                str(action["action_id"]),
                "discarded",
                result={"changed": False},
            )
            if str(action["action_type"]) == "forget_memory":
                self.telegram.answer_callback(callback_id, "Memory kept")
                self._reply("↩ Scanned Kulina memory kept. Nothing was deleted.")
            else:
                self.telegram.answer_callback(callback_id, "Kept current order")
                self._reply("↩ Current Kulina order kept. Nothing was changed.")
            return True
        approved = self.store.approve_pending_action(
            str(action["action_id"]),
            str(action["approval_hash"]),
        )
        if not approved or str(approved["status"]) != "approved":
            self.telegram.answer_callback(callback_id, "Already processed or expired")
            return True
        self.telegram.answer_callback(callback_id, "Confirmation accepted")
        self._execute_pending_action(str(action["action_id"]))
        return True

    def _ground_cart_order_followup(
        self,
        intent: IntentEnvelope,
        question: str,
    ) -> IntentEnvelope:
        if intent.intent is not IntentName.CREATE_ORDER:
            return intent
        explicit_dates, _raw_date, _raw_day = extract_dates(
            question,
            datetime.now(self.zone).date(),
        )
        if explicit_dates or not re.search(
            r"\b(?:cart\b[^.!?]{0,40}\b(?:filled|ready)|"
            r"keranjang\b[^.!?]{0,40}\b(?:terisi|siap))\b",
            question,
            re.IGNORECASE,
        ):
            return intent
        latest = self.store.latest()
        if not latest or str(latest["status"]) != "failed":
            return intent
        try:
            updated_at = datetime.fromisoformat(str(latest["updated_at"]))
            now = datetime.now(self.zone)
            age = now - updated_at.astimezone(self.zone)
            if age < timedelta(0) or age > timedelta(
                hours=self.config.approval_ttl_hours
            ):
                return intent
            proposal = self.store.proposal(str(latest["run_id"]))
        except (KeyError, TypeError, ValueError):
            return intent
        dates = tuple(
            sorted(
                {
                    recommendation.delivery_date
                    for recommendation in proposal.recommendations
                }
            )
        )
        if not dates or len(dates) > 5:
            return intent
        return replace(
            intent,
            dates=dates,
            needs_clarification=False,
            clarification=None,
            source=f"{intent.source}+recent_failed_cart",
        )

    def _answer_question(
        self,
        question: str,
        reply_to_message_id: int | None,
        *,
        intent_override: IntentEnvelope | None = None,
        record_user: bool = True,
        existing_turn_id: int | None = None,
    ) -> None:
        if intent_override is None:
            context_rows = self.store.conversation_turns(
                limit=self.config.assistant_context_turns,
                max_age_days=self.config.assistant_context_days,
            )
            context_metadata: list[dict[str, object]] = [
                row.get("metadata", {})
                for row in context_rows
                if isinstance(row.get("metadata"), dict)
            ]
            intent = classify_intent(
                self.config,
                question,
                datetime.now(self.zone).date(),
                context_rows,
            )
            resolved_entity = self._resolved_followup_entity(
                question,
                context_metadata,
            )
            if (
                resolved_entity
                and intent.intent
                in {
                    IntentName.MENU_DETAIL,
                    IntentName.RECOMMENDATION,
                    IntentName.RECOMMENDATION_EXPLANATION,
                }
            ):
                raw_delivery_date = resolved_entity.get("delivery_date")
                resolved_dates = (
                    (date.fromisoformat(str(raw_delivery_date)),)
                    if raw_delivery_date
                    else intent.dates
                )
                intent = replace(
                    intent,
                    dates=intent.dates or resolved_dates,
                    # An ordinal phrase such as "the second one" may itself be
                    # extracted as a menu name. The saved resolved entity is the
                    # authoritative referent for this follow-up.
                    menu_name=str(resolved_entity.get("menu_name") or "")
                    or intent.menu_name
                    or None,
                    needs_clarification=False,
                    clarification=None,
                )
        else:
            intent = intent_override
        intent = self._ground_cart_order_followup(intent, question)
        turn_id = existing_turn_id
        if record_user:
            turn_id = self.store.add_conversation_turn(
                "user",
                question,
                telegram_message_id=reply_to_message_id,
                metadata=intent.to_dict(),
            )
        if turn_id is None:
            raise RuntimeError("A persisted user turn is required")
        if intent.needs_clarification:
            self._reply(
                intent.clarification
                or "Please include the exact Kulina delivery date and action.",
                reply_to_message_id,
                metadata={"intent": intent.intent.value, "clarification": True},
            )
            return

        current = self.store.current()
        if current and self._expire_if_needed(current):
            current = None

        if intent.intent is IntentName.HELP:
            self._reply(help_message(), reply_to_message_id)
            return

        if intent.intent is IntentName.PROPOSAL_DISCARD:
            if current:
                self.store.update_run(str(current["run_id"]), "discarded")
                self._reply(
                    "🗑 Proposal discarded. Existing food orders were not changed.",
                    reply_to_message_id,
                )
            else:
                self._reply(
                    "There is no active proposal to discard. Existing food orders "
                    "were not changed.",
                    reply_to_message_id,
                )
            return

        if intent.intent is IntentName.PREFERENCE_SUMMARY:
            live_succeeded = False
            live_error: Exception | None = None
            if intent.read_mode is ReadMode.LIVE:
                self._reply(
                    "🔎 Refreshing your rolling 12-week Kulina order history "
                    "before summarizing it. No order will change.",
                    reply_to_message_id,
                )
                try:
                    with self.driver.read_session():
                        capture = self._capture_verified_history_in_session(
                            source="explicit_live_preference_summary"
                        )
                    live_succeeded = bool(
                        capture and capture.get("complete") is True
                    )
                    if not live_succeeded:
                        live_error = RuntimeError(
                            "The history refresh completed with partial coverage"
                        )
                except Exception as error:
                    LOG.exception("Preference-history refresh failed")
                    live_error = error

            history_inputs = self.store.verified_history(
                now=datetime.now(self.zone),
                weeks=self.config.history_weeks,
            )
            preference_inputs = self.store.recommendation_preferences()
            answer = format_preference_summary(
                history_inputs,
                preference_inputs,
            )
            scope = f"rolling_{self.config.history_weeks}_weeks"
            history_snapshot = self._latest_memory_snapshot(
                "order_history",
                scope=scope,
            )
            if live_error is not None:
                answer = (
                    "I couldn’t fully refresh Kulina history just now "
                    f"({type(live_error).__name__}), so this uses the last "
                    "verified local history.\n\n"
                    + answer
                )
            source_label = (
                self._evidence_label(
                    history_snapshot,
                    live=live_succeeded,
                    subject=f"rolling {self.config.history_weeks}-week order history",
                )
                if history_snapshot
                else None
            )
            self._reply(
                format_with_evidence(
                    answer,
                    source_label=source_label,
                    limit=3_500,
                ),
                reply_to_message_id,
                metadata={
                    "intent": intent.intent.value,
                    "read_mode": intent.read_mode.value,
                    "live_succeeded": live_succeeded,
                    "history_sample_size": len(history_inputs),
                    "evidence_ids": (
                        [str(history_snapshot["snapshot_id"])]
                        if history_snapshot
                        else []
                    ),
                },
            )
            return

        if intent.intent is IntentName.PREFERENCE_UPDATE:
            key = "explicit:" + hashlib.sha256(question.encode()).hexdigest()[:16]
            self.store.set_preference(
                key,
                {"statement": question, "recorded_at": datetime.now(self.zone).isoformat()},
                source="explicit",
            )
            self._reply(
                "🧠 Saved as an explicit Kulina food preference. I’ll include it "
                "with your order history in future recommendations. Use /forget to "
                "remove saved conversation preferences.",
                reply_to_message_id,
            )
            return

        if intent.intent is IntentName.CANCEL_ORDER:
            try:
                self._prepare_cancel_action(intent, reply_to_message_id)
            except DurableReplyPending:
                raise
            except Exception as error:
                LOG.exception("Cancellation preparation failed")
                self._reply(
                    "I couldn’t prepare a safe cancellation confirmation. "
                    f"Reason: {type(error).__name__}. No order was changed.",
                    reply_to_message_id,
                )
            return

        if intent.intent is IntentName.REPLACE_ORDER:
            try:
                self._prepare_replace_action(intent, reply_to_message_id)
            except DurableReplyPending:
                raise
            except Exception as error:
                LOG.exception("Replacement preparation failed")
                self._reply(
                    "I couldn’t prepare a safe replacement confirmation. "
                    f"Reason: {type(error).__name__}. The current order was not changed.",
                    reply_to_message_id,
                )
            return

        if intent.intent in {
            IntentName.TRANSACTION_HISTORY,
            IntentName.TRANSACTION_STATUS,
        }:
            if intent.read_mode is ReadMode.MEMORY:
                remembered = self._transactions_memory(
                    order_id=intent.order_id,
                    dates=intent.dates,
                )
                if remembered is None:
                    self._offer_live_check(
                        turn_id=turn_id,
                        intent=intent,
                        question=question,
                        reply_to_message_id=reply_to_message_id,
                        reason=(
                            "I don’t have a complete saved rolling 12-week "
                            "Transactions scan for this question."
                        ),
                    )
                    return
                transactions, snapshot = remembered
                answer = format_transactions(
                    transactions,
                    order_id=intent.order_id,
                    dates=intent.dates,
                    source_label=self._evidence_label(
                        snapshot,
                        live=False,
                        subject="rolling 12-week Transactions",
                    ),
                )
                self._reply(
                    answer,
                    reply_to_message_id,
                    metadata={
                        "intent": intent.intent.value,
                        "read_mode": ReadMode.MEMORY.value,
                        "dates": [
                            item.isoformat() for item in intent.dates
                        ],
                        "order_id": intent.order_id,
                        "resolved_entities": [
                            {
                                "order_id": item.transaction_id,
                                "purchase_time": (
                                    item.created_at.isoformat()
                                    if item.created_at
                                    else None
                                ),
                                "item_names": list(item.item_names),
                                "position": position,
                            }
                            for position, item in enumerate(
                                transactions,
                                start=1,
                            )
                        ],
                        "evidence_ids": [str(snapshot["snapshot_id"])],
                    },
                )
                return

            self._reply(
                "🔎 Checking Kulina’s rolling 12-week Transactions history live now.",
                reply_to_message_id,
            )
            transaction_entities: list[dict[str, object]] = []
            transaction_evidence_ids: list[str] = []
            transaction_live_evidence_ids: list[str] = []
            transaction_memory_evidence_ids: list[str] = []
            transaction_live_succeeded = False
            preexisting_transactions = self._transactions_memory(
                order_id=intent.order_id,
                dates=intent.dates,
            )
            try:
                transactions = self._read_transactions(source="explicit_live")
                snapshot = self._latest_memory_snapshot(
                    "transactions",
                    scope="recent_visible",
                )
                assert snapshot is not None
                answer = format_transactions(
                    transactions,
                    order_id=intent.order_id,
                    dates=intent.dates,
                    source_label=self._evidence_label(
                        snapshot,
                        live=True,
                        subject="rolling 12-week Transactions",
                    ),
                )
                transaction_entities = [
                    {
                        "order_id": item.transaction_id,
                        "purchase_time": (
                            item.created_at.isoformat()
                            if item.created_at
                            else None
                        ),
                        "item_names": list(item.item_names),
                        "position": position,
                    }
                    for position, item in enumerate(transactions, start=1)
                ]
                transaction_evidence_ids = [str(snapshot["snapshot_id"])]
                transaction_live_evidence_ids = list(transaction_evidence_ids)
                transaction_live_succeeded = True
            except Exception as error:
                LOG.exception("Transaction history read failed")
                answer = (
                    "I couldn’t read Kulina Transactions live just now. "
                    f"Reason: {type(error).__name__}. No order was changed."
                )
                if preexisting_transactions is not None:
                    transactions, snapshot = preexisting_transactions
                    answer += "\n\nLast remembered result:\n" + format_transactions(
                        transactions,
                        order_id=intent.order_id,
                        dates=intent.dates,
                        source_label=self._evidence_label(
                            snapshot,
                            live=False,
                            subject="rolling 12-week Transactions",
                        ),
                    )
                    transaction_entities = [
                        {
                            "order_id": item.transaction_id,
                            "purchase_time": (
                                item.created_at.isoformat()
                                if item.created_at
                                else None
                            ),
                            "item_names": list(item.item_names),
                            "position": position,
                        }
                        for position, item in enumerate(transactions, start=1)
                    ]
                    transaction_evidence_ids = [str(snapshot["snapshot_id"])]
                    transaction_memory_evidence_ids = list(
                        transaction_evidence_ids
                    )
            self._reply(
                answer,
                reply_to_message_id,
                metadata={
                    "intent": intent.intent.value,
                    "read_mode": ReadMode.LIVE.value,
                    "requested_read_mode": ReadMode.LIVE.value,
                    "live_succeeded": transaction_live_succeeded,
                    "result_sources": (
                        (["live"] if transaction_live_evidence_ids else [])
                        + (
                            ["memory"]
                            if transaction_memory_evidence_ids
                            else []
                        )
                    ),
                    "live_evidence_ids": transaction_live_evidence_ids,
                    "memory_evidence_ids": transaction_memory_evidence_ids,
                    "dates": [item.isoformat() for item in intent.dates],
                    "order_id": intent.order_id,
                    "resolved_entities": transaction_entities,
                    "evidence_ids": transaction_evidence_ids,
                },
            )
            return

        if intent.intent is IntentName.CREATE_ORDER:
            self._reply(
                "🔎 I’m checking the live Kulina schedule for "
                + ", ".join(item.strftime("%a %d %b") for item in intent.dates)
                + ". If a date is missing, I’ll prepare a primary and backup; "
                "nothing will be paid without your GO.",
                reply_to_message_id,
            )
            try:
                with self.driver.read_session():
                    active, _orders_snapshot = (
                        self._capture_active_orders_in_session(
                            source="order_preflight",
                            requested_dates=intent.dates,
                        )
                    )
                    scheduled = {
                        item.delivery_date
                        for item in active
                        if item.status.casefold()
                        in {"scheduled", "terjadwal", "paid", "dibayar"}
                    }
                    missing_dates = [
                        item for item in intent.dates if item not in scheduled
                    ]
                    candidates, _snapshots, failures = (
                        self._capture_menu_offers_in_session(
                            missing_dates,
                            source="order_preflight",
                            operation_id=(
                                f"order-preflight:{turn_id}"
                            ),
                        )
                    )
                if failures:
                    raise RecommendationError(
                        "Live menu capture failed for "
                        + ", ".join(
                            item.isoformat() for item in sorted(failures)
                        )
                    )
                proposal = self._collect_for_dates(
                    intent.dates,
                    active,
                    candidates=candidates,
                    send=True,
                    reply_to_message_id=reply_to_message_id,
                )
                if proposal is None:
                    snapshot = self._latest_memory_snapshot(
                        "orders",
                        scope="active_schedule",
                    )
                    assert snapshot is not None
                    self._reply(
                        format_active_orders(
                            active,
                            intent.dates,
                            duplicate_safe=True,
                            source_label=self._evidence_label(
                                snapshot,
                                live=True,
                                subject="Orders",
                            ),
                        ),
                        reply_to_message_id,
                    )
            except DurableReplyPending:
                raise
            except Exception as error:
                LOG.exception("Natural-language Kulina order request failed")
                self._reply(
                    "I couldn’t safely prepare that Kulina order just now. "
                    f"Reason: {type(error).__name__}. No order was changed.",
                    reply_to_message_id,
                )
            return

        if intent.intent is IntentName.ORDER_STATUS:
            proposal_status = (
                f"Kulina proposal status: "
                f"{str(current['status']) if current else 'idle'}.\n\n"
                if question.casefold().split(maxsplit=1)[0].split("@", 1)[0]
                == "/status"
                else ""
            )
            if intent.read_mode is ReadMode.MEMORY:
                remembered = self._orders_memory(intent.dates)
                if remembered is None:
                    self._offer_live_check(
                        turn_id=turn_id,
                        intent=intent,
                        question=question,
                        reply_to_message_id=reply_to_message_id,
                        reason=(
                            "I don’t have a complete saved Orders observation "
                            "covering this question."
                        ),
                    )
                    return
                active, snapshot = remembered
                answer = proposal_status + format_active_orders(
                    active,
                    intent.dates or None,
                    source_label=self._evidence_label(
                        snapshot,
                        live=False,
                        subject="Orders",
                    ),
                )
                self._reply(
                    answer,
                    reply_to_message_id,
                    metadata={
                        "intent": intent.intent.value,
                        "read_mode": ReadMode.MEMORY.value,
                        "dates": [
                            item.isoformat() for item in intent.dates
                        ],
                        "resolved_entities": self._order_entities(active),
                        "evidence_ids": [str(snapshot["snapshot_id"])],
                    },
                )
                return

            self._reply(
                "🔎 Checking the authoritative Kulina Orders schedule live now.",
                reply_to_message_id,
            )
            order_entities: list[dict[str, object]] = []
            order_evidence_ids: list[str] = []
            order_live_evidence_ids: list[str] = []
            order_memory_evidence_ids: list[str] = []
            order_live_succeeded = False
            preexisting_orders = self._orders_memory(intent.dates)
            try:
                active = self._read_active_orders(
                    source="explicit_live",
                    requested_dates=intent.dates,
                )
                snapshot = self._latest_memory_snapshot(
                    "orders",
                    scope="active_schedule",
                )
                assert snapshot is not None
                answer = proposal_status + format_active_orders(
                    active,
                    intent.dates or None,
                    source_label=self._evidence_label(
                        snapshot,
                        live=True,
                        subject="Orders",
                    ),
                )
                order_entities = self._order_entities(active)
                order_evidence_ids = [str(snapshot["snapshot_id"])]
                order_live_evidence_ids = list(order_evidence_ids)
                order_live_succeeded = True
            except Exception as error:
                LOG.exception("Live Kulina order-status question failed")
                answer = (
                    proposal_status
                    + "I couldn’t read the live Kulina Orders schedule just now. "
                    f"Reason: {type(error).__name__}. No order was changed."
                )
                if preexisting_orders is not None:
                    active, snapshot = preexisting_orders
                    answer += "\n\nLast remembered result:\n" + format_active_orders(
                        active,
                        intent.dates or None,
                        source_label=self._evidence_label(
                            snapshot,
                            live=False,
                            subject="Orders",
                        ),
                    )
                    order_entities = self._order_entities(active)
                    order_evidence_ids = [str(snapshot["snapshot_id"])]
                    order_memory_evidence_ids = list(order_evidence_ids)
            self._reply(
                answer,
                reply_to_message_id,
                metadata={
                    "intent": intent.intent.value,
                    "read_mode": ReadMode.LIVE.value,
                    "requested_read_mode": ReadMode.LIVE.value,
                    "live_succeeded": order_live_succeeded,
                    "result_sources": (
                        (["live"] if order_live_evidence_ids else [])
                        + (["memory"] if order_memory_evidence_ids else [])
                    ),
                    "live_evidence_ids": order_live_evidence_ids,
                    "memory_evidence_ids": order_memory_evidence_ids,
                    "dates": [item.isoformat() for item in intent.dates],
                    "resolved_entities": order_entities,
                    "evidence_ids": order_evidence_ids,
                },
            )
            return

        if intent.intent is IntentName.MENU_AVAILABILITY:
            if intent.read_mode is ReadMode.MEMORY:
                remembered_orders = self._orders_memory(intent.dates)
                active = remembered_orders[0] if remembered_orders else []
                offers, snapshots, missing = self._offers_memory(intent.dates)
                memory_source_labels = self._menu_evidence_label(
                    snapshots,
                    live=False,
                )
                if remembered_orders:
                    memory_source_labels += "\n" + self._evidence_label(
                        remembered_orders[1],
                        live=False,
                        subject="Orders",
                    )
                eligible = {
                    day: [
                        candidate
                        for candidate in candidates
                        if candidate.price <= self.config.max_daily_price
                    ]
                    for day, candidates in offers.items()
                }
                if missing:
                    known = (
                        format_live_menus(
                            eligible,
                            active,
                            question,
                            source_label=memory_source_labels,
                        )
                        + "\n\n"
                        if eligible
                        else ""
                    )
                    self._offer_live_check(
                        turn_id=turn_id,
                        intent=intent,
                        question=question,
                        reply_to_message_id=reply_to_message_id,
                        reason=(
                            known
                            + "Memory has no complete menu scan for: "
                            + ", ".join(
                                item.strftime("%a %d %b") for item in missing
                            )
                            + "."
                        ),
                        resolved_entities=self._candidate_entities(
                            self._displayed_menu_candidates(
                                eligible,
                                active,
                                question,
                            )
                        ),
                    )
                    return
                answer = format_live_menus(
                    eligible,
                    active,
                    question,
                    source_label=memory_source_labels,
                )
                self._reply(
                    answer,
                    reply_to_message_id,
                    metadata={
                        "intent": intent.intent.value,
                        "read_mode": ReadMode.MEMORY.value,
                        "dates": [
                            item.isoformat() for item in intent.dates
                        ],
                        "resolved_entities": self._candidate_entities(
                            self._displayed_menu_candidates(
                                eligible,
                                active,
                                question,
                            )
                        ),
                        "evidence_ids": [
                            str(snapshot["snapshot_id"])
                            for snapshot in snapshots.values()
                        ],
                    },
                )
                return

            self._reply(
                "🔎 Checking Kulina live for "
                + ", ".join(item.strftime("%a %d %b") for item in intent.dates)
                + ". I’ll only read availability; no order will change.",
                reply_to_message_id,
            )
            eligible_live: dict[date, list[MenuCandidate]] = {}
            live_snapshots: dict[date, dict[str, object]] = {}
            active_live: list[ActiveOrder] = []
            orders_live_snapshot: dict[str, object] | None = None
            fallback_offers: dict[date, list[MenuCandidate]] = {}
            fallback_active: list[ActiveOrder] = []
            live_evidence_ids: list[str] = []
            memory_evidence_ids: list[str] = []
            live_succeeded = False
            (
                preexisting_offers,
                preexisting_offer_snapshots,
                _preexisting_missing,
            ) = self._offers_memory(intent.dates)
            preexisting_orders = self._orders_memory(intent.dates)
            try:
                operation_id = f"live-menu-{uuid.uuid4().hex[:16]}"
                with self.driver.read_session():
                    active_live, orders_live_snapshot = (
                        self._capture_active_orders_in_session(
                            source="explicit_live",
                            requested_dates=intent.dates,
                        )
                    )
                    live, live_snapshots, failures = (
                        self._capture_menu_offers_in_session(
                            intent.dates,
                            source="explicit_live",
                            operation_id=operation_id,
                        )
                    )
                eligible_live = {
                    day: [
                        candidate
                        for candidate in candidates
                        if candidate.price <= self.config.max_daily_price
                    ]
                    for day, candidates in live.items()
                }
                live_evidence_ids = [
                    str(snapshot["snapshot_id"])
                    for snapshot in live_snapshots.values()
                ]
                if orders_live_snapshot is not None:
                    live_evidence_ids.append(
                        str(orders_live_snapshot["snapshot_id"])
                    )
                live_succeeded = (
                    not failures
                    and set(live_snapshots) == set(intent.dates)
                    and orders_live_snapshot is not None
                )
                source_labels = self._menu_evidence_label(
                    live_snapshots,
                    live=True,
                )
                if orders_live_snapshot is not None:
                    source_labels += "\n" + self._evidence_label(
                        orders_live_snapshot,
                        live=True,
                        subject="Orders",
                    )
                answer = (
                    format_live_menus(
                        eligible_live,
                        active_live,
                        question,
                        source_label=source_labels,
                    )
                    if eligible_live
                    else ""
                )
                if failures:
                    answer = (
                        answer + "\n\n" if answer else ""
                    ) + (
                        "⚠️ The live catalog check failed for "
                        + ", ".join(
                            item.strftime("%a %d %b")
                            for item in sorted(failures)
                        )
                        + ". Successful dates above were saved independently."
                    )
                    remembered = {
                        delivery_date: preexisting_offers[delivery_date]
                        for delivery_date in sorted(failures)
                        if delivery_date in preexisting_offers
                    }
                    remembered_snapshots = {
                        delivery_date: preexisting_offer_snapshots[delivery_date]
                        for delivery_date in remembered
                    }
                    still_missing = tuple(
                        delivery_date
                        for delivery_date in sorted(failures)
                        if delivery_date not in remembered
                    )
                    if remembered:
                        fallback_offers = remembered
                        memory_evidence_ids.extend(
                            str(snapshot["snapshot_id"])
                            for snapshot in remembered_snapshots.values()
                        )
                        answer += "\n\nLast remembered result for failed dates:\n"
                        answer += format_live_menus(
                            remembered,
                            [],
                            question,
                            source_label=self._menu_evidence_label(
                                remembered_snapshots,
                                live=False,
                            ),
                        )
                    if still_missing:
                        answer += (
                            "\nNo saved catalog covers "
                            + ", ".join(
                                item.strftime("%a %d %b")
                                for item in still_missing
                            )
                            + "."
                        )
            except Exception as error:
                LOG.exception("Live Kulina availability question failed")
                answer = (
                    "I couldn’t complete the live Kulina read just now. "
                    f"Reason: {type(error).__name__}. No order was changed."
                )
                if preexisting_offers:
                    fallback_offers = preexisting_offers
                    fallback_active = (
                        preexisting_orders[0] if preexisting_orders else []
                    )
                    memory_evidence_ids.extend(
                        str(snapshot["snapshot_id"])
                        for snapshot in preexisting_offer_snapshots.values()
                    )
                    fallback_labels = self._menu_evidence_label(
                        preexisting_offer_snapshots,
                        live=False,
                    )
                    if preexisting_orders:
                        memory_evidence_ids.append(
                            str(preexisting_orders[1]["snapshot_id"])
                        )
                        fallback_labels += "\n" + self._evidence_label(
                            preexisting_orders[1],
                            live=False,
                            subject="Orders",
                        )
                    answer += "\n\nLast remembered result:\n" + format_live_menus(
                        preexisting_offers,
                        preexisting_orders[0] if preexisting_orders else [],
                        question,
                        source_label=fallback_labels,
                    )
            self._reply(
                answer,
                reply_to_message_id,
                metadata={
                    "intent": intent.intent.value,
                    "read_mode": ReadMode.LIVE.value,
                    "requested_read_mode": ReadMode.LIVE.value,
                    "live_succeeded": live_succeeded,
                    "result_sources": (
                        (["live"] if live_evidence_ids else [])
                        + (["memory"] if memory_evidence_ids else [])
                    ),
                    "live_evidence_ids": list(
                        dict.fromkeys(live_evidence_ids)
                    ),
                    "memory_evidence_ids": list(
                        dict.fromkeys(memory_evidence_ids)
                    ),
                    "dates": [item.isoformat() for item in intent.dates],
                    "resolved_entities": self._candidate_entities(
                        self._displayed_menu_candidates(
                            eligible_live | fallback_offers,
                            active_live or fallback_active,
                            question,
                        )
                    ),
                    "evidence_ids": list(
                        dict.fromkeys(
                            live_evidence_ids + memory_evidence_ids
                        )
                    ),
                },
            )
            return

        if intent.intent is IntentName.MENU_DETAIL:
            if len(intent.dates) != 1:
                self._reply(
                    "Which delivery date should I inspect for that menu?",
                    reply_to_message_id,
                )
                return
            target = intent.dates[0]
            requested_name = intent.menu_name
            remembered_orders = self._orders_memory((target,))
            if not requested_name and remembered_orders:
                requested_name = next(
                    (
                        item.menu_name
                        for item in remembered_orders[0]
                        if item.delivery_date == target
                    ),
                    None,
                )

            if intent.read_mode is ReadMode.MEMORY:
                if not requested_name:
                    self._reply(
                        "Which exact menu on "
                        f"{target.strftime('%a, %d %b %Y')} do you mean? "
                        "Name it or reply to a menu I previously listed. "
                        "The iPhone was not opened.",
                        reply_to_message_id,
                    )
                    return
                detail, snapshot, candidate, offer_snapshot = (
                    self._menu_detail_memory(target, requested_name)
                )
                if detail is not None and snapshot is not None:
                    resolved_name = str(getattr(detail, "name"))
                    self._reply(
                        format_menu_detail(
                            detail,
                            source_label=self._evidence_label(
                                snapshot,
                                live=False,
                                subject="menu detail",
                            ),
                        ),
                        reply_to_message_id,
                        metadata={
                            "intent": intent.intent.value,
                            "read_mode": ReadMode.MEMORY.value,
                            "dates": [target.isoformat()],
                            "menu_name": resolved_name,
                            "resolved_entities": [
                                {
                                    "delivery_date": target.isoformat(),
                                    "menu_name": resolved_name,
                                    "candidate_id": (
                                        candidate.candidate_id
                                        if candidate
                                        else snapshot.get("provenance", {}).get(
                                            "candidate_id"
                                        )
                                    ),
                                }
                            ],
                            "evidence_ids": [str(snapshot["snapshot_id"])],
                        },
                    )
                    return
                if candidate is not None and offer_snapshot is not None:
                    known = "\n".join(
                        [
                            candidate.name,
                            f"Vendor: {candidate.vendor}",
                            f"Date: {candidate.delivery_date.strftime('%a, %d %b %Y')}",
                            f"Price: {rupiah(candidate.price)}",
                            "",
                            self._evidence_label(
                                offer_snapshot,
                                live=False,
                                subject="menu catalog",
                            ),
                            "Memory has no verified description/composition for "
                            "this menu.",
                        ]
                    )
                    entities = self._candidate_entities({target: [candidate]})
                    self._offer_live_check(
                        turn_id=turn_id,
                        intent=replace(intent, menu_name=candidate.name),
                        question=question,
                        reply_to_message_id=reply_to_message_id,
                        reason=known,
                        resolved_entities=entities,
                    )
                    return
                self._offer_live_check(
                    turn_id=turn_id,
                    intent=intent,
                    question=question,
                    reply_to_message_id=reply_to_message_id,
                    reason=(
                        "Memory has no verified menu detail matching "
                        f"{target.strftime('%a %d %b')}"
                        + (f" and “{requested_name}”." if requested_name else ".")
                    ),
                )
                return

            self._reply(
                "🔎 Checking that Kulina menu detail live now. "
                "No order will be changed.",
                reply_to_message_id,
            )
            resolved_candidate: MenuCandidate | None = None
            detail_snapshot: dict[str, object] | None = None
            offer_snapshot: dict[str, object] | None = None
            orders_live_snapshot: dict[str, object] | None = None
            detail_live_evidence_ids: list[str] = []
            detail_memory_evidence_ids: list[str] = []
            detail_live_succeeded = False
            (
                preexisting_detail,
                preexisting_detail_snapshot,
                preexisting_candidate,
                preexisting_offer_snapshot,
            ) = self._menu_detail_memory(target, requested_name)
            try:
                with self.driver.read_session():
                    active, orders_live_snapshot = (
                        self._capture_active_orders_in_session(
                            source="explicit_live",
                            requested_dates=(target,),
                        )
                    )
                    captured, offer_snapshots, failures = (
                        self._capture_menu_offers_in_session(
                            (target,),
                            source="explicit_live",
                            operation_id=(
                                f"live-detail-{uuid.uuid4().hex[:16]}"
                            ),
                        )
                    )
                    if failures:
                        raise failures[target]
                    candidates = captured[target]
                    offer_snapshot = offer_snapshots[target]
                    if not requested_name:
                        requested_name = next(
                            (
                                item.menu_name
                                for item in active
                                if item.delivery_date == target
                            ),
                            None,
                        )
                    resolved_candidate = self._matching_candidate(
                        candidates,
                        requested_name,
                    )
                    detail = None
                    if resolved_candidate is not None:
                        detail_scope = (
                            f"{target.isoformat()}:"
                            f"{resolved_candidate.candidate_id}"
                        )
                        detail_capture_id = self.store.start_capture_session(
                            "menu_detail",
                            scope=detail_scope,
                            source="explicit_live",
                            locale="id-ID",
                            provenance={
                                "delivery_date": target.isoformat(),
                                "candidate_id": resolved_candidate.candidate_id,
                            },
                        )
                        try:
                            detail = self.driver.menu_detail(resolved_candidate)
                            if detail is None:
                                raise RuntimeError(
                                    "Menu detail sheet returned no verified detail"
                                )
                            detail_snapshot = self._put_menu_detail_memory(
                                detail,
                                resolved_candidate,
                                source="explicit_live",
                                capture_id=detail_capture_id,
                            )
                        except Exception as error:
                            self.store.complete_capture_session(
                                detail_capture_id,
                                complete=False,
                                status="failed",
                                error=(
                                    f"{type(error).__name__}: "
                                    f"{str(error)[:1000]}"
                                ),
                            )
                            raise
                if resolved_candidate is None or detail is None:
                    live_labels = self._evidence_label(
                        offer_snapshot,
                        live=True,
                        subject="Kulina menu catalog",
                    )
                    if orders_live_snapshot is not None:
                        live_labels += "\n" + self._evidence_label(
                            orders_live_snapshot,
                            live=True,
                            subject="Orders",
                        )
                    answer = (
                        "I couldn’t uniquely match that menu in the verified live "
                        "catalog. Ask for the available menus on that date first.\n\n"
                        + live_labels
                    )
                else:
                    assert detail_snapshot is not None
                    answer = format_menu_detail(
                        detail,
                        source_label=(
                            self._evidence_label(
                                detail_snapshot,
                                live=True,
                                subject="Kulina menu detail",
                            )
                            + (
                                "\n"
                                + self._evidence_label(
                                    orders_live_snapshot,
                                    live=True,
                                    subject="Orders",
                                )
                                if orders_live_snapshot is not None
                                else ""
                            )
                        ),
                    )
                detail_live_evidence_ids = [
                    str(snapshot["snapshot_id"])
                    for snapshot in (
                        detail_snapshot,
                        offer_snapshot,
                        orders_live_snapshot,
                    )
                    if snapshot is not None
                ]
                detail_live_succeeded = bool(
                    offer_snapshot is not None
                    and (
                        resolved_candidate is None
                        or detail_snapshot is not None
                    )
                )
            except Exception as error:
                LOG.exception("Live menu detail read failed")
                answer = (
                    "I couldn’t read that live Kulina menu detail just now. "
                    f"Reason: {type(error).__name__}. No order was changed."
                )
                if (
                    preexisting_detail is not None
                    and preexisting_detail_snapshot is not None
                ):
                    answer += "\n\nLast remembered result:\n" + format_menu_detail(
                        preexisting_detail,
                        source_label=self._evidence_label(
                            preexisting_detail_snapshot,
                            live=False,
                            subject="menu detail",
                        ),
                    )
                    resolved_candidate = preexisting_candidate
                    detail_memory_evidence_ids = [
                        str(preexisting_detail_snapshot["snapshot_id"])
                    ]
                    if preexisting_offer_snapshot is not None:
                        detail_memory_evidence_ids.append(
                            str(preexisting_offer_snapshot["snapshot_id"])
                        )
            entity = (
                self._candidate_entities({target: [resolved_candidate]})
                if resolved_candidate
                else []
            )
            evidence_ids = list(
                dict.fromkeys(
                    detail_live_evidence_ids + detail_memory_evidence_ids
                )
            )
            self._reply(
                answer,
                reply_to_message_id,
                metadata={
                    "intent": intent.intent.value,
                    "read_mode": ReadMode.LIVE.value,
                    "requested_read_mode": ReadMode.LIVE.value,
                    "live_succeeded": detail_live_succeeded,
                    "result_sources": (
                        (["live"] if detail_live_evidence_ids else [])
                        + (
                            ["memory"]
                            if detail_memory_evidence_ids
                            else []
                        )
                    ),
                    "live_evidence_ids": detail_live_evidence_ids,
                    "memory_evidence_ids": detail_memory_evidence_ids,
                    "dates": [target.isoformat()],
                    "menu_name": (
                        resolved_candidate.name if resolved_candidate else requested_name
                    ),
                    "resolved_entities": entity,
                    "evidence_ids": evidence_ids,
                },
            )
            return

        if intent.intent in {
            IntentName.RECOMMENDATION,
            IntentName.RECOMMENDATION_EXPLANATION,
        }:
            proposal_row = current or self.store.latest()
            try:
                saved_proposal = (
                    self.store.proposal(str(proposal_row["run_id"]))
                    if proposal_row
                    else None
                )
            except (KeyError, TypeError, ValueError):
                LOG.warning("Ignoring corrupt saved proposal", exc_info=True)
                saved_proposal = None
            saved_dates = (
                {
                    recommendation.delivery_date
                    for recommendation in saved_proposal.recommendations
                }
                if saved_proposal
                else set()
            )
            remembered_recommendation = self._recommendation_memory(
                intent.dates,
                intent.menu_name,
            )
            if (
                intent.read_mode is ReadMode.MEMORY
                and intent.intent is IntentName.RECOMMENDATION_EXPLANATION
            ):
                explanation_sources: list[
                    tuple[Proposal, dict[str, object]]
                ] = []
                if remembered_recommendation:
                    explanation_sources.append(remembered_recommendation)
                if saved_proposal and (
                    not intent.dates
                    or set(intent.dates).issubset(saved_dates)
                ) and (
                    not intent.menu_name
                    or any(
                        item.name.casefold() == intent.menu_name.casefold()
                        for item in saved_proposal.candidates
                    )
                ):
                    explanation_sources.append(
                        (
                            saved_proposal,
                            {
                                "snapshot_id": (
                                    f"proposal:{saved_proposal.run_id}"
                                ),
                                "captured_at": (
                                    saved_proposal.created_at.isoformat()
                                ),
                            },
                        )
                    )
                explanation_sources.sort(
                    key=lambda item: self._captured_at_utc(item[1]),
                    reverse=True,
                )
                if explanation_sources:
                    explanation, evidence = explanation_sources[0]
                    explanation_dates = {
                        item.delivery_date
                        for item in explanation.recommendations
                    }
                    try:
                        self.telegram.send_chat_action()
                    except Exception:
                        LOG.warning(
                            "Unable to send Telegram typing action",
                            exc_info=True,
                        )
                    answer = answer_proposal_question(
                        self.config,
                        explanation,
                        self.store.verified_history(
                            now=datetime.now(self.zone),
                            weeks=self.config.history_weeks,
                        ),
                        question,
                    )
                    entities = self._proposal_entities(explanation)
                    explanation_label = (
                        format_evidence_source(
                            live=False,
                            captured_at=str(evidence["captured_at"]),
                            subject="saved recommendation",
                            timezone_name=self.config.timezone,
                        )
                        + "\n🧠 MEMORY — recommendation inputs use locally "
                        "stored order history and preferences.\nAvailability is "
                        "not confirmed now; use /live to recheck."
                    )
                    self._reply(
                        format_with_evidence(
                            answer,
                            source_label=explanation_label,
                            limit=3_500,
                        ),
                        reply_to_message_id,
                        metadata={
                            "intent": intent.intent.value,
                            "read_mode": ReadMode.MEMORY.value,
                            "dates": [
                                item.isoformat()
                                for item in sorted(explanation_dates)
                            ],
                            "resolved_entities": entities,
                            "evidence_ids": [
                                str(evidence["snapshot_id"])
                            ],
                            "recommendation_snapshot_id": str(
                                evidence["snapshot_id"]
                            ),
                        },
                    )
                    return

            if not intent.dates:
                date_source = (
                    remembered_recommendation[0]
                    if remembered_recommendation
                    else saved_proposal
                )
                if date_source:
                    intent = replace(
                        intent,
                        dates=tuple(
                            sorted(
                                {
                                    item.delivery_date
                                    for item in date_source.recommendations
                                }
                            )
                        ),
                    )
                else:
                    self._reply(
                        "Which Kulina delivery date should I recommend menus for?",
                        reply_to_message_id,
                    )
                    return

            if intent.read_mode is ReadMode.MEMORY:
                offers, snapshots, missing = self._offers_memory(intent.dates)
                if missing:
                    self._offer_live_check(
                        turn_id=turn_id,
                        intent=intent,
                        question=question,
                        reply_to_message_id=reply_to_message_id,
                        reason=(
                            "Memory has no complete menu scan for: "
                            + ", ".join(
                                item.strftime("%a %d %b") for item in missing
                            )
                            + ". I can’t make a grounded recommendation for "
                            "those dates yet."
                        ),
                        resolved_entities=self._candidate_entities(offers),
                    )
                    return
                try:
                    input_ids = [
                        str(snapshot["snapshot_id"])
                        for snapshot in snapshots.values()
                    ]
                    answer, entities, recommendation_snapshot = (
                        self._recommendation_answer(
                            offers,
                            inventory_label=self._menu_evidence_label(
                                snapshots,
                                live=False,
                            ),
                            live=False,
                            inventory_evidence_ids=input_ids,
                        )
                    )
                except RecommendationError as error:
                    self._reply(
                        "I can’t make a guarded recommendation from memory: "
                        f"{error}. Availability is not confirmed now.\n\n"
                        + self._menu_evidence_label(
                            snapshots,
                            live=False,
                        ),
                        reply_to_message_id,
                    )
                    return
                self._reply(
                    answer,
                    reply_to_message_id,
                    metadata={
                        "intent": intent.intent.value,
                        "read_mode": ReadMode.MEMORY.value,
                        "dates": [
                            item.isoformat() for item in intent.dates
                        ],
                        "resolved_entities": entities,
                        "evidence_ids": input_ids
                        + [str(recommendation_snapshot["snapshot_id"])],
                        "recommendation_snapshot_id": str(
                            recommendation_snapshot["snapshot_id"]
                        ),
                    },
                )
                return

            self._reply(
                "🔎 Checking live Kulina menus before recommending. "
                "This read will not change an order.",
                reply_to_message_id,
            )
            live_snapshots: dict[date, dict[str, object]] = {}
            entities: list[dict[str, object]] = []
            recommendation_snapshot: dict[str, object] | None = None
            recommendation_live_evidence_ids: list[str] = []
            recommendation_memory_evidence_ids: list[str] = []
            recommendation_derived_evidence_ids: list[str] = []
            recommendation_live_succeeded = False
            preexisting_offers, preexisting_snapshots, preexisting_missing = (
                self._offers_memory(intent.dates)
            )
            try:
                operation_id = f"live-recommendation-{uuid.uuid4().hex[:16]}"
                with self.driver.read_session():
                    live, live_snapshots, failures = (
                        self._capture_menu_offers_in_session(
                            intent.dates,
                            source="explicit_live",
                            operation_id=operation_id,
                        )
                    )
                live_inventory_ids = [
                    str(snapshot["snapshot_id"])
                    for snapshot in live_snapshots.values()
                ]
                if failures:
                    raise RecommendationError(
                        "Live catalog coverage failed for "
                        + ", ".join(
                            item.isoformat() for item in sorted(failures)
                        )
                        + "; successful dates were saved independently"
                    )
                answer, entities, recommendation_snapshot = (
                    self._recommendation_answer(
                        live,
                        inventory_label=self._menu_evidence_label(
                            live_snapshots,
                            live=True,
                        ),
                        live=True,
                        inventory_evidence_ids=live_inventory_ids,
                    )
                )
                recommendation_live_evidence_ids = live_inventory_ids
                recommendation_derived_evidence_ids = [
                    str(recommendation_snapshot["snapshot_id"])
                ]
                recommendation_live_succeeded = True
            except Exception as error:
                LOG.exception("Live Kulina recommendation failed")
                reason = type(error).__name__
                if isinstance(error, RecommendationError) and str(error).strip():
                    reason += f": {str(error).strip()[:240]}"
                answer = (
                    "I couldn’t complete a live Kulina recommendation just now. "
                    f"Reason: {reason}. No order was changed."
                )
                if preexisting_offers and not preexisting_missing:
                    try:
                        fallback_ids = [
                            str(snapshot["snapshot_id"])
                            for snapshot in preexisting_snapshots.values()
                        ]
                        remembered, entities, fallback_snapshot = (
                            self._recommendation_answer(
                                preexisting_offers,
                                inventory_label=self._menu_evidence_label(
                                    preexisting_snapshots,
                                    live=False,
                                ),
                                live=False,
                                inventory_evidence_ids=fallback_ids,
                            )
                        )
                        answer += "\n\nLast remembered recommendation:\n" + remembered
                        recommendation_snapshot = fallback_snapshot
                        recommendation_memory_evidence_ids = fallback_ids
                        recommendation_derived_evidence_ids = [
                            str(fallback_snapshot["snapshot_id"])
                        ]
                    except RecommendationError:
                        pass
            response_evidence_ids = list(
                dict.fromkeys(
                    recommendation_live_evidence_ids
                    + recommendation_memory_evidence_ids
                    + recommendation_derived_evidence_ids
                )
            )
            self._reply(
                answer,
                reply_to_message_id,
                metadata={
                    "intent": intent.intent.value,
                    "read_mode": ReadMode.LIVE.value,
                    "requested_read_mode": ReadMode.LIVE.value,
                    "live_succeeded": recommendation_live_succeeded,
                    "result_sources": (
                        (
                            ["live"] if recommendation_live_succeeded else []
                        )
                        + (
                            ["memory"]
                            if (
                                recommendation_live_succeeded
                                or recommendation_memory_evidence_ids
                            )
                            else []
                        )
                    ),
                    "live_evidence_ids": recommendation_live_evidence_ids,
                    "memory_evidence_ids": recommendation_memory_evidence_ids,
                    "derived_evidence_ids": recommendation_derived_evidence_ids,
                    "recommendation_input_sources": {
                        "inventory": (
                            "live"
                            if recommendation_live_succeeded
                            else (
                                "memory"
                                if recommendation_memory_evidence_ids
                                else None
                            )
                        ),
                        "order_history": "memory",
                        "preferences": "memory",
                    },
                    "dates": [item.isoformat() for item in intent.dates],
                    "resolved_entities": entities,
                    "evidence_ids": response_evidence_ids,
                    "recommendation_snapshot_id": (
                        str(recommendation_snapshot["snapshot_id"])
                        if recommendation_snapshot is not None
                        else None
                    ),
                },
            )
            return

        if intent.read_mode is ReadMode.LIVE:
            self._reply(
                "I can do a live read when the request identifies what to inspect: "
                "Orders, recent-visible Transactions, or menus for an exact delivery "
                "date. Please name one of those; the iPhone was not opened.",
                reply_to_message_id,
                metadata={
                    "intent": intent.intent.value,
                    "read_mode": ReadMode.LIVE.value,
                    "requested_read_mode": ReadMode.LIVE.value,
                    "live_succeeded": False,
                    "result_sources": [],
                    "live_evidence_ids": [],
                    "memory_evidence_ids": [],
                    "dates": [item.isoformat() for item in intent.dates],
                    "evidence_ids": [],
                },
            )
            return

        memory_bundle = self._memory_bundle(intent.dates)
        has_factual_memory = any(
            (
                memory_bundle.get("orders"),
                memory_bundle.get("transactions"),
                memory_bundle.get("menu_offers"),
                memory_bundle.get("proposal"),
            )
        )
        if has_factual_memory:
            try:
                self.telegram.send_chat_action()
            except Exception:
                LOG.warning("Unable to send Telegram typing action", exc_info=True)
            selected_bundle = self._select_memory_bundle(
                question,
                memory_bundle,
            )
            result = answer_memory_question(
                self.config,
                question,
                selected_bundle,
            )
            if result.get("answerable") is not True:
                missing = str(
                    result.get("missing_coverage")
                    or "The selected memory does not cover that question."
                )
                self._reply(
                    missing
                    + "\n\nThe iPhone was not opened. Ask about Orders, "
                    "recent-visible Transactions, or menus for an exact delivery "
                    "date; use /live when you want that source checked now.",
                    reply_to_message_id,
                    metadata={
                        "intent": intent.intent.value,
                        "read_mode": ReadMode.MEMORY.value,
                        "dates": [
                            item.isoformat() for item in intent.dates
                        ],
                        "memory_missing": True,
                    },
                )
                return
            evidence_index = self._bundle_evidence(memory_bundle)
            cited_ids = [
                str(item) for item in result.get("evidence_ids", [])
            ]
            labels = [
                evidence_index[evidence_id]
                for evidence_id in cited_ids
                if evidence_id in evidence_index
            ]
            resolved_entities: list[dict[str, object]] = []
            proposal_bundle = selected_bundle.get("proposal")
            if (
                isinstance(proposal_bundle, dict)
                and str(proposal_bundle.get("evidence_id")) in cited_ids
                and isinstance(proposal_bundle.get("snapshot"), dict)
            ):
                try:
                    resolved_entities = self._proposal_entities(
                        Proposal.from_dict(proposal_bundle["snapshot"])
                    )
                except (KeyError, TypeError, ValueError):
                    resolved_entities = []
            self._reply(
                format_with_evidence(
                    str(result["answer"]),
                    source_label="\n".join(labels) if labels else None,
                    limit=3_500,
                ),
                reply_to_message_id,
                metadata={
                    "intent": intent.intent.value,
                    "read_mode": ReadMode.MEMORY.value,
                    "dates": [item.isoformat() for item in intent.dates],
                    "evidence_ids": cited_ids,
                    "resolved_entities": resolved_entities,
                },
            )
            return
        else:
            answer = (
                "I can help with Kulina orders, transactions, menus, recommendations, "
                "cancellations, and replacements. Include a delivery date when the "
                "question refers to a specific meal. Account changes, refunds, or "
                "support contact remain guided/manual."
            )
        self._reply(answer, reply_to_message_id)

    def _handle_update(self, update: dict[str, object]) -> bool:
        """Handle one durably persisted Telegram update."""
        callback = update.get("callback_query")
        message = update.get("message")
        if isinstance(callback, dict):
            if not self.telegram.authorized_callback(callback):
                return False
            callback_id = str(callback["id"])
            data = str(callback.get("data", ""))
            if self._handle_live_query_callback(callback, data):
                return True
            if self._handle_pending_action_callback(callback, data):
                return True
            current = self.store.current()
            if not current:
                self.telegram.answer_callback(callback_id, "No active proposal")
                return True
            if self._expire_if_needed(current):
                self.telegram.answer_callback(callback_id, "Proposal expired")
                return True
            run_id = str(current["run_id"])
            token = run_id[:8]
            if data == f"go:{token}:{str(current['approval_hash'])[:12]}":
                if current["status"] != "awaiting_approval":
                    self.telegram.answer_callback(callback_id, "Already processed")
                    return True
                self.store.update_run(run_id, "approved")
                self.telegram.answer_callback(callback_id, "Approval accepted")
                self._execute(run_id)
            elif data == f"refresh:{token}":
                self.telegram.answer_callback(callback_id, "Refreshing")
                callback_message = callback.get("message")
                callback_message_id = (
                    int(callback_message["message_id"])
                    if isinstance(callback_message, dict)
                    and "message_id" in callback_message
                    else None
                )
                self.telegram.send_message(
                    "🔄 Refresh started. I’m checking Kulina live now.",
                    reply_to_message_id=callback_message_id,
                )
                refreshed = self.collect(send=True)
                if (
                    refreshed is None
                    and (still_current := self.store.current())
                    and str(still_current["run_id"]) == run_id
                ):
                    self.store.update_run(run_id, "superseded")
            elif data == f"discard:{token}":
                self.store.update_run(run_id, "discarded")
                self.telegram.answer_callback(callback_id, "Proposal discarded")
                self.telegram.send_message("🗑 Proposal discarded. Nothing was ordered.")
            else:
                self.telegram.answer_callback(callback_id, "Stale action")
            return True

        if not isinstance(message, dict) or not self.telegram.authorized_message(message):
            return False
        raw_text = str(message.get("text", "")).strip()
        text = raw_text.casefold()
        command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
        bare_command = len(text.split(maxsplit=1)) == 1
        reply_to_message_id = (
            int(message["message_id"]) if "message_id" in message else None
        )
        if command in {"/start", "/help"}:
            self._answer_question(raw_text, reply_to_message_id)
        elif command == "/status":
            self._answer_question(raw_text, reply_to_message_id)
        elif command == "/refresh":
            self._reply(
                "🔄 Refresh started. I’m checking Kulina live now.",
                reply_to_message_id,
            )
            current = self.store.current()
            refreshed = self.collect(send=True)
            if (
                refreshed is None
                and current
                and (still_current := self.store.current())
                and str(still_current["run_id"]) == str(current["run_id"])
            ):
                self.store.update_run(str(current["run_id"]), "superseded")
        elif command == "/memory" and bare_command:
            self._memory_overview(reply_to_message_id)
        elif command == "/live" and bare_command:
            self._reply(
                "Use /live followed by a read-only Kulina question, for example "
                "“/live have I ordered for next week?” or "
                "“/live menu apa yang tersedia hari Selasa?”.",
                reply_to_message_id,
            )
        elif command in {"/memory", "/live"}:
            self._answer_question(raw_text, reply_to_message_id)
        elif command == "/discard" or (command == "/cancel" and bare_command):
            current = self.store.current()
            if current:
                self.store.update_run(str(current["run_id"]), "discarded")
            self._reply(
                "Proposal discarded. Existing food orders were not changed.",
                reply_to_message_id,
            )
        elif command == "/forget":
            remainder = (
                text.split(maxsplit=1)[1].strip()
                if len(text.split(maxsplit=1)) == 2
                else ""
            )
            if remainder == "memory":
                self._prepare_forget_memory(reply_to_message_id)
            else:
                forgotten = self.store.forget_conversation()
                self._reply(
                    "🧠 Forgotten: "
                    f"{forgotten['turns']} conversation turns and "
                    f"{forgotten['preferences']} saved preferences.",
                    reply_to_message_id,
                )
        elif text == "go":
            current = self.store.current()
            reply = message.get("reply_to_message")
            expected_message_id = (
                int(current["telegram_message_id"])
                if current and current.get("telegram_message_id")
                else None
            )
            reply_id = int(reply["message_id"]) if isinstance(reply, dict) else None
            if (
                current
                and current["status"] == "awaiting_approval"
                and reply_id == expected_message_id
                and not self._expire_if_needed(current)
            ):
                self.store.update_run(str(current["run_id"]), "approved")
                self._execute(str(current["run_id"]))
            else:
                self._reply(
                    "Reply GO directly to the current proposal, or use its GO button.",
                    reply_to_message_id,
                )
        elif command.startswith("/") and command not in {
            "/orders",
            "/transactions",
            "/cancel",
            "/memory",
            "/live",
        }:
            self._reply(
                "Unknown command.\n\n" + help_message(),
                reply_to_message_id,
            )
        elif raw_text:
            self._answer_question(raw_text, reply_to_message_id)
        else:
            self._reply(help_message(), reply_to_message_id)
        return True

    def _poll_telegram_updates(
        self,
        store: Store,
        telegram: TelegramClient,
        *,
        timeout: int,
        acknowledge: bool,
    ) -> int:
        """Persist updates quickly, optionally acknowledging before slow work."""

        offset_raw = store.meta_get("telegram_update_offset")
        offset = int(offset_raw) if offset_raw is not None else None
        updates = telegram.get_updates(offset, timeout=timeout)
        next_offset = offset
        for update in updates:
            update_id = int(update["update_id"])
            inserted = store.enqueue_telegram_update(update)
            next_offset = max(next_offset or 0, update_id + 1)
            if not inserted or not acknowledge:
                continue
            message = update.get("message")
            callback = update.get("callback_query")
            try:
                if isinstance(message, dict) and telegram.authorized_message(message):
                    raw_text = str(message.get("text", "")).strip()
                    if raw_text:
                        telegram.send_message(
                            "👀 Got it — your Kulina request is queued. I’ll reply "
                            "with the checked result.",
                            reply_to_message_id=(
                                int(message["message_id"])
                                if "message_id" in message
                                else None
                            ),
                        )
                elif (
                    isinstance(callback, dict)
                    and telegram.authorized_callback(callback)
                ):
                    telegram.answer_callback(str(callback["id"]), "Queued")
            except Exception:
                # The update itself is already durable. A transient receipt failure
                # must not prevent the authoritative result from being processed.
                LOG.warning(
                    "Unable to acknowledge queued Telegram update %s",
                    update_id,
                    exc_info=True,
                )
        if next_offset is not None and next_offset != offset:
            store.meta_set("telegram_update_offset", next_offset)
        return len(updates)

    def _telegram_ingress_loop(
        self,
        wake_event: threading.Event,
        stop_event: threading.Event,
    ) -> None:
        ingress_store = Store(self.config.state_db)
        ingress_telegram = TelegramClient(
            self.telegram.token,
            self.telegram.allowed_user_id,
            self.telegram.allowed_chat_id,
        )
        try:
            while not stop_event.is_set():
                try:
                    received = self._poll_telegram_updates(
                        ingress_store,
                        ingress_telegram,
                        timeout=self.config.telegram_long_poll_seconds,
                        acknowledge=True,
                    )
                    if received:
                        wake_event.set()
                except Exception:
                    LOG.exception("Telegram ingress polling failed")
                    stop_event.wait(2)
        finally:
            ingress_store.close()

    def process_updates(self, *, timeout: int = 0, fetch: bool = True) -> int:
        """Persist incoming Telegram updates before processing them."""
        if fetch:
            self._poll_telegram_updates(
                self.store,
                self.telegram,
                timeout=timeout,
                acknowledge=False,
            )
        processed = 0
        while (claimed := self.store.claim_telegram_update()) is not None:
            update_id = int(claimed["update_id"])
            audit("workflow.update.started", update_id=update_id, attempt=int(claimed.get("attempts", 1)))
            self._active_update_id = update_id
            self._active_reply_sequence = 0
            try:
                if self._handle_update(claimed["update"]):
                    processed += 1
                self.store.complete_telegram_update(update_id)
                audit("workflow.update.completed", update_id=update_id)
            except Exception as error:
                audit("workflow.update.failed", update_id=update_id, error=type(error).__name__)
                attempts = int(claimed.get("attempts", 1))
                delay = min(60, 2 ** min(attempts, 5))
                retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
                failure_status = self.store.fail_telegram_update(
                    update_id,
                    f"{type(error).__name__}: {str(error)[:300]}",
                    retry_at,
                    max_attempts=TELEGRAM_UPDATE_MAX_ATTEMPTS,
                )
                if failure_status == "dead_lettered":
                    LOG.exception(
                        "Telegram update %s permanently failed after %s attempts; "
                        "dead-lettered",
                        update_id,
                        attempts,
                    )
                    update_message = claimed["update"].get("message")
                    reply_to_message_id = (
                        int(update_message["message_id"])
                        if isinstance(update_message, dict)
                        and "message_id" in update_message
                        else None
                    )
                    try:
                        self._reply(
                            "⚠️ I couldn’t finish this Kulina request after three "
                            "attempts, so I stopped retrying to avoid duplicates. "
                            "Please use /status before repeating an action.",
                            reply_to_message_id,
                            metadata={
                                "dead_lettered_update_id": update_id,
                                "attempts": attempts,
                            },
                            idempotency_key=(
                                f"telegram:update:{update_id}:dead-letter-notice"
                            ),
                        )
                    except Exception:
                        # _reply persists before sending. A Telegram outage can
                        # therefore leave this alert queued for the daemon without
                        # blocking later inbox updates.
                        LOG.warning(
                            "Dead-letter notice for update %s is queued", update_id,
                            exc_info=True,
                        )
                else:
                    LOG.exception(
                        "Telegram update %s failed on attempt %s; retrying",
                        update_id,
                        attempts,
                    )
                    # Preserve conversational ordering while a failure is still
                    # retryable. Once it is terminally dead-lettered, continue so
                    # one poison update cannot block the rest of the inbox.
                    break
            finally:
                self._active_update_id = None
                self._active_reply_sequence = 0
        return processed

    def _recover_interrupted_pending_actions(self) -> dict[str, int]:
        order_recovery = self.store.recover_order_runs_after_restart()
        if order_recovery["recovery_required"]:
            LOG.error(
                "%s interrupted checkout run(s) require live Kulina "
                "reconciliation and were not retried",
                order_recovery["recovery_required"],
            )
            self._reply(
                "🛑 An interrupted confirmed Kulina checkout has an unknown "
                "outcome and was not retried. Saved Orders/menu state was "
                "invalidated; check Orders live before issuing another order."
            )
        elif order_recovery["blocked"]:
            self._reply(
                "🧪 An approved Kulina checkout was interrupted before it began "
                "and was blocked after restart. No payment retry was attempted."
            )
        enabled_action_types: set[str] = set()
        if self.config.live_cancellation_enabled:
            enabled_action_types.add("cancel_order")
        if (
            self.config.live_cancellation_enabled
            and self.config.live_replacement_enabled
        ):
            enabled_action_types.add("replace_order")
        result = self.store.recover_pending_actions_after_restart(
            enabled_action_types
        )
        for action in self.store.pending_actions_with_status("approved"):
            if str(action["action_type"]) == "forget_memory":
                self._execute_pending_action(str(action["action_id"]))
        if result["blocked"]:
            LOG.warning(
                "Blocked %s approved pending action(s) because their live mutation "
                "feature is disabled",
                result["blocked"],
            )
        if result["recovery_required"]:
            LOG.error(
                "%s interrupted pending action(s) require live Kulina "
                "reconciliation and were not retried",
                result["recovery_required"],
            )
            self._reply(
                "🛑 An interrupted confirmed Kulina action needs manual live "
                "reconciliation and was not retried. Check the Orders schedule "
                "before issuing a new cancellation or replacement."
            )
        elif result["blocked"]:
            self._reply(
                "🧪 A confirmed Kulina mutation was interrupted before execution "
                "and is now blocked because live mutation is disabled. No retry "
                "was attempted."
            )
        return result

    def run_daemon(self) -> None:
        """Run the persistent assistant until launchd or the user stops it."""
        audit("workflow.daemon.started")
        self.store.recover_processing_updates(
            max_attempts=TELEGRAM_UPDATE_MAX_ATTEMPTS
        )
        self._recover_interrupted_pending_actions()
        recovered_live_queries = self.store.recover_running_live_queries()
        if recovered_live_queries["failed"] or recovered_live_queries["expired"]:
            LOG.info(
                "Recovered live-query callbacks after restart: %s failed safely, "
                "%s expired",
                recovered_live_queries["failed"],
                recovered_live_queries["expired"],
            )
        self.store.recover_sending_outbox()
        try:
            self._flush_outbox()
        except Exception:
            LOG.warning("Unable to flush recovered Telegram outbox", exc_info=True)
        try:
            self.telegram.set_commands()
        except Exception:
            LOG.warning("Unable to refresh Telegram commands", exc_info=True)
        LOG.info("Persistent Kulina assistant started")
        wake_event = threading.Event()
        stop_event = threading.Event()
        ingress = threading.Thread(
            target=self._telegram_ingress_loop,
            args=(wake_event, stop_event),
            name="kulina-telegram-ingress",
            daemon=True,
        )
        ingress.start()
        next_scheduled_tick = 0.0
        try:
            while True:
                try:
                    self._flush_outbox()
                    monotonic_now = time.monotonic()
                    if monotonic_now >= next_scheduled_tick:
                        self.scheduled_tick(process_telegram=False)
                        next_scheduled_tick = (
                            monotonic_now + self.config.worker_interval_seconds
                        )
                    processed = self.process_updates(fetch=False)
                    if processed == 0:
                        wake_event.wait(0.5)
                        wake_event.clear()
                except KeyboardInterrupt:
                    LOG.info("Persistent Kulina assistant stopped")
                    return
                except Exception:
                    LOG.exception("Persistent assistant loop failed")
                    stop_event.wait(2)
        finally:
            stop_event.set()
            wake_event.set()
            audit("workflow.daemon.stopped")

    def scheduled_tick(self, *, process_telegram: bool = True) -> None:
        now = datetime.now(self.zone)
        audit("workflow.scheduled_tick.started", process_telegram=process_telegram)
        self._prune_artifacts()
        date_key = now.date().isoformat()
        if (
            now.weekday() == self.config.schedule_weekday
            and (now.hour, now.minute)
            >= (self.config.preflight_hour, self.config.preflight_minute)
            and (now.hour, now.minute)
            < (self.config.schedule_hour, self.config.schedule_minute)
            and self.store.meta_get("last_preflight") != date_key
        ):
            self._daily_preflight(date_key)
        last_collection = self.store.meta_get("last_scheduled_collection")
        if (
            now.weekday() == self.config.schedule_weekday
            and (now.hour, now.minute)
            >= (self.config.schedule_hour, self.config.schedule_minute)
            and last_collection != date_key
        ):
            last_attempt = self.store.meta_get("last_collection_attempt")
            attempt_due = (
                last_attempt is None
                or datetime.fromisoformat(last_attempt) <= now - timedelta(minutes=5)
            )
            if attempt_due:
                audit("workflow.scheduled_collection.started", date=date_key)
                self.store.meta_set("last_collection_attempt", now.isoformat())
                healthy = self.store.meta_get("last_preflight_ok") == date_key
                if not healthy:
                    healthy = self._daily_preflight(date_key)
                if healthy:
                    try:
                        self.collect(send=True)
                        self.store.meta_set("last_scheduled_collection", date_key)
                        audit("workflow.scheduled_collection.completed", date=date_key)
                    except Exception as error:
                        audit("workflow.scheduled_collection.failed", date=date_key, error=type(error).__name__)
                        LOG.exception("Scheduled collection failed")
                        alert_key = f"collection_alert:{date_key}"
                        if self.store.meta_get(alert_key) is None:
                            self.telegram.send_message(
                                "⚠️ Kulina menu collection failed and will retry every "
                                "five minutes. "
                                f"Reason: {type(error).__name__}: "
                                f"{str(error)[:500]}."
                            )
                            self.store.meta_set(alert_key, "sent")
        current = self.store.current()
        if current:
            if current["status"] in {"approved", "executing"}:
                self._execute(str(current["run_id"]))
            else:
                self._expire_if_needed(current)
        if process_telegram:
            self.process_updates()
        audit("workflow.scheduled_tick.completed", process_telegram=process_telegram)
