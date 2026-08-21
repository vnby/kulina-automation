# Kulina Automation

> An always-on personal food-operations assistant that combines a physical iPhone,
> Telegram, local memory, and AI—without treating AI output as permission to act.

Kulina Automation manages a carefully guarded Kulina ordering workflow on a
physical iPhone. It uses `ios-portal` for device control, a private Telegram
channel for conversation and approvals, SQLite for durable local memory, and a
locally authenticated Codex CLI for intent classification and semantic menu
ranking.

The project is designed around a simple principle: **AI can help understand and
recommend, but only verified app state and explicit human confirmation can
change an order.** Read-only questions are memory-first, so the phone stays
idle unless a live read is explicitly requested.

## What it does

| Capability | How it works |
| --- | --- |
| 🤖 Conversational food assistant | Ask in English or Bahasa Indonesia about orders, menus, availability, transactions, and food preferences through Telegram. |
| 🧠 Durable local memory | Stores structured Kulina observations in SQLite with coverage, provenance, timestamps, and completeness metadata. |
| 📱 Live app verification | Opens and checks the physical Kulina app only for explicit live requests or tightly guarded mutations. |
| 🍱 Personalised recommendations | Ranks available meals from verified menu data and paid-order history—without translating or altering canonical Indonesian menu names. |
| ✅ Human-in-the-loop ordering | Generates an exact proposal; a short-lived, hash-bound Telegram `GO` is required before checkout. |
| 🛡️ Fail-closed safety | Ambiguous screens, stale plans, uncertain mutations, missing labels, and payment mismatches stop the workflow and alert the owner. |

## Architecture at a glance

```text
Telegram ──► intent & guardrails ──► local SQLite memory ──► response
                   │                         ▲
                   │ explicit live request   │ verified observations
                   ▼                         │
             physical iPhone ◄── ios-portal ─┘
                   │
                   └── proposal → exact `GO` → guarded checkout
```

The rest of this README documents the operating contract and deployment details
that make those guarantees concrete.

## Safety contract

- Every Friday at 10:00 Asia/Jakarta, refresh the verified rolling 12-week
  Transactions history, scan and remember Orders, and capture the complete
  Monday–Friday catalog. Proposal creation still skips existing scheduled dates,
  and proposal approval expires after 24 hours.
- Ordinary read-only questions never activate the iPhone. `/live …` or a
  Codex-classified explicit live request grants permission for that message
  only; later follow-ups return to memory unless they independently request
  live data.
- Every factual read is labelled by how that answer was obtained: a fresh
  capture completed for this request (`LIVE`) or a local observation retrieved
  from memory (`MEMORY`), with its capture/check time. The snapshot's original
  capture source remains separate metadata. Codex may classify the requested
  route, but it cannot create or alter an evidence label.
- Kulina stays in Bahasa Indonesia. Menu names are canonical app labels and
  are never translated, renamed, or rewritten by Codex or Telegram.
- A Telegram `GO` authorizes only the shown primary and shown backup.
- Cancellation and replacement require their own exact, expiring, hash-bound
  confirmations; an ordering `GO` never authorizes either action.
- Natural-language order requests and every other mutation re-read fresh live
  state. They can create a proposal, but cannot add or pay until Alvin gives the
  exact proposal's `GO`.
- A menu may cost at most Rp36,000 per delivery date.
- Checkout requires Corporate Cash and Rp0 personally due.
- No cancellation is implemented in the recurring worker.
- New cancellation and replacement flows remain feature-flagged off until a
  separately approved controlled live qualification succeeds.
- The checked-in example keeps live ordering disabled. This Mac's private
  `config.toml` enables it only after fixture replay and physical dry-run pass.
- Unknown screens, unlabeled checkout controls, stale plans, or ambiguous state
  stop the run and send an alert.
- A failed or uncertain mutation invalidates the affected remembered state; it
  cannot make an old observation look authoritative.

## Local prerequisites

- macOS user `alvin` is logged in.
- `com.alvin.ios-portal.supervisor` is healthy at `127.0.0.1:16643`.
- The physical iPhone is connected, trusted, and Kulina is signed in.
- The iPhone may start on Home Screen or another app; each Kulina flow activates
  `id.kulina.app` and verifies it is foreground-ready before reading or tapping.
- The current iPhone automation provisioning profile expires on 1 August 2026
  and must be renewed before physical testing after that date.
- Codex CLI is installed and `codex login status` reports ChatGPT auth.
- Keychain contains:
  - `kulina-automation.telegram-bot-token`
  - `kulina-automation.telegram-user-id`
  - `kulina-automation.telegram-chat-id`

## Commands

```bash
./scripts/kulina doctor
./scripts/kulina status
./scripts/kulina collect --dry-run
./scripts/kulina worker --once
./scripts/install-launch-agent.zsh
```

`collect --dry-run` reads Orders and menus but never adds to the cart. A live
execution requires both `live_ordering_enabled = true` and a fresh Telegram
approval bound to the exact proposal hash.

## Memory-first Telegram reads

Normal Telegram messages can ask about Kulina anytime. The default for every
read-only question is `MEMORY`, regardless of the observation's age:

- `/memory <question>` explicitly restricts an answer to local memory.
- `/live <question>` explicitly opens Kulina and checks live for that message.
- Every normal-language inquiry is classified by the locally authenticated,
  schema-constrained Codex CLI for both semantic intent and requested source.
  Wording such as “live fetch,” “latest,” “right now,” “cek sekarang,” and
  “cek langsung di Kulina” selects live only when Codex grounds that choice in
  an exact phrase from the current message.
- `/live` and `/memory` remain authoritative if they disagree with Codex.
  Invalid, unavailable, low-confidence, or ungrounded Codex routing fails
  closed to memory and does not activate the iPhone.
- `/refresh` is narrower: it checks live specifically to replace the current
  proposal.
- “Next week” and “minggu depan” resolve to the next Monday–Friday in
  Asia/Jakarta for read-only questions. Mutation requests retain their stricter
  date safeguards.

Memory answers start with a label such as
`🧠 MEMORY — captured 25 Jul 2026, 14:02 WIB; Kulina may have changed.` Live
answers start with a label such as
`📱 LIVE — checked Kulina 25 Jul 2026, 20:30 WIB.` A recommendation may identify
remembered menu inventory and preference/history inputs separately. Menu
availability derived from memory is always unconfirmed until live-checked.

When matching memory is absent or incomplete, the bot does not open the iPhone
automatically. It explains the missing date coverage and offers a
`📱 Check Live` button. That button is bound to the resolved intent and absolute
dates, expires after 24 hours, and is idempotent: retries or duplicate callbacks
cannot repeat the physical read. If an explicit live check fails, the bot reports
the failure and may show the last remembered result under a separate memory
label. A live read interrupted by a bot restart is terminal for that button;
send a new `/live` request to try again instead of silently reactivating the
iPhone.

Order status, recent-visible transactions, date-specific offers, menu details,
recommendations, and proposal follow-ups can all be answered from memory.
Transaction questions distinguish purchase time from delivery date. Live history
reads scroll until the 12-week cutoff or Kulina's visible-list boundary, with
transaction-ID deduplication and explicit partial-coverage handling. Broader
questions may use the locally
authenticated Codex CLI with web access disabled and a bounded memory bundle.
Codex may explain only supplied observations: its requested route is not proof
that a live check succeeded, and it cannot forge the actual evidence source,
authorize actions, or invent missing facts.

## Durable local memory

SQLite schema v3 stores structured observations with a capture-session ID, data
kind, exact scope and dates, payload, source, capture and freshness times,
completeness, locale, payload/schema versions, and provenance/evidence IDs.
Successful structured observations are retained locally on this Mac until
explicitly cleared. Freshness windows still indicate whether data is
current-looking, but an expired observation remains queryable as memory. This is
separate from the existing 30-day conversational-context window and 14-day
failure-artifact retention.

The store retains:

- complete Orders observations for their requested date coverage;
- rolling 12-week Transactions observations and paid order items used for ranking;
- semantically verified offers independently for each delivery date;
- verified menu details, composition, price, and delivery window;
- proposal candidates and recommendations;
- structured ad-hoc recommendations with their menu evidence IDs and the exact
  local history/preference inputs used;
- receipts and post-action Orders observations.

Only a complete successful capture can establish absence, such as “no order for
Friday.” A partial or failed scan preserves older successful memory and discloses
the coverage gap. Each weekday catalog is committed independently, so one failed
date cannot replace another date's valid observation. Existing schema-v2
snapshots and completed proposals remain available as legacy memory with their
original timestamps. Captured Kulina menu names remain exactly as shown in
Indonesian; migration, storage, Codex, Telegram formatting, and restart do not
translate or rewrite them.

Use `/forget memory` to prepare a separately confirmed clear of scanned Orders,
Transactions, offers, and menu details. It preserves operational and idempotency
audit records. The existing `/forget` command retains its separate
conversation/preference behavior.

Deployment does not perform a bootstrap phone scan. Existing memory is available
immediately after migration and restart; missing coverage waits for an explicit
live request or the next Friday scan.

Recommendation history is limited by `history_weeks` (12 by default). Only paid,
verified transaction cards and successfully verified bot checkouts are ranking
inputs. The legacy `history` table remains preserved for audit compatibility but
is excluded because it may contain qualification/restoration selections. A
derived bilingual profile counts repeat menus, proteins, spicy cues, snack
bundles, rice styles, and known vendors. Ordering is treated as evidence of a
selection, not proof that the meal was liked.

## Mutation boundary

Ordering, cancellation, replacement, checkout, and reconciliation never trust
cached state for authorization. They open and verify Kulina, re-read the
affected dates, preserve the existing hash-bound confirmation and payment
guardrails, and update memory from the successfully verified live result. A
failed or uncertain outcome invalidates the affected observation so the next
answer cannot silently reuse it.

The persistent bot has a dedicated Telegram ingress loop: it records and
acknowledges new questions while slower iPhone or Codex work is still running.
The worker serializes physical-iPhone work, dead-letters permanently malformed
updates without blocking later questions, and uses idempotency keys so retries
reuse the first stored answer and cannot repeat an action. It understands order
and transaction status, availability, menu details, recommendations, ordering,
cancellation/replacement preparation, proposal discard, read-only preference
summaries, and explicit food-preference updates in English or Indonesian.
Normal-language messages are classified by Codex first; deterministic guards
preserve action safety and correct known read-versus-write ambiguities such as
“What’s my food preference?” versus “I prefer chicken, remember that.”

Every iPhone operation opens and verifies Kulina first. On this shared iPhone,
read-only and confirmed mutation sessions intentionally finish with Kulina
visible. `ios-portal` can identify the last app it launched but cannot reliably
identify an app Alvin opened manually, so automatic app restoration is disabled
to avoid bringing back the wrong app over Alvin's current choice.

See `docs/STRESS_TEST.md` for the qualification matrix and live-mutation gate.
