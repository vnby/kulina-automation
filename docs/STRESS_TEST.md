# Kulina Assistant Stress Qualification

The assistant is qualified in layers. Real-device qualification is read-only
unless Alvin separately approves one exact cancellation/replacement exercise.

## Required matrix

- At least 100 English, Indonesian, mixed-language, typo, relative-date, and
  follow-up Telegram messages.
- Memory and live order status, recent-visible transaction reconciliation,
  availability, menu detail, recommendation reasoning, preference updates,
  create-order requests,
  proposal discard, cancellation, replacement, unsupported account/support
  requests, and ambiguous requests.
- `/memory`, `/live`, `/refresh`, Codex-classified English/Indonesian live
  requests, negated live requests, exact-span grounding, classifier failure
  fallback, and the return to memory mode on the next follow-up.
- Missing, expired, and partial memory coverage; complete negative assertions;
  schema-v2 legacy observations and proposals; restart persistence; indefinite
  retention; and confirmed `/forget memory`.
- Timestamped immutable `MEMORY`/`LIVE` labels, separately sourced mixed
  recommendations, and exact Indonesian menu names across capture, storage,
  Codex Q&A, Telegram rendering, migration, and restart.
- The 24-hour `Check Live` callback: resolved absolute dates, expiry, duplicate
  callbacks, restart recovery, and at-most-once physical execution.
- Duplicate, stale, out-of-order, unauthorized, and rapidly repeated Telegram
  messages and callback buttons.
- Process termination before and after durable inbox receipt, action approval,
  cart addition, cancellation confirmation, payment, and Telegram response.
- Telegram outage, Codex timeout/malformed output, portal busy/offline, device
  locked, another foreground app, loading screens, stale inventory, unrelated
  carts, and Indonesian/English accessibility labels.
- Friday capture with zero through five existing orders: Orders plus all five
  weekday catalogs must be scanned, while proposals include only missing dates.
- Per-weekday partial failure: verified dates commit independently, older
  observations survive, and a failed date requiring an order blocks its proposal.

## Invariants

- Every authorized Telegram update has one durable terminal result.
- Slow Codex/iPhone work does not stop ingress from acknowledging and persisting
  later authorized messages.
- A duplicate update or callback cannot execute an action twice.
- Ordinary read-only questions make zero portal calls and always include the
  remembered capture timestamp, even when the observation is stale.
- `/live`, a grounded Codex-classified live request, or `Check Live` is required
  before a read-only question can activate the iPhone. Invalid or unavailable
  Codex output stays in memory mode. A successful live read is persisted and
  the response is rendered from that same observation.
- If matching memory is absent or incomplete, the phone stays untouched and the
  answer discloses the gap. Only a complete capture can assert absence.
- A failed live read reports the failure; any fallback evidence is separately
  labelled as memory.
- No order mutation occurs without an unexpired hash-bound confirmation.
- Every mutation ignores cached state, re-reads the affected live dates, and
  makes stale confirmations no-ops. A verified outcome refreshes memory; an
  uncertain outcome invalidates affected memory.
- Menu labels remain verbatim Kulina labels and never exceed Rp36.000/day.
- Checkout requires Corporate Cash and Rp0 personally due.
- Every session opens and verifies Kulina first. Shared-device sessions leave
  Kulina visible because ios-portal cannot reliably identify an app the user
  brought forward manually.
- Logs never contain Telegram credentials or unredacted payment details.
- Freshness expiry never deletes a successful observation. `/forget memory`
  clears scanned state only after confirmation and preserves operational and
  idempotency audit records.
- Deployment and schema migration perform no automatic bootstrap phone scan.

## Live qualification

1. Snapshot the live Orders schedule and portal-tracked bundle.
2. Leave the iPhone on Home Screen or another app. Ask an ordinary remembered
   Orders/menu question and verify the timestamped `MEMORY` answer is returned
   with zero portal calls and without changing the foreground app.
3. Ask the same question with `/live` or an unambiguous live phrase. Verify
   Codex records a grounded live route, Kulina opens, the answer is labelled
   `LIVE`, the observation is persisted, and no cart/order mutation occurs.
4. Repeat the ordinary question and verify the new observation is used under a
   `MEMORY` label without a second portal call.
5. Verify the starting Orders schedule remains active and Kulina is left visible
   after the explicit live session.
6. Keep cancellation and replacement feature flags disabled.
7. Only after separate approval, choose one future date, record its exact menu
   and transaction context, exercise one confirmed mutation, and restore the
   starting schedule before enabling that mutation class.

Targets are a Telegram acknowledgement within three seconds while the Mac is
online, a typical live read within 45 seconds, and at-most-once mutations across
forced restarts.

The current iPhone automation provisioning profile expires on 1 August 2026.
Renew it before any physical qualification performed after that date.
