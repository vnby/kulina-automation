from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
import json
import re
import time
from typing import TypeVar
import urllib.error
import urllib.parse
import urllib.request

from .a11y import (
    find_visible,
    parse_active_orders,
    parse_detail_date,
    parse_elements,
    parse_menu_detail,
    parse_menu_candidates,
    parse_transactions,
)
from .audit import audit
from .config import Config
from .checkout import parse_cart, parse_payment, parse_payment_success
from .guardrails import (
    CheckoutSnapshot,
    GuardrailViolation,
    approved_candidate_ids,
    validate_cart,
    validate_checkout,
)
from .models import (
    ActiveOrder,
    A11yElement,
    MenuCandidate,
    MenuDetail,
    Proposal,
    Rect,
    Transaction,
)

T = TypeVar("T")


class PortalError(RuntimeError):
    pass


class ScreenMismatch(PortalError):
    pass


class PortalClient:
    def __init__(self, config: Config):
        self.config = config
        # ios-portal exposes the foreground app with each /state response.
        # /health is intentionally side-effect free and does not contain it.
        self.last_bundle_identifier = ""

    def request(
        self, method: str, path: str, payload: dict[str, object] | None = None
    ) -> dict[str, object]:
        body = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            self.config.portal_url + path,
            data=body,
            method=method,
            headers={"Content-Type": "application/json"} if body else {},
        )
        delay = 0.4
        started = time.monotonic()
        # Do not log payloads: they can contain accessibility geometry or user data.
        audit("portal.request.started", method=method, path=path)
        for attempt in range(self.config.portal_retry_attempts):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    result = json.load(response)
                audit(
                    "portal.request.succeeded",
                    method=method,
                    path=path,
                    attempt=attempt + 1,
                    duration_ms=round((time.monotonic() - started) * 1000),
                )
                return result
            except urllib.error.HTTPError as error:
                if error.code not in (409, 503) or attempt + 1 >= self.config.portal_retry_attempts:
                    audit(
                        "portal.request.failed",
                        method=method,
                        path=path,
                        attempt=attempt + 1,
                        error=f"HTTP {error.code}",
                        duration_ms=round((time.monotonic() - started) * 1000),
                    )
                    raise PortalError(f"{method} {path} failed with HTTP {error.code}") from error
                audit("portal.request.retrying", method=method, path=path, attempt=attempt + 1, error=f"HTTP {error.code}")
                time.sleep(delay)
                delay = min(delay * 2, 4)
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt + 1 >= self.config.portal_retry_attempts:
                    audit(
                        "portal.request.failed",
                        method=method,
                        path=path,
                        attempt=attempt + 1,
                        error=type(error).__name__,
                        duration_ms=round((time.monotonic() - started) * 1000),
                    )
                    raise PortalError(f"{method} {path} unavailable") from error
                audit("portal.request.retrying", method=method, path=path, attempt=attempt + 1, error=type(error).__name__)
                time.sleep(delay)
                delay = min(delay * 2, 4)
        raise PortalError(f"{method} {path} exhausted retries")

    def health(self) -> dict[str, object]:
        return self.request("GET", "/health")

    def state(self) -> tuple[str, list[A11yElement]]:
        value = self.request("GET", "/state")
        phone_state = value.get("phone_state")
        if isinstance(phone_state, dict):
            package_name = phone_state.get("packageName")
            if isinstance(package_name, str):
                self.last_bundle_identifier = package_name
        tree = str(value.get("a11y_tree", ""))
        if not tree:
            raise PortalError("Portal returned an empty accessibility tree")
        return tree, parse_elements(tree)

    def launch(self, bundle_identifier: str, *, fresh: bool = False) -> None:
        self.request(
            "POST",
            "/inputs/launch",
            {"bundleIdentifier": bundle_identifier, "fresh": fresh},
        )

    def tap(self, rect: Rect) -> None:
        if not rect.visible:
            raise ScreenMismatch("Refusing to tap an invisible element")
        self.request(
            "POST",
            "/gestures/tap",
            {"rect": rect.portal_value(), "count": 1, "longPress": False},
        )

    def swipe(self, x1: float, y1: float, x2: float, y2: float) -> None:
        self.request(
            "POST",
            "/gestures/swipe",
            {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "durationMs": 400},
        )

    def back(self) -> None:
        self.request("POST", "/gestures/back", {})

    def screenshot(self) -> bytes:
        request = urllib.request.Request(
            self.config.portal_url + "/vision/screenshot", method="GET"
        )
        started = time.monotonic()
        audit("portal.screenshot.started")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = response.read()
        except (urllib.error.URLError, TimeoutError) as error:
            audit("portal.screenshot.failed", error=type(error).__name__, duration_ms=round((time.monotonic() - started) * 1000))
            raise PortalError("Screenshot unavailable") from error
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            audit("portal.screenshot.failed", error="invalid_png", duration_ms=round((time.monotonic() - started) * 1000))
            raise PortalError("Portal screenshot is not a PNG")
        audit("portal.screenshot.succeeded", bytes=len(data), duration_ms=round((time.monotonic() - started) * 1000))
        return data


class KulinaDriver:
    TAB_LABELS = {
        "Daily": ("Daily", "Harian"),
        "Orders": ("Orders", "Pesanan"),
        "Transaction": ("Transaction", "Transaksi"),
        "Account": ("Account", "Akun"),
        "Corporate": ("Corporate",),
    }
    DAY_LABELS_ID = ("SEN", "SEL", "RAB", "KAM", "JUM", "SAB", "MIN")

    def __init__(self, portal: PortalClient, config: Config):
        self.portal = portal
        self.config = config
        self._selected_catalog_date: date | None = None

    def _current_bundle_identifier(self) -> str:
        """Return the bundle observed from /state, with legacy fallback."""

        observed = getattr(self.portal, "last_bundle_identifier", "")
        if isinstance(observed, str) and observed:
            return observed
        # Compatibility with older ios-portal builds and test doubles. Current
        # ios-portal deliberately omits this from /health.
        return str(self.portal.health().get("currentBundleIdentifier", ""))

    def launch(self) -> None:
        health = self.portal.health()
        if health.get("status") not in {"ready", "busy"} or not health.get("sessionId"):
            raise PortalError("ios-portal is not healthy")
        self.portal.launch(self.config.kulina_bundle_id)
        deadline = time.monotonic() + 12
        last_bundle = ""
        while time.monotonic() < deadline:
            try:
                tree, _ = self.portal.state()
            except PortalError:
                tree = ""
            last_bundle = self._current_bundle_identifier()
            if (
                last_bundle == self.config.kulina_bundle_id
                and "label: 'Kulina'" in tree
            ):
                return
            time.sleep(0.5)
        raise ScreenMismatch(
            "Kulina did not become foreground-ready "
            f"(current bundle: {last_bundle or 'unknown'})"
        )

    def _restore_previous_bundle(self, previous_bundle: str) -> bool:
        if not previous_bundle or previous_bundle == self.config.kulina_bundle_id:
            return False
        current_bundle = self._current_bundle_identifier()
        # The user may have switched apps while the read was in progress. Never
        # override a foreground choice made after this session activated Kulina.
        if current_bundle != self.config.kulina_bundle_id:
            return False
        self.portal.launch(previous_bundle)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            current_bundle = self._current_bundle_identifier()
            if current_bundle == previous_bundle:
                return True
            if current_bundle != self.config.kulina_bundle_id:
                return False
            time.sleep(0.25)
        raise ScreenMismatch(
            f"Previous iPhone app did not return to foreground: {previous_bundle}"
        )

    @contextmanager
    def read_session(self) -> Iterator["KulinaDriver"]:
        """Open Kulina for a read.

        Best-effort restoration is available only as an explicit opt-in for a
        device whose foreground state is controlled entirely through ios-portal.
        The portal cannot identify apps brought forward manually, so a shared
        iPhone must leave this option disabled and will finish on Kulina.
        """

        previous_bundle = str(
            self.portal.health().get("currentBundleIdentifier", "")
        )
        operation_failed = False
        try:
            self.launch()
            yield self
        except BaseException:
            operation_failed = True
            raise
        finally:
            if getattr(
                self.config, "restore_previous_app_after_reads", False
            ):
                try:
                    self._restore_previous_bundle(previous_bundle)
                except PortalError:
                    if not operation_failed:
                        raise

    @contextmanager
    def mutation_session(self) -> Iterator["KulinaDriver"]:
        """Open Kulina for a guarded mutation and leave it visible for review."""

        self.launch()
        yield self

    def _tap_label(self, label: str, *, contains: bool = False) -> None:
        _, elements = self.portal.state()
        element = find_visible(elements, label, contains=contains)
        if not element:
            raise ScreenMismatch(f"Visible element not found: {label}")
        self.portal.tap(element.rect)
        time.sleep(0.7)

    def _find_visible_any(
        self, labels: tuple[str, ...], *, contains: bool = False
    ) -> A11yElement | None:
        _, elements = self.portal.state()
        return next(
            (
                element
                for label in labels
                if (element := find_visible(elements, label, contains=contains))
            ),
            None,
        )

    def _tap_any(self, labels: tuple[str, ...], *, contains: bool = False) -> None:
        element = self._find_visible_any(labels, contains=contains)
        if not element:
            raise ScreenMismatch(f"Visible element not found: {' / '.join(labels)}")
        self.portal.tap(element.rect)
        time.sleep(0.7)

    @staticmethod
    def _tree_has_label(tree: str, labels: tuple[str, ...]) -> bool:
        return any(f"label: '{label}'" in tree for label in labels)

    def open_tab(self, name: str) -> None:
        labels = self.TAB_LABELS.get(name, (name,))
        tab_labels = tuple(f"{label}\nTab" for label in labels)
        if not self._find_visible_any(tab_labels, contains=True):
            tree, elements = self.portal.state()
            scrim = find_visible(elements, "Scrim")
            if scrim:
                self.portal.tap(scrim.rect)
                time.sleep(0.8)
            elif self._tree_has_label(
                tree, ("Catering Cart", "Keranjang Katering", "Keranjang Catering")
            ):
                self.close_cart()
            else:
                raise ScreenMismatch(
                    f"Unable to normalize before opening tab: {name}"
                )
        self._tap_any(tab_labels, contains=True)
        if name != "Daily":
            self._selected_catalog_date = None

    @staticmethod
    def _is_loading(
        tree: str, elements: list[A11yElement] | None = None
    ) -> bool:
        current_elements = elements if elements is not None else parse_elements(tree)
        return any(
            element.rect.visible
            and (
                element.kind.casefold().startswith("progressindicator")
                or element.label.strip().casefold()
                in {
                    "loading",
                    "loading...",
                    "memuat",
                    "memuat...",
                    "mohon tunggu",
                    "please wait",
                }
            )
            for element in current_elements
        )

    def _wait_for_stable_screen(
        self,
        screen_labels: tuple[str, ...],
        parser: Callable[[str], list[T]],
        description: str,
    ) -> list[T]:
        previous: tuple[T, ...] | None = None
        previous_labels: tuple[str, ...] | None = None
        stable_observations = 0
        last_error = "screen did not become ready"
        for _ in range(12):
            tree, elements = self.portal.state()
            labels = {element.label.strip() for element in elements}
            if not any(label in labels for label in screen_labels):
                previous = None
                previous_labels = None
                stable_observations = 0
                last_error = f"{description} heading is missing"
                time.sleep(0.35)
                continue
            if self._is_loading(tree, elements):
                previous = None
                previous_labels = None
                stable_observations = 0
                last_error = f"{description} is still loading"
                time.sleep(0.35)
                continue
            try:
                current = tuple(parser(tree))
            except ValueError as error:
                previous = None
                previous_labels = None
                stable_observations = 0
                last_error = str(error)
                time.sleep(0.35)
                continue
            current_labels = tuple(
                element.label.strip()
                for element in elements
                if element.label.strip()
            )
            if current == previous and current_labels == previous_labels:
                stable_observations += 1
            else:
                stable_observations = 1
            if stable_observations >= 3:
                return list(current)
            previous = current
            previous_labels = current_labels
            last_error = f"{description} content is still changing"
            time.sleep(0.35)
        raise ScreenMismatch(f"{description} did not stabilize: {last_error}")

    def active_orders(self) -> list[ActiveOrder]:
        self.open_tab("Orders")
        return self._wait_for_stable_screen(
            ("Daily Orders", "Orders", "Pesanan Harian", "Pesanan"),
            parse_active_orders,
            "Orders",
        )

    def transactions(self) -> list[Transaction]:
        self.open_tab("Transaction")
        return self._wait_for_stable_screen(
            ("Transaction", "Transactions", "Transaksi"),
            lambda tree: parse_transactions(
                tree, timezone=getattr(self.config, "timezone", "Asia/Jakarta")
            ),
            "Transactions",
        )

    def transaction_history(
        self,
        cutoff: datetime,
        *,
        max_swipes: int = 40,
    ) -> tuple[list[Transaction], bool]:
        """Read transaction cards until the cutoff or the UI's stable end boundary."""

        if cutoff.tzinfo is None:
            raise ValueError("Transaction-history cutoff must include a timezone")
        if max_swipes <= 0:
            raise ValueError("max_swipes must be positive")
        first_page = self.transactions()
        by_id: dict[str, Transaction] = {}
        unchanged_pages = 0
        previous_ids: tuple[str, ...] | None = None
        complete = False

        for page_number in range(max_swipes + 1):
            page = (
                first_page
                if page_number == 0
                else self._wait_for_stable_screen(
                    ("Transaction", "Transactions", "Transaksi"),
                    lambda tree: parse_transactions(
                        tree,
                        timezone=getattr(
                            self.config, "timezone", "Asia/Jakarta"
                        ),
                    ),
                    "Transactions",
                )
            )
            page_ids = tuple(item.transaction_id for item in page)
            for transaction in page:
                previous = by_id.get(transaction.transaction_id)
                if previous is not None and previous != transaction:
                    raise ScreenMismatch(
                        "A transaction changed while history was being scanned"
                    )
                by_id[transaction.transaction_id] = transaction

            timestamps = [
                item.created_at for item in page if item.created_at is not None
            ]
            if timestamps and min(timestamps) < cutoff:
                complete = True
                break
            if not page:
                complete = True
                break
            if page_ids == previous_ids:
                unchanged_pages += 1
            else:
                unchanged_pages = 0
            if unchanged_pages >= 2:
                complete = True
                break
            if page_number >= max_swipes:
                break
            previous_ids = page_ids
            self.portal.swipe(187, 590, 187, 180)
            time.sleep(0.6)

        result = [
            transaction
            for transaction in by_id.values()
            if transaction.created_at is not None
            and transaction.created_at >= cutoff
        ]
        result.sort(
            key=lambda item: item.created_at or cutoff,
            reverse=True,
        )
        return result, complete

    def _ensure_date_visible(self, target: date) -> None:
        self._selected_catalog_date = None
        labels = (
            f"{target.strftime('%a').upper()}\n{target.day}",
            f"{self.DAY_LABELS_ID[target.weekday()]}\n{target.day}",
        )

        def select_if_visible() -> bool:
            _, elements = self.portal.state()
            element = next(
                (
                    item
                    for label in labels
                    if (item := find_visible(elements, label))
                ),
                None,
            )
            if element:
                self.portal.tap(element.rect)
                self._selected_catalog_date = target
                time.sleep(0.8)
                return True
            return False

        if select_if_visible():
            return

        # Kulina keeps the carousel near the most recently inspected date.
        # Execution checks availability chronologically through Friday, then
        # starts adding from Monday, so look backward first. If the target is
        # actually ahead of the current viewport, the wider forward pass also
        # crosses back over the starting point.
        for _ in range(8):
            self.portal.swipe(55, 105, 330, 105)
            time.sleep(0.5)
            if select_if_visible():
                return
        for _ in range(16):
            self.portal.swipe(330, 105, 55, 105)
            time.sleep(0.5)
            if select_if_visible():
                return
        raise ScreenMismatch(f"Delivery date is not selectable: {target.isoformat()}")

    def candidates_for_date(self, target: date) -> list[MenuCandidate]:
        self.open_tab("Daily")
        self._ensure_date_visible(target)
        return self._wait_for_candidates(target)

    def menu_detail(self, candidate: MenuCandidate) -> MenuDetail:
        """Read and verify one candidate's detail sheet without adding it."""

        self.open_tab("Daily")
        self._ensure_date_visible(candidate.delivery_date)
        available = {
            item.candidate_id: item
            for item in self._wait_for_candidates(candidate.delivery_date)
        }
        if candidate.candidate_id not in available:
            raise ScreenMismatch(f"Menu is unavailable: {candidate.name}")
        card = self._make_candidate_visible(candidate)
        self.portal.tap(card.rect)
        try:
            detail: MenuDetail | None = None
            last_error: ValueError | None = None
            for _ in range(12):
                tree, elements = self.portal.state()
                if (
                    parse_detail_date(tree) != candidate.delivery_date
                    or candidate.name
                    not in {element.label for element in elements}
                    or "label: 'Scrim'" not in tree
                    or not self._tree_has_label(tree, ("Order", "Pesan"))
                ):
                    time.sleep(0.5)
                    continue
                try:
                    detail = parse_menu_detail(tree, candidate)
                except ValueError as error:
                    last_error = error
                    time.sleep(0.5)
                    continue
                if (
                    detail.delivery_date == candidate.delivery_date
                    and detail.name == candidate.name
                ):
                    break
                detail = None
                time.sleep(0.5)
            if detail is None:
                raise ScreenMismatch(
                    f"Menu detail did not load for {candidate.name}: {last_error}"
                )
            if detail.price != candidate.price:
                raise ScreenMismatch("Menu detail price differs from the catalog")
            if (
                detail.vendor
                and detail.vendor.casefold() != candidate.vendor.casefold()
            ):
                raise ScreenMismatch("Menu detail vendor differs from the catalog")
            return detail
        finally:
            self._return_to_daily_from_sheet()

    @staticmethod
    def _candidate_signature(
        candidates: list[MenuCandidate],
    ) -> tuple[tuple[str, str, int], ...]:
        return tuple(
            (candidate.vendor, candidate.name, candidate.price)
            for candidate in candidates
        )

    def _read_candidate_snapshot(
        self, target: date
    ) -> tuple[list[MenuCandidate], list[A11yElement]]:
        last_error = "catalog did not become ready"
        previous_signature: tuple[tuple[str, str, int], ...] | None = None
        previous_labels: tuple[str, ...] | None = None
        for _ in range(12):
            tree, elements = self.portal.state()
            if self._is_loading(tree, elements):
                previous_signature = None
                previous_labels = None
                last_error = "catalog is still loading"
                time.sleep(0.35)
                continue
            try:
                candidates = parse_menu_candidates(tree, target)
            except ValueError as error:
                previous_signature = None
                previous_labels = None
                last_error = str(error)
                time.sleep(0.35)
                continue
            signature = self._candidate_signature(candidates)
            labels = tuple(
                element.label.strip()
                for element in elements
                if element.label.strip()
            )
            if signature == previous_signature and labels == previous_labels:
                return candidates, elements
            previous_signature = signature
            previous_labels = labels
            last_error = "catalog content is still changing"
            time.sleep(0.35)
        raise ScreenMismatch(
            f"Menu catalog did not load for {target.isoformat()}: {last_error}"
        )

    def _probe_catalog_delivery_date(
        self,
        candidates: list[MenuCandidate],
        elements: list[A11yElement] | None = None,
    ) -> date:
        if not candidates:
            raise ScreenMismatch("Cannot verify an empty menu catalog")
        if elements is None:
            _, elements = self.portal.state()
        card = next(
            (
                element
                for candidate in candidates
                if (element := find_visible(elements, candidate.name))
            ),
            None,
        )
        if card is None:
            card = self._make_candidate_visible(candidates[0])
        self.portal.tap(card.rect)
        scrim: A11yElement | None = None
        observed_date: date | None = None
        try:
            for _ in range(12):
                tree, elements = self.portal.state()
                scrim = find_visible(elements, "Scrim")
                observed_date = parse_detail_date(tree)
                if scrim is not None and observed_date is not None:
                    break
                time.sleep(0.5)
        finally:
            if scrim is not None:
                self._return_to_daily_from_sheet(scrim)
        if observed_date is None:
            raise ScreenMismatch(
                "Menu detail did not expose its delivery date"
            )
        return observed_date

    def _wait_for_candidates(self, target: date) -> list[MenuCandidate]:
        if self._selected_catalog_date != target:
            raise ScreenMismatch(
                f"Delivery date was not selected before reading: {target.isoformat()}"
            )
        last_error = "catalog date was not verified"
        last_observed_date: date | None = None
        for _ in range(4):
            before, before_elements = self._read_candidate_snapshot(target)
            observed_date = self._probe_catalog_delivery_date(
                before, before_elements
            )
            if observed_date != target:
                last_observed_date = observed_date
                last_error = (
                    "menu detail belonged to "
                    f"{observed_date.isoformat()}, not {target.isoformat()}"
                )
                # A greyed-out Kulina date leaves the prior available catalog
                # selected. Retap before retrying so normal UI latency cannot
                # be mistaken for an unavailable delivery day.
                self._ensure_date_visible(target)
                time.sleep(0.5)
                continue
            after, _ = self._read_candidate_snapshot(target)
            if self._candidate_signature(before) != self._candidate_signature(after):
                last_error = "catalog changed while its date was being verified"
                time.sleep(0.5)
                continue
            return after
        if last_observed_date is not None and last_observed_date < target:
            # ios-portal does not expose a disabled trait for carousel dates.
            # A stable prior catalog after repeated taps is Kulina's observable
            # no-menu state; never reuse that prior catalog for this date.
            return []
        raise ScreenMismatch(
            f"Menu catalog was stale for {target.isoformat()}: {last_error}"
        )

    def collect_candidates(self, dates: list[date]) -> dict[date, list[MenuCandidate]]:
        result: dict[date, list[MenuCandidate]] = {}
        self.open_tab("Daily")
        for target in dates:
            self._ensure_date_visible(target)
            result[target] = self._wait_for_candidates(target)
        return result

    def _cart_element(self) -> A11yElement | None:
        _, elements = self.portal.state()
        for element in elements:
            if (
                element.rect.visible
                and re.match(
                    r"^\d+ (?:items?|item)\n(?:Catering|Katering)\nRp[\d.]+$",
                    element.label,
                    re.IGNORECASE,
                )
            ):
                return element
        return None

    def _return_to_daily_from_sheet(
        self, known_scrim: A11yElement | None = None
    ) -> None:
        scrim = known_scrim
        if scrim is None:
            _, elements = self.portal.state()
            scrim = find_visible(elements, "Scrim")
        if scrim is None:
            return
        self.portal.tap(scrim.rect)
        time.sleep(0.8)
        tree, _ = self.portal.state()
        if not any(value in tree for value in ("Tab 1 of 5", "Tab 1 dari 5")):
            raise ScreenMismatch("Menu detail sheet did not close")

    def _make_candidate_visible(self, candidate: MenuCandidate) -> A11yElement:
        for _ in range(16):
            _, elements = self.portal.state()
            element = find_visible(elements, candidate.name)
            if element:
                return element
            self.portal.swipe(325, 430, 75, 430)
            time.sleep(0.45)
        raise ScreenMismatch(f"Approved menu is no longer visible: {candidate.name}")

    def add_candidate(self, candidate: MenuCandidate) -> None:
        self.open_tab("Daily")
        self._ensure_date_visible(candidate.delivery_date)
        available = {
            item.candidate_id
            for item in self._wait_for_candidates(candidate.delivery_date)
        }
        if candidate.candidate_id not in available:
            raise ScreenMismatch(f"Approved menu is unavailable: {candidate.name}")
        card = self._make_candidate_visible(candidate)
        self.portal.tap(card.rect)
        time.sleep(0.8)
        tree, elements = self.portal.state()
        if (
            parse_detail_date(tree) != candidate.delivery_date
            or candidate.name not in [element.label for element in elements]
            or f"Rp{candidate.price:,}".replace(",", ".") not in tree
            or not self._tree_has_label(tree, ("Order", "Pesan"))
            or any(status in tree for status in ("• Scheduled", "• Terjadwal"))
        ):
            raise ScreenMismatch("Menu detail does not match the approved candidate")
        # Kulina's React Native sheet does not expose the add button label. The
        # coordinate is permitted only after the full semantic fingerprint above.
        self.portal.tap(Rect(16, 603, 343, 48))
        time.sleep(0.9)
        tree, _ = self.portal.state()
        success_labels = (
            "Succesfully added to cart",
            "Successfully added to cart",
            "Berhasil ditambahkan ke keranjang",
        )
        if not any(label in tree for label in success_labels) or candidate.name not in tree:
            raise ScreenMismatch("Kulina did not confirm the approved cart addition")
        self._return_to_daily_from_sheet()

    def open_cart(self) -> None:
        element = self._cart_element()
        if not element:
            raise ScreenMismatch("No labeled Catering cart is visible")
        self.portal.tap(element.rect)
        time.sleep(0.8)
        tree, _ = self.portal.state()
        if not self._tree_has_label(
            tree, ("Catering Cart", "Keranjang Katering", "Keranjang Catering")
        ):
            raise ScreenMismatch("Catering Cart did not open")

    def close_cart(self) -> None:
        self._tap_any(("Back", "Kembali"))
        tree, _ = self.portal.state()
        if not any(value in tree for value in ("Tab 1 of 5", "Tab 1 dari 5")):
            raise ScreenMismatch("Back did not return from Catering Cart")

    def _scroll_until_visible(self, label: str, max_swipes: int = 8) -> A11yElement:
        for _ in range(max_swipes):
            _, elements = self.portal.state()
            element = find_visible(elements, label)
            if element:
                return element
            self.portal.swipe(187, 590, 187, 180)
            time.sleep(0.5)
        raise ScreenMismatch(f"Unable to reveal control: {label}")

    def cart_snapshot(
        self, approved_candidates: tuple[MenuCandidate, ...]
    ) -> tuple[tuple[MenuCandidate, ...], int]:
        tree, _ = self.portal.state()
        if not self._tree_has_label(
            tree, ("Catering Cart", "Keranjang Katering", "Keranjang Catering")
        ):
            raise ScreenMismatch("Not on Catering Cart")
        # Delivery blocks remain in the tree while off-screen, but Kulina does
        # not materialize the total/payment footer until the cart is scrolled
        # to the bottom.
        self._scroll_until_visible_any(("Select payment", "Pilih pembayaran"))
        tree, _ = self.portal.state()
        return parse_cart(tree, approved_candidates)

    def _scroll_until_visible_any(
        self, labels: tuple[str, ...], max_swipes: int = 8
    ) -> A11yElement:
        for _ in range(max_swipes):
            element = self._find_visible_any(labels)
            if element:
                return element
            self.portal.swipe(187, 590, 187, 180)
            time.sleep(0.5)
        raise ScreenMismatch(f"Unable to reveal control: {' / '.join(labels)}")

    def checkout_and_pay(
        self,
        proposal: Proposal,
        selected: tuple[MenuCandidate, ...],
    ) -> str:
        candidate_map = {
            candidate.candidate_id: candidate for candidate in proposal.candidates
        }
        approved_pairs = tuple(
            (
                candidate_map[item.primary_candidate_id],
                candidate_map[item.backup_candidate_id],
            )
            for item in proposal.recommendations
        )
        approved = approved_candidate_ids(approved_pairs)
        self.open_cart()
        lines, total = self.cart_snapshot(proposal.candidates)
        validate_cart(lines, total, approved, self.config.max_daily_price)
        if {item.candidate_id for item in lines} != {
            item.candidate_id for item in selected
        }:
            raise GuardrailViolation("Final cart differs from selected approved menus")
        select_payment = self._scroll_until_visible_any(
            ("Select payment", "Pilih pembayaran")
        )
        self.portal.tap(select_payment.rect)
        time.sleep(1)
        payment_tree = ""
        for _ in range(12):
            payment_tree, _ = self.portal.state()
            if "label: 'Bayar'" in payment_tree:
                break
            time.sleep(1)
        snapshot = parse_payment(
            payment_tree, lines, total, self.config.max_daily_price
        )
        validate_checkout(snapshot, approved, self.config.max_daily_price)
        _, elements = self.portal.state()
        pay = find_visible(elements, "Bayar")
        if not pay:
            raise GuardrailViolation("Verified Pay button is not visible")
        self.portal.tap(pay.rect)
        for _ in range(30):
            time.sleep(1)
            tree, _ = self.portal.state()
            order_id = parse_payment_success(tree)
            if order_id:
                return order_id
        raise PortalError("Payment result was not confirmed")

    def execute_proposal(
        self, proposal: Proposal
    ) -> tuple[tuple[MenuCandidate, ...], tuple[date, ...], str | None]:
        self.launch()
        tree, _ = self.portal.state()
        prior_success_id = parse_payment_success(tree)
        if prior_success_id:
            # A process may have died after Kulina accepted payment but before state
            # was persisted. Normalize only after the success receipt is visible.
            self.portal.launch(self.config.kulina_bundle_id, fresh=True)
            time.sleep(1)
            active = self.active_orders()
            proposal_dates = {
                item.delivery_date for item in proposal.recommendations
            }
            active_dates = {
                order.delivery_date
                for order in active
                if order.status.casefold()
                in {"scheduled", "terjadwal", "paid", "dibayar"}
            }
            if proposal_dates <= active_dates:
                return (), tuple(sorted(proposal_dates)), prior_success_id
            raise ScreenMismatch(
                "Payment success was visible but active Orders do not match"
            )
        if self._tree_has_label(tree, ("Payment", "Pembayaran")):
            raise ScreenMismatch(
                "Kulina opened on a pending payment screen; refusing to continue"
            )
        if self._tree_has_label(
            tree, ("Catering Cart", "Keranjang Katering", "Keranjang Catering")
        ):
            # An interrupted run may reopen on the persisted cart. Return to
            # Daily before checking active Orders; the cart itself is preserved
            # and reconciled later in this method.
            self.close_cart()
        active = self.active_orders()
        active_dates = {
            order.delivery_date
            for order in active
            if order.status.casefold()
            in {"scheduled", "terjadwal", "paid", "dibayar"}
        }
        candidate_map = {
            candidate.candidate_id: candidate for candidate in proposal.candidates
        }
        selected: list[MenuCandidate] = []
        skipped: list[date] = []
        for recommendation in sorted(
            proposal.recommendations, key=lambda item: item.delivery_date
        ):
            if recommendation.delivery_date in active_dates:
                skipped.append(recommendation.delivery_date)
                continue
            available = {
                item.candidate_id: item
                for item in self.candidates_for_date(recommendation.delivery_date)
                if item.price <= self.config.max_daily_price
            }
            chosen = available.get(recommendation.primary_candidate_id) or available.get(
                recommendation.backup_candidate_id
            )
            if not chosen:
                skipped.append(recommendation.delivery_date)
                continue
            selected.append(candidate_map[chosen.candidate_id])
        if not selected:
            return (), tuple(skipped), None

        # Reconcile an existing cart from a prior interrupted attempt. An unrelated
        # line fails parsing against proposal.candidates and stops the run.
        self.open_tab("Daily")
        cart = self._cart_element()
        already_in_cart: set[str] = set()
        if cart:
            self.open_cart()
            lines, total = self.cart_snapshot(proposal.candidates)
            approved = approved_candidate_ids(
                tuple(
                    (
                        candidate_map[item.primary_candidate_id],
                        candidate_map[item.backup_candidate_id],
                    )
                    for item in proposal.recommendations
                )
            )
            validate_cart(lines, total, approved, self.config.max_daily_price)
            already_in_cart = {item.candidate_id for item in lines}
            self.close_cart()
        for candidate in selected:
            if candidate.candidate_id not in already_in_cart:
                self.add_candidate(candidate)
        order_id = self.checkout_and_pay(proposal, tuple(selected))
        return tuple(selected), tuple(skipped), order_id
