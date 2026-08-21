# Kulina Personal Assistant

## Outcome

Every Friday at 10:00 WIB, refresh paid Transactions across the rolling 12-week
window, read and remember the active Orders schedule, and capture the complete
next-week Monday–Friday Kulina catalog. Derive a recent ordering profile, curate
a primary and displayed backup only for missing order dates, send the exact
proposal to `@vinbiy_bot`, and wait up to 24 hours for Alvin's `GO`.

After `GO`, re-read live availability, use only the primary or displayed backup,
verify the cart, require Corporate Cash and Rp0 personally due, pay once, verify
the receipt, and report the order ID.

For every read-only Kulina question, answer from durable local memory by default
without activating the iPhone. Clearly identify the evidence as memory or live,
including its capture/check time. Open Kulina only for an explicit one-message
live request or for a guarded mutation.

## Architecture

- A persistent macOS LaunchAgent uses a dedicated Telegram ingress loop for
  immediate durable receipt while one serialized worker performs iPhone work.
- SQLite schema v3 stores a durable inbox/outbox, conversational context,
  capture sessions, structured observations, proposals, pending action hashes,
  idempotency keys, receipts, and confirmed history.
- Each observation includes its data kind, exact date/scope, structured payload,
  source, capture/freshness timestamps, completeness, locale, schema version,
  and provenance. Successful observations remain local and queryable
  indefinitely until manually cleared; freshness expiry does not delete memory.
  The existing 30-day conversational-context window and 14-day failure-artifact
  retention remain separate.
- Schema-v2 snapshots and completed proposals are preserved as legacy memory
  with their original timestamps.
- The physical iPhone is controlled only through the supervised `ios-portal`.
- The app language is Bahasa Indonesia; live Indonesian menu labels are kept
  verbatim from collection through recommendation, approval, cart, and receipt.
- Menu ranking uses the Mac's authenticated `codex exec` with schema output,
  an empty read-only workspace, and no API key. Deterministic local scoring is
  the fallback.
- Telegram secrets and the private user/chat allowlist live in macOS Keychain.
- Telegram assistance is always available. Ordinary order, recent-visible
  transaction, offer, menu-detail, recommendation, and follow-up questions use
  the latest matching local observation, even when its freshness window has
  elapsed.
- `/memory <question>` and `/live <question>` are authoritative one-message
  source controls. Every normal-language inquiry is classified first by the
  schema-constrained local Codex CLI for both intent and requested source.
  A model-selected live route must cite an exact supporting phrase from the
  current message; it is never inherited from context. Invalid or unavailable
  classification fails closed to memory without opening the phone.
- `/refresh` remains a live proposal-replacement operation rather than a general
  memory refresh.
- If memory has no complete matching coverage, no phone session starts
  automatically. Telegram explains the gap and provides a 24-hour,
  intent/date-bound, idempotent `Check Live` callback.
- Every successful live read is persisted first; its response is rendered from
  that same observation. A live failure may be followed by separately labelled
  remembered evidence. A process-interrupted `Check Live` attempt is terminal
  for that button and requires a new explicit `/live` request, preserving
  at-most-once physical execution.
- General Q&A gives Codex only a bounded relevant memory bundle. A routing
  classification is distinct from actual evidence: Codex cannot forge the
  evidence source, alter its immutable label, authorize actions, or invent
  absent data.

## Capture and query rules

- Every factual result is introduced by an immutable timestamped source label:
  `🧠 MEMORY — captured …; Kulina may have changed.` or
  `📱 LIVE — checked Kulina ….` Mixed recommendations identify the inventory and
  preference/history sources separately.
- Read-only “next week” and “minggu depan” resolve to the next Monday–Friday in
  Asia/Jakarta. Mutations retain stricter explicit-date safeguards.
- Complete Orders observations carry their requested date coverage. Only a
  complete successful capture can establish that a date has no order.
- Transactions are scrolled to the configured 12-week cutoff or Kulina's
  visible-list boundary, deduplicated by transaction ID, and stored with explicit
  complete/partial coverage. Purchase time and delivery date are not conflated.
- Recommendation inputs include only paid transaction items and verified
  checkouts in that rolling window. Legacy qualification/restoration history is
  retained for audit but excluded from ranking.
- Offers are semantically verified and stored independently for each delivery
  date. Details store the verified name, description/composition, price, and
  delivery window.
- Friday capture scans all five weekdays, including dates already ordered.
  Successfully verified dates commit independently. Failure on one date leaves
  older memory intact; failure on a date that needs an order blocks that
  proposal rather than fabricating candidates.
- Evidence IDs and resolved entities are retained in conversation metadata so a
  follow-up such as “is the second one spicy?” stays attached to the intended
  remembered menu.
- Ad-hoc recommendations are retained as structured observations containing the
  selected primary/backup, reason, inventory evidence IDs, and bounded local
  history/preference inputs.
- `/forget memory` requires a separate confirmation. It clears scanned Orders,
  Transactions, offers, and menu details while preserving operational and
  idempotency audit records. `/forget` retains its existing
  conversation/preference scope.
- Migration and daemon restart do not trigger an automatic bootstrap scan.
  Existing memory is immediately usable; missing data waits for `/live`, a
  strong live request, `Check Live`, or the next Friday run.

## Guardrails

- Maximum Rp36,000 per date.
- Corporate Cash must cover the complete cart; personal amount due must be Rp0.
- Approval is bound to a SHA-256 digest of dates, primary/backup IDs, and prices.
- Free-form Q&A cannot add or pay. A natural-language order request may prepare
  or replace a proposal, but only the GO button or a direct `GO` reply to that
  exact proposal can authorize execution.
- Ordering, cancellation, replacement, checkout, and reconciliation always
  re-read fresh live state and ignore cached state for authorization.
- Every physical-iPhone flow activates `id.kulina.app` and waits until both the
  foreground bundle and Kulina accessibility tree are confirmed.
- Shared-device flows leave Kulina visible after a read. The portal cannot
  reliably identify an app brought forward manually, so restoring its
  last-tracked bundle is disabled rather than risk opening the wrong app.
- Existing scheduled dates are skipped; recurring cancellation is unsupported.
- Cancellation and replacement use separate 15-minute, hash-bound confirmations
  and remain disabled until their controlled live qualification succeeds.
- If primary sells out, use the shown backup. If both sell out, skip that date.
- Unknown screens, unrelated cart items, personal payment methods, disabled Pay,
  mismatched totals, or stale approval stop the run.
- Checkout is not opened until all additions are complete and the cart matches.
- A verified live result is immediately remembered. A failed or uncertain
  mutation invalidates the affected remembered state until a later complete
  observation replaces it.

## Validation

- Unit tests cover accessibility parsing, scheduling, proposal hashes, Telegram
  allowlists, Codex output validation, cart parsing, and payment guardrails.
- Memory tests cover schema-v2 migration, expired observation retrieval,
  indefinite/restart persistence, partial coverage, negative assertions, manual
  clearing, legacy proposals, exact Indonesian names, live callbacks, and zero
  portal calls for ordinary questions.
- Weekly-capture tests require all five weekdays to be scanned even if every day
  already has an order, while proposal logic continues to skip ordered dates.
- The preserved real five-item fixture must parse as five lines, Rp180,000,
  Corporate Cash, and Rp0 due.
- The preserved personal-payment fixture must be rejected.
- Physical dry-run must detect already scheduled dates without touching the cart.
- LaunchAgent, portal, Telegram, and ChatGPT-authenticated Codex health must pass.
- A read-only physical smoke test must first prove that a memory question leaves
  the iPhone's other app/Home Screen untouched, then prove that an explicit live
  request opens Kulina, carries a live label, updates memory, and makes no
  cart/order change.
- The current iPhone automation provisioning profile expires on 1 August 2026;
  renew it before physical testing after that date.
