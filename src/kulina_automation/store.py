from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
from typing import Any

from .models import MenuCandidate, Proposal, Transaction


SCHEMA_VERSION = 4
SCANNED_MEMORY_KINDS = (
    "orders",
    "transactions",
    "menu_offers",
    "menu_detail",
)

MIGRATIONS = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        approval_hash TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        proposal_json TEXT NOT NULL,
        telegram_message_id INTEGER,
        error TEXT
    );
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS history (
        delivery_date TEXT NOT NULL,
        menu_name TEXT NOT NULL,
        vendor TEXT NOT NULL,
        price INTEGER NOT NULL,
        source_run_id TEXT NOT NULL,
        PRIMARY KEY (delivery_date, menu_name)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS telegram_inbox (
        update_id INTEGER PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        update_json TEXT NOT NULL,
        status TEXT NOT NULL,
        received_at TEXT NOT NULL,
        available_at TEXT NOT NULL,
        claimed_at TEXT,
        completed_at TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT
    );
    CREATE INDEX IF NOT EXISTS telegram_inbox_ready
        ON telegram_inbox(status, available_at, update_id);

    CREATE TABLE IF NOT EXISTS telegram_outbox (
        outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
        idempotency_key TEXT NOT NULL UNIQUE,
        method TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        available_at TEXT NOT NULL,
        claimed_at TEXT,
        completed_at TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        telegram_message_id INTEGER,
        error TEXT
    );
    CREATE INDEX IF NOT EXISTS telegram_outbox_ready
        ON telegram_outbox(status, available_at, outbox_id);

    CREATE TABLE IF NOT EXISTS conversation_turns (
        turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at TEXT NOT NULL,
        chat_id INTEGER,
        user_id INTEGER,
        telegram_message_id INTEGER,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX IF NOT EXISTS conversation_turns_recent
        ON conversation_turns(created_at DESC, turn_id DESC);

    CREATE TABLE IF NOT EXISTS preferences (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        source TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS snapshots (
        snapshot_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        source TEXT,
        captured_at TEXT NOT NULL,
        expires_at TEXT
    );
    CREATE INDEX IF NOT EXISTS snapshots_latest
        ON snapshots(kind, captured_at DESC);

    CREATE TABLE IF NOT EXISTS pending_actions (
        action_id TEXT PRIMARY KEY,
        action_type TEXT NOT NULL,
        status TEXT NOT NULL,
        approval_hash TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        approved_at TEXT,
        claimed_at TEXT,
        completed_at TEXT,
        telegram_message_id INTEGER,
        result_json TEXT,
        error TEXT
    );
    CREATE INDEX IF NOT EXISTS pending_actions_current
        ON pending_actions(status, expires_at, created_at DESC);

    CREATE TABLE IF NOT EXISTS idempotency_keys (
        idempotency_key TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_hash TEXT,
        result_json TEXT,
        error TEXT
    );
    CREATE INDEX IF NOT EXISTS idempotency_keys_status
        ON idempotency_keys(scope, status, updated_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS capture_sessions (
        capture_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        scope TEXT NOT NULL,
        source TEXT NOT NULL,
        status TEXT NOT NULL,
        complete INTEGER NOT NULL DEFAULT 0,
        started_at TEXT NOT NULL,
        observed_at TEXT,
        completed_at TEXT,
        payload_schema_version INTEGER NOT NULL DEFAULT 1,
        locale TEXT,
        provenance_json TEXT NOT NULL DEFAULT '{}',
        error TEXT,
        memory_cleared_at TEXT
    );
    CREATE INDEX IF NOT EXISTS capture_sessions_lookup
        ON capture_sessions(kind, scope, complete, observed_at DESC);

    CREATE TABLE IF NOT EXISTS live_query_callbacks (
        query_key TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        scope TEXT NOT NULL,
        request_json TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        claimed_at TEXT,
        completed_at TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        capture_id TEXT,
        snapshot_id TEXT,
        result_json TEXT,
        error TEXT,
        memory_cleared_at TEXT
    );
    CREATE INDEX IF NOT EXISTS live_query_callbacks_ready
        ON live_query_callbacks(status, expires_at, created_at);
    CREATE INDEX IF NOT EXISTS live_query_callbacks_scope
        ON live_query_callbacks(kind, scope, created_at DESC);
    """,
    """
    CREATE TABLE IF NOT EXISTS verified_order_history (
        transaction_id TEXT NOT NULL,
        item_index INTEGER NOT NULL,
        ordered_at TEXT NOT NULL,
        menu_name TEXT NOT NULL,
        status TEXT NOT NULL,
        total INTEGER NOT NULL,
        day_count INTEGER NOT NULL,
        vendor TEXT,
        delivery_date TEXT,
        source TEXT NOT NULL,
        capture_id TEXT,
        PRIMARY KEY(transaction_id, item_index)
    );
    CREATE INDEX IF NOT EXISTS verified_order_history_recent
        ON verified_order_history(ordered_at DESC, transaction_id, item_index);
    """,
)

# Kept as a public compatibility constant for callers that imported the original
# module-level schema during early development.
SCHEMA = "\n".join(MIGRATIONS)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | str | None = None) -> str:
    if value is None:
        value = _now()
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("Timestamp strings must include a timezone")
        return parsed.astimezone(timezone.utc).isoformat()
    if value.tzinfo is None:
        raise ValueError("Timestamps must include a timezone")
    return value.astimezone(timezone.utc).isoformat()


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def pending_action_identity(
    action_type: str,
    payload: dict[str, Any],
    expires_at: datetime | str,
    idempotency_key: str,
) -> tuple[str, str]:
    """Return a deterministic action ID and approval hash bound to exact inputs."""

    envelope = {
        "action_type": action_type,
        "expires_at": _iso(expires_at),
        "idempotency_key": idempotency_key,
        "payload": payload,
    }
    digest = hashlib.sha256(_canonical_json(envelope).encode()).hexdigest()
    # Callbacks use the first eight action-ID characters as a compact token.
    # Keep the digest first (after a short namespace) so that token retains
    # twenty bits of entropy instead of mostly containing a static prefix.
    return f"pa_{digest[:24]}", digest


def _decoded_row(row: sqlite3.Row | None, *json_columns: str) -> dict[str, Any] | None:
    if row is None:
        return None
    result = dict(row)
    for column in json_columns:
        raw = result.get(f"{column}_json")
        if raw is not None:
            result[column] = json.loads(raw)
    return result


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.connection = sqlite3.connect(path, timeout=5)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA synchronous = FULL")
        self._migrate()
        path.chmod(0o600)

    def _migrate(self) -> None:
        current = int(self.connection.execute("PRAGMA user_version").fetchone()[0])
        if current > SCHEMA_VERSION:
            raise RuntimeError(
                f"State database schema {current} is newer than supported "
                f"schema {SCHEMA_VERSION}"
            )
        for version in range(current + 1, SCHEMA_VERSION + 1):
            try:
                # ``executescript`` commits any transaction opened before it.
                # Put BEGIN inside the script so the schema statements and the
                # Python-driven v3 backfill remain one atomic migration.
                self.connection.executescript(
                    "BEGIN IMMEDIATE;\n" + MIGRATIONS[version - 1]
                )
                if version == 3:
                    self._migrate_snapshot_memory_v3()
                self.connection.execute(
                    "INSERT OR REPLACE INTO schema_migrations(version,applied_at) "
                    "VALUES(?,?)",
                    (version, _iso()),
                )
                self.connection.execute(f"PRAGMA user_version = {version}")
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def _migrate_snapshot_memory_v3(self) -> None:
        columns = {
            str(row["name"])
            for row in self.connection.execute("PRAGMA table_info(snapshots)")
        }
        additions = {
            "capture_id": "TEXT",
            "scope": "TEXT NOT NULL DEFAULT 'global'",
            "complete": "INTEGER NOT NULL DEFAULT 1",
            "payload_schema_version": "INTEGER NOT NULL DEFAULT 1",
            "locale": "TEXT",
            "provenance_json": "TEXT NOT NULL DEFAULT '{}'",
        }
        for column, declaration in additions.items():
            if column not in columns:
                self.connection.execute(
                    f"ALTER TABLE snapshots ADD COLUMN {column} {declaration}"
                )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS snapshots_kind_scope_latest
            ON snapshots(kind,scope,complete,captured_at DESC)
            """
        )
        self.connection.execute(
            """
            INSERT OR IGNORE INTO capture_sessions(
                capture_id,kind,scope,source,status,complete,started_at,
                observed_at,completed_at,payload_schema_version,locale,
                provenance_json
            )
            SELECT
                'legacy_' || snapshot_id,
                kind,
                COALESCE(NULLIF(scope,''),'global'),
                COALESCE(NULLIF(source,''),'legacy-v2'),
                CASE WHEN complete=1 THEN 'completed' ELSE 'partial' END,
                complete,
                captured_at,
                captured_at,
                captured_at,
                payload_schema_version,
                locale,
                CASE
                    WHEN provenance_json='{}'
                    THEN '{"migrated_from":"v2_snapshots"}'
                    ELSE provenance_json
                END
            FROM snapshots
            """
        )
        self.connection.execute(
            """
            UPDATE snapshots
            SET capture_id=COALESCE(capture_id,'legacy_' || snapshot_id),
                scope=COALESCE(NULLIF(scope,''),'global'),
                source=COALESCE(NULLIF(source,''),'legacy-v2'),
                provenance_json=CASE
                    WHEN provenance_json='{}'
                    THEN '{"migrated_from":"v2_snapshots"}'
                    ELSE provenance_json
                END
            """
        )

    def close(self) -> None:
        self.connection.close()

    def put_proposal(self, proposal: Proposal, status: str = "awaiting_approval") -> None:
        now = datetime.now(proposal.created_at.tzinfo).isoformat()
        self.connection.execute(
            """
            INSERT INTO runs (
                run_id,status,created_at,updated_at,approval_hash,expires_at,proposal_json
            ) VALUES (?,?,?,?,?,?,?)
            """,
            (
                proposal.run_id,
                status,
                proposal.created_at.isoformat(),
                now,
                proposal.approval_hash,
                proposal.expires_at.isoformat(),
                json.dumps(proposal.to_dict(), separators=(",", ":")),
            ),
        )
        self.connection.commit()

    def current(self) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT * FROM runs
            WHERE status IN ('awaiting_approval','approved','executing')
            ORDER BY created_at DESC LIMIT 1
            """
        ).fetchone()
        return dict(row) if row else None

    def get(self, run_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return dict(row) if row else None

    def latest(self) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM runs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def proposal(self, run_id: str) -> Proposal:
        row = self.get(run_id)
        if not row:
            raise KeyError(run_id)
        return Proposal.from_dict(json.loads(row["proposal_json"]))

    def update_run(self, run_id: str, status: str, **values: object) -> None:
        allowed = {"telegram_message_id", "error"}
        if set(values) - allowed:
            raise ValueError("Unsupported run fields")
        assignments = ["status = ?", "updated_at = ?"]
        parameters: list[object] = [status, datetime.now().astimezone().isoformat()]
        for key, value in values.items():
            assignments.append(f"{key} = ?")
            parameters.append(value)
        parameters.append(run_id)
        self.connection.execute(
            f"UPDATE runs SET {', '.join(assignments)} WHERE run_id = ?",
            parameters,
        )
        self.connection.commit()

    def recover_order_runs_after_restart(
        self,
        *,
        recovered_at: datetime | str | None = None,
    ) -> dict[str, int]:
        """Never replay a confirmed checkout after process interruption."""

        timestamp = _iso(recovered_at)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            blocked = self.connection.execute(
                """
                UPDATE runs
                SET status='blocked',updated_at=?,
                    error='Approved checkout was not replayed after restart.'
                WHERE status='approved'
                """,
                (timestamp,),
            ).rowcount
            executing_rows = self.connection.execute(
                """
                SELECT run_id,proposal_json FROM runs WHERE status='executing'
                """
            ).fetchall()
            for row in executing_rows:
                invalidation_keys = [
                    "memory_invalidated:orders:active_schedule"
                ]
                recovery_error = (
                    "Interrupted checkout was not retried; verify live Kulina "
                    "state."
                )
                try:
                    proposal = Proposal.from_dict(
                        json.loads(row["proposal_json"])
                    )
                except (
                    json.JSONDecodeError,
                    KeyError,
                    TypeError,
                    ValueError,
                ):
                    recovery_error = (
                        "Interrupted checkout had unreadable saved details and "
                        "was not retried; verify live Kulina state."
                    )
                else:
                    invalidation_keys.extend(
                        (
                            "memory_invalidated:menu_offers:"
                            + recommendation.delivery_date.isoformat()
                        )
                        for recommendation in proposal.recommendations
                    )
                for key in invalidation_keys:
                    self.connection.execute(
                        """
                        INSERT INTO meta(key,value) VALUES(?,?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value
                        """,
                        (key, timestamp),
                    )
                self.connection.execute(
                    """
                    UPDATE runs
                    SET status='recovery_required',updated_at=?,
                        error=?
                    WHERE run_id=? AND status='executing'
                    """,
                    (timestamp, recovery_error, str(row["run_id"])),
                )
            self.connection.commit()
            return {
                "blocked": blocked,
                "recovery_required": len(executing_rows),
            }
        except Exception:
            self.connection.rollback()
            raise

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def meta_set(self, key: str, value: str | int) -> None:
        self.connection.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.connection.commit()

    def history(self) -> list[dict[str, Any]]:
        return self.verified_history()

    def verified_history(
        self,
        *,
        now: datetime | None = None,
        weeks: int = 12,
    ) -> list[dict[str, Any]]:
        if weeks <= 0:
            raise ValueError("History window must be positive")
        observed = now or _now()
        if observed.tzinfo is None:
            raise ValueError("History timestamp must include a timezone")
        cutoff = observed.astimezone(timezone.utc) - timedelta(weeks=weeks)
        rows = self.connection.execute(
            """
            SELECT transaction_id,item_index,ordered_at,menu_name,status,total,
                   day_count,COALESCE(vendor,'') AS vendor,delivery_date,source,
                   capture_id
            FROM verified_order_history
            WHERE ordered_at >= ?
            ORDER BY ordered_at DESC,transaction_id,item_index
            """,
            (_iso(cutoff),),
        ).fetchall()
        return [dict(row) for row in rows]

    def upsert_transaction_history(
        self,
        transactions: list[Transaction] | tuple[Transaction, ...],
        *,
        source: str,
        capture_id: str | None = None,
    ) -> int:
        """Persist only paid transaction cards as verified recommendation input."""

        verified_statuses = {"paid", "lunas", "completed", "selesai"}
        inserted = 0
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            for transaction in transactions:
                if (
                    transaction.created_at is None
                    or transaction.status.strip().casefold() not in verified_statuses
                ):
                    continue
                for item_index, menu_name in enumerate(transaction.item_names):
                    self.connection.execute(
                        """
                        INSERT INTO verified_order_history(
                            transaction_id,item_index,ordered_at,menu_name,status,
                            total,day_count,vendor,delivery_date,source,capture_id
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(transaction_id,item_index) DO UPDATE SET
                            ordered_at=excluded.ordered_at,
                            menu_name=excluded.menu_name,
                            status=excluded.status,
                            total=excluded.total,
                            day_count=excluded.day_count,
                            vendor=COALESCE(
                                verified_order_history.vendor,excluded.vendor
                            ),
                            delivery_date=COALESCE(
                                verified_order_history.delivery_date,
                                excluded.delivery_date
                            ),
                            source=excluded.source,
                            capture_id=excluded.capture_id
                        """,
                        (
                            transaction.transaction_id,
                            item_index,
                            _iso(transaction.created_at),
                            menu_name,
                            transaction.status,
                            transaction.total,
                            transaction.day_count,
                            None,
                            None,
                            source,
                            capture_id,
                        ),
                    )
                    inserted += 1
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        return inserted

    def add_verified_order(
        self,
        transaction_id: str,
        ordered_at: datetime,
        selected: tuple[MenuCandidate, ...] | list[MenuCandidate],
        *,
        source: str,
    ) -> None:
        """Remember a successfully verified checkout before it appears in Transactions."""

        if ordered_at.tzinfo is None:
            raise ValueError("Order timestamp must include a timezone")
        total = sum(item.price for item in selected)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            for item_index, candidate in enumerate(selected):
                self.connection.execute(
                    """
                    INSERT INTO verified_order_history(
                        transaction_id,item_index,ordered_at,menu_name,status,
                        total,day_count,vendor,delivery_date,source,capture_id
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,NULL)
                    ON CONFLICT(transaction_id,item_index) DO UPDATE SET
                        ordered_at=excluded.ordered_at,
                        menu_name=excluded.menu_name,
                        status=excluded.status,
                        total=excluded.total,
                        day_count=excluded.day_count,
                        vendor=excluded.vendor,
                        delivery_date=excluded.delivery_date,
                        source=excluded.source
                    """,
                    (
                        transaction_id,
                        item_index,
                        _iso(ordered_at),
                        candidate.name,
                        "paid",
                        total,
                        len(selected),
                        candidate.vendor,
                        candidate.delivery_date.isoformat(),
                        source,
                    ),
                )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def add_history(
        self,
        delivery_date: str,
        menu_name: str,
        vendor: str,
        price: int,
        source_run_id: str,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO history(delivery_date,menu_name,vendor,price,source_run_id)
            VALUES(?,?,?,?,?)
            ON CONFLICT(delivery_date,menu_name) DO UPDATE SET
              vendor=excluded.vendor,
              price=excluded.price,
              source_run_id=excluded.source_run_id
            """,
            (delivery_date, menu_name, vendor, price, source_run_id),
        )
        self.connection.commit()

    def recommendation_preferences(self) -> dict[str, Any]:
        """Return explicit food statements, excluding interrogative misclassifications."""

        result: dict[str, Any] = {}
        for key, value in self.preferences().items():
            statement = (
                str(value.get("statement", "")).strip()
                if isinstance(value, dict)
                else ""
            )
            lowered = statement.casefold()
            if (
                statement.endswith("?")
                and not any(
                    phrase in lowered
                    for phrase in (
                        "i like",
                        "i love",
                        "i prefer",
                        "aku suka",
                        "saya suka",
                        "lebih suka",
                        "don't like",
                        "tidak suka",
                    )
                )
            ):
                continue
            result[key] = value
        return result

    # Telegram inbox -----------------------------------------------------

    def enqueue_telegram_update(
        self,
        update: dict[str, Any],
        received_at: datetime | str | None = None,
    ) -> bool:
        update_id = int(update["update_id"])
        timestamp = _iso(received_at)
        cursor = self.connection.execute(
            """
            INSERT OR IGNORE INTO telegram_inbox(
                update_id,idempotency_key,update_json,status,received_at,available_at
            ) VALUES(?,?,?,?,?,?)
            """,
            (
                update_id,
                f"telegram:update:{update_id}",
                _canonical_json(update),
                "pending",
                timestamp,
                timestamp,
            ),
        )
        self.connection.commit()
        if cursor.rowcount == 0:
            row = self.connection.execute(
                "SELECT update_json FROM telegram_inbox WHERE update_id=?",
                (update_id,),
            ).fetchone()
            if row is None or row["update_json"] != _canonical_json(update):
                raise ValueError("Telegram update ID was reused with different contents")
        return cursor.rowcount == 1

    def claim_telegram_update(
        self, now: datetime | str | None = None
    ) -> dict[str, Any] | None:
        timestamp = _iso(now)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                """
                SELECT * FROM telegram_inbox
                WHERE status IN ('pending','failed') AND available_at <= ?
                ORDER BY update_id LIMIT 1
                """,
                (timestamp,),
            ).fetchone()
            if row is None:
                self.connection.commit()
                return None
            self.connection.execute(
                """
                UPDATE telegram_inbox
                SET status='processing', claimed_at=?, attempts=attempts+1, error=NULL
                WHERE update_id=?
                """,
                (timestamp, int(row["update_id"])),
            )
            updated = self.connection.execute(
                "SELECT * FROM telegram_inbox WHERE update_id=?",
                (int(row["update_id"]),),
            ).fetchone()
            self.connection.commit()
            return _decoded_row(updated, "update")
        except Exception:
            self.connection.rollback()
            raise

    def complete_telegram_update(
        self, update_id: int, completed_at: datetime | str | None = None
    ) -> None:
        self.connection.execute(
            """
            UPDATE telegram_inbox
            SET status='completed', completed_at=?, error=NULL
            WHERE update_id=?
            """,
            (_iso(completed_at), update_id),
        )
        self.connection.commit()

    def fail_telegram_update(
        self,
        update_id: int,
        error: str,
        retry_at: datetime | str | None = None,
        *,
        max_attempts: int = 3,
    ) -> str:
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        timestamp = _iso()
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT attempts FROM telegram_inbox WHERE update_id=?",
                (update_id,),
            ).fetchone()
            if row is None:
                raise KeyError(update_id)
            dead_lettered = int(row["attempts"]) >= max_attempts
            status = "dead_lettered" if dead_lettered else "failed"
            self.connection.execute(
                """
                UPDATE telegram_inbox
                SET status=?, available_at=?, claimed_at=NULL, error=?,
                    completed_at=CASE WHEN ?='dead_lettered' THEN ? ELSE NULL END
                WHERE update_id=?
                """,
                (
                    status,
                    _iso(retry_at),
                    error[:2000],
                    status,
                    timestamp,
                    update_id,
                ),
            )
            self.connection.commit()
            return status
        except Exception:
            self.connection.rollback()
            raise

    def recover_processing_updates(
        self,
        claimed_before: datetime | str | None = None,
        *,
        max_attempts: int = 3,
    ) -> int:
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        timestamp = _iso()
        parameters: list[object] = [max_attempts, max_attempts, timestamp]
        claimed_filter = ""
        if claimed_before is not None:
            claimed_filter = " AND claimed_at <= ?"
            parameters.append(_iso(claimed_before))
        cursor = self.connection.execute(
            f"""
            UPDATE telegram_inbox
            SET status=CASE
                    WHEN attempts >= ? THEN 'dead_lettered'
                    ELSE 'pending'
                END,
                completed_at=CASE
                    WHEN attempts >= ? THEN ?
                    ELSE completed_at
                END,
                claimed_at=NULL
            WHERE status='processing'{claimed_filter}
            """,
            parameters,
        )
        self.connection.commit()
        return cursor.rowcount

    def telegram_inbox_stats(self) -> dict[str, int]:
        rows = self.connection.execute(
            "SELECT status,COUNT(*) AS total FROM telegram_inbox GROUP BY status"
        ).fetchall()
        return {str(row["status"]): int(row["total"]) for row in rows}

    # Telegram outbox ----------------------------------------------------

    def enqueue_outbox(
        self,
        idempotency_key: str,
        method: str,
        payload: dict[str, Any],
        available_at: datetime | str | None = None,
    ) -> int:
        timestamp = _iso()
        self.connection.execute(
            """
            INSERT OR IGNORE INTO telegram_outbox(
                idempotency_key,method,payload_json,status,created_at,available_at
            ) VALUES(?,?,?,?,?,?)
            """,
            (
                idempotency_key,
                method,
                _canonical_json(payload),
                "pending",
                timestamp,
                _iso(available_at) if available_at is not None else timestamp,
            ),
        )
        self.connection.commit()
        row = self.connection.execute(
            """
            SELECT outbox_id,method,payload_json FROM telegram_outbox
            WHERE idempotency_key=?
            """,
            (idempotency_key,),
        ).fetchone()
        if row is None:
            raise RuntimeError("Unable to persist Telegram outbox entry")
        if row["method"] != method:
            raise ValueError("Outbox idempotency key was reused for another method")
        # The first persisted reply is authoritative. Retrying an inbox update may
        # recompute time-sensitive wording, availability, or error details, but it
        # must resume the exact already-durable Telegram response instead of
        # replacing it or failing the update again.
        return int(row["outbox_id"])

    def outbox(self, outbox_id: int) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM telegram_outbox WHERE outbox_id=?",
            (outbox_id,),
        ).fetchone()
        return _decoded_row(row, "payload")

    def claim_outbox(
        self, now: datetime | str | None = None
    ) -> dict[str, Any] | None:
        timestamp = _iso(now)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                """
                SELECT * FROM telegram_outbox
                WHERE status IN ('pending','failed') AND available_at <= ?
                ORDER BY outbox_id LIMIT 1
                """,
                (timestamp,),
            ).fetchone()
            if row is None:
                self.connection.commit()
                return None
            self.connection.execute(
                """
                UPDATE telegram_outbox
                SET status='sending', claimed_at=?, attempts=attempts+1, error=NULL
                WHERE outbox_id=?
                """,
                (timestamp, int(row["outbox_id"])),
            )
            updated = self.connection.execute(
                "SELECT * FROM telegram_outbox WHERE outbox_id=?",
                (int(row["outbox_id"]),),
            ).fetchone()
            self.connection.commit()
            return _decoded_row(updated, "payload")
        except Exception:
            self.connection.rollback()
            raise

    def complete_outbox(
        self,
        outbox_id: int,
        telegram_message_id: int | None = None,
        completed_at: datetime | str | None = None,
        *,
        projection: dict[str, str] | None = None,
    ) -> None:
        timestamp = _iso(completed_at)
        projection = projection or {}
        unknown = set(projection) - {"run_id", "pending_action_id"}
        if unknown:
            raise ValueError(f"Unsupported outbox projection fields: {sorted(unknown)}")
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            cursor = self.connection.execute(
                """
                UPDATE telegram_outbox
                SET status='sent', completed_at=?, telegram_message_id=?, error=NULL
                WHERE outbox_id=?
                """,
                (timestamp, telegram_message_id, outbox_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(outbox_id)
            if run_id := projection.get("run_id"):
                self.connection.execute(
                    """
                    UPDATE runs
                    SET telegram_message_id=?,updated_at=?
                    WHERE run_id=?
                    """,
                    (telegram_message_id, timestamp, run_id),
                )
            if action_id := projection.get("pending_action_id"):
                self.connection.execute(
                    """
                    UPDATE pending_actions
                    SET telegram_message_id=?,updated_at=?
                    WHERE action_id=?
                    """,
                    (telegram_message_id, timestamp, action_id),
                )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def fail_outbox(
        self,
        outbox_id: int,
        error: str,
        retry_at: datetime | str | None = None,
    ) -> None:
        self.connection.execute(
            """
            UPDATE telegram_outbox
            SET status='failed', available_at=?, claimed_at=NULL, error=?
            WHERE outbox_id=?
            """,
            (_iso(retry_at), error[:2000], outbox_id),
        )
        self.connection.commit()

    def recover_sending_outbox(
        self, claimed_before: datetime | str | None = None
    ) -> int:
        if claimed_before is None:
            cursor = self.connection.execute(
                """
                UPDATE telegram_outbox
                SET status='pending', claimed_at=NULL
                WHERE status='sending'
                """
            )
        else:
            cursor = self.connection.execute(
                """
                UPDATE telegram_outbox
                SET status='pending', claimed_at=NULL
                WHERE status='sending' AND claimed_at <= ?
                """,
                (_iso(claimed_before),),
            )
        self.connection.commit()
        return cursor.rowcount

    def telegram_outbox_stats(self) -> dict[str, int]:
        rows = self.connection.execute(
            "SELECT status,COUNT(*) AS total FROM telegram_outbox GROUP BY status"
        ).fetchall()
        return {str(row["status"]): int(row["total"]) for row in rows}

    def runtime_health(self) -> dict[str, Any]:
        oldest = self.connection.execute(
            """
            SELECT MIN(received_at) AS value FROM telegram_inbox
            WHERE status IN ('pending','processing','failed')
            """
        ).fetchone()
        last_update = self.connection.execute(
            """
            SELECT MAX(completed_at) AS value FROM telegram_inbox
            WHERE status='completed'
            """
        ).fetchone()
        last_outbox = self.connection.execute(
            """
            SELECT MAX(completed_at) AS value FROM telegram_outbox
            WHERE status='sent'
            """
        ).fetchone()
        last_action = self.connection.execute(
            """
            SELECT MAX(completed_at) AS value FROM pending_actions
            WHERE status='completed'
            """
        ).fetchone()
        return {
            "inbox": self.telegram_inbox_stats(),
            "outbox": self.telegram_outbox_stats(),
            "oldest_pending_update_at": oldest["value"] if oldest else None,
            "last_completed_update_at": last_update["value"] if last_update else None,
            "last_sent_message_at": last_outbox["value"] if last_outbox else None,
            "last_completed_action_at": last_action["value"] if last_action else None,
        }

    # Conversation memory and preferences -------------------------------

    def add_conversation_turn(
        self,
        role: str,
        content: str,
        *,
        created_at: datetime | str | None = None,
        chat_id: int | None = None,
        user_id: int | None = None,
        telegram_message_id: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        if role not in {"user", "assistant", "system"}:
            raise ValueError("Conversation role must be user, assistant, or system")
        if telegram_message_id is not None:
            existing = self.connection.execute(
                """
                SELECT turn_id FROM conversation_turns
                WHERE role=? AND telegram_message_id=?
                ORDER BY turn_id LIMIT 1
                """,
                (role, telegram_message_id),
            ).fetchone()
            if existing is not None:
                return int(existing["turn_id"])
        cursor = self.connection.execute(
            """
            INSERT INTO conversation_turns(
                role,content,created_at,chat_id,user_id,telegram_message_id,metadata_json
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                role,
                content,
                _iso(created_at),
                chat_id,
                user_id,
                telegram_message_id,
                _canonical_json(metadata or {}),
            ),
        )
        self.connection.commit()
        return int(cursor.lastrowid)

    def conversation_turns(
        self,
        limit: int = 20,
        max_age_days: int = 30,
        *,
        chat_id: int | None = None,
        now: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("Conversation limit must be between 1 and 1000")
        if max_age_days < 0:
            raise ValueError("max_age_days cannot be negative")
        reference = datetime.fromisoformat(_iso(now))
        cutoff = (reference - timedelta(days=max_age_days)).isoformat()
        parameters: list[object] = [cutoff]
        chat_filter = ""
        if chat_id is not None:
            chat_filter = " AND chat_id=?"
            parameters.append(chat_id)
        parameters.append(limit)
        rows = self.connection.execute(
            f"""
            SELECT * FROM conversation_turns
            WHERE created_at >= ?{chat_filter}
            ORDER BY created_at DESC,turn_id DESC LIMIT ?
            """,
            parameters,
        ).fetchall()
        return [
            _decoded_row(row, "metadata")  # type: ignore[arg-type]
            for row in reversed(rows)
        ]

    def forget_conversation(
        self, *, include_preferences: bool = True
    ) -> dict[str, int]:
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            turn_count = int(
                self.connection.execute(
                    "SELECT COUNT(*) FROM conversation_turns"
                ).fetchone()[0]
            )
            self.connection.execute("DELETE FROM conversation_turns")
            preference_count = 0
            if include_preferences:
                preference_count = int(
                    self.connection.execute(
                        "SELECT COUNT(*) FROM preferences"
                    ).fetchone()[0]
                )
                self.connection.execute("DELETE FROM preferences")
            self.connection.commit()
            return {"turns": turn_count, "preferences": preference_count}
        except Exception:
            self.connection.rollback()
            raise

    def set_preference(
        self,
        key: str,
        value: Any,
        *,
        source: str = "explicit",
        updated_at: datetime | str | None = None,
    ) -> None:
        timestamp = _iso(updated_at)
        self.connection.execute(
            """
            INSERT INTO preferences(key,value_json,source,created_at,updated_at)
            VALUES(?,?,?,?,?)
            ON CONFLICT(key) DO UPDATE SET
                value_json=excluded.value_json,
                source=excluded.source,
                updated_at=excluded.updated_at
            """,
            (key, _canonical_json(value), source, timestamp, timestamp),
        )
        self.connection.commit()

    def get_preference(self, key: str, default: Any = None) -> Any:
        row = self.connection.execute(
            "SELECT value_json FROM preferences WHERE key=?", (key,)
        ).fetchone()
        return json.loads(row["value_json"]) if row is not None else default

    def preferences(self) -> dict[str, Any]:
        rows = self.connection.execute(
            "SELECT key,value_json FROM preferences ORDER BY key"
        ).fetchall()
        return {str(row["key"]): json.loads(row["value_json"]) for row in rows}

    def delete_preference(self, key: str) -> bool:
        cursor = self.connection.execute("DELETE FROM preferences WHERE key=?", (key,))
        self.connection.commit()
        return cursor.rowcount == 1

    def clear_preferences(self) -> int:
        cursor = self.connection.execute("DELETE FROM preferences")
        self.connection.commit()
        return cursor.rowcount

    # Authoritative read snapshots --------------------------------------

    def start_capture_session(
        self,
        kind: str,
        *,
        scope: str = "global",
        source: str = "ios-portal",
        capture_id: str | None = None,
        started_at: datetime | str | None = None,
        payload_schema_version: int = 1,
        locale: str | None = None,
        provenance: dict[str, Any] | None = None,
    ) -> str:
        if not kind.strip() or not scope.strip():
            raise ValueError("Capture kind and scope must be non-empty")
        if payload_schema_version < 1:
            raise ValueError("payload_schema_version must be positive")
        started = _iso(started_at)
        if capture_id is None:
            digest = hashlib.sha256(
                (
                    f"{kind}\0{scope}\0{started}\0"
                    f"{_canonical_json(provenance or {})}"
                ).encode()
            ).hexdigest()
            capture_id = f"capture_{digest[:24]}"
        self.connection.execute(
            """
            INSERT OR IGNORE INTO capture_sessions(
                capture_id,kind,scope,source,status,complete,started_at,
                payload_schema_version,locale,provenance_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                capture_id,
                kind,
                scope,
                source,
                "running",
                0,
                started,
                payload_schema_version,
                locale,
                _canonical_json(provenance or {}),
            ),
        )
        self.connection.commit()
        row = self.connection.execute(
            """
            SELECT kind,scope,source FROM capture_sessions WHERE capture_id=?
            """,
            (capture_id,),
        ).fetchone()
        if (
            row is None
            or row["kind"] != kind
            or row["scope"] != scope
            or row["source"] != source
        ):
            raise ValueError("Capture ID was reused for a different capture")
        return capture_id

    def complete_capture_session(
        self,
        capture_id: str,
        *,
        complete: bool,
        observed_at: datetime | str | None = None,
        completed_at: datetime | str | None = None,
        status: str | None = None,
        error: str | None = None,
    ) -> None:
        observed = _iso(observed_at)
        completed = _iso(completed_at)
        resolved_status = status or ("completed" if complete else "partial")
        cursor = self.connection.execute(
            """
            UPDATE capture_sessions
            SET status=?,complete=?,observed_at=?,completed_at=?,error=?
            WHERE capture_id=?
            """,
            (
                resolved_status,
                int(complete),
                observed,
                completed,
                error[:2000] if error else None,
                capture_id,
            ),
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            raise KeyError(capture_id)

    def capture_session(self, capture_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM capture_sessions WHERE capture_id=?",
            (capture_id,),
        ).fetchone()
        return _decoded_row(row, "provenance")

    def latest_capture_session(
        self,
        kind: str,
        *,
        scope: str,
    ) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT * FROM capture_sessions
            WHERE kind=? AND scope=? AND memory_cleared_at IS NULL
            ORDER BY started_at DESC,capture_id DESC LIMIT 1
            """,
            (kind, scope),
        ).fetchone()
        return _decoded_row(row, "provenance")

    def put_snapshot(
        self,
        kind: str,
        payload: dict[str, Any] | list[Any],
        *,
        snapshot_id: str | None = None,
        source: str | None = "ios-portal",
        captured_at: datetime | str | None = None,
        expires_at: datetime | str | None = None,
        scope: str = "global",
        capture_id: str | None = None,
        complete: bool = True,
        payload_schema_version: int = 1,
        locale: str | None = None,
        provenance: dict[str, Any] | None = None,
    ) -> str:
        if not kind.strip() or not scope.strip():
            raise ValueError("Snapshot kind and scope must be non-empty")
        if payload_schema_version < 1:
            raise ValueError("payload_schema_version must be positive")
        captured = _iso(captured_at)
        if snapshot_id is None:
            digest = hashlib.sha256(
                (
                    f"{kind}\0{scope}\0{captured}\0"
                    f"{_canonical_json(payload)}"
                ).encode()
            ).hexdigest()
            snapshot_id = f"snapshot_{digest[:24]}"
        if capture_id is None:
            capture_id = f"capture_{snapshot_id.removeprefix('snapshot_')}"
        resolved_source = source or "unknown"
        provenance_json = _canonical_json(provenance or {})
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            session = self.connection.execute(
                "SELECT * FROM capture_sessions WHERE capture_id=?",
                (capture_id,),
            ).fetchone()
            if session is None:
                self.connection.execute(
                    """
                    INSERT INTO capture_sessions(
                        capture_id,kind,scope,source,status,complete,started_at,
                        observed_at,completed_at,payload_schema_version,locale,
                        provenance_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        capture_id,
                        kind,
                        scope,
                        resolved_source,
                        "completed" if complete else "partial",
                        int(complete),
                        captured,
                        captured,
                        captured,
                        payload_schema_version,
                        locale,
                        provenance_json,
                    ),
                )
            elif session["kind"] != kind or session["scope"] != scope:
                raise ValueError("Capture session kind/scope differs from snapshot")
            elif session["memory_cleared_at"] is not None:
                raise ValueError(
                    "A cleared capture session cannot be used to restore memory"
                )
            self.connection.execute(
                """
                INSERT INTO snapshots(
                    snapshot_id,kind,payload_json,source,captured_at,expires_at,
                    capture_id,scope,complete,payload_schema_version,locale,
                    provenance_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(snapshot_id) DO NOTHING
                """,
                (
                    snapshot_id,
                    kind,
                    _canonical_json(payload),
                    resolved_source,
                    captured,
                    _iso(expires_at) if expires_at is not None else None,
                    capture_id,
                    scope,
                    int(complete),
                    payload_schema_version,
                    locale,
                    provenance_json,
                ),
            )
            persisted = self.connection.execute(
                "SELECT * FROM snapshots WHERE snapshot_id=?",
                (snapshot_id,),
            ).fetchone()
            expected = {
                "kind": kind,
                "payload_json": _canonical_json(payload),
                "source": resolved_source,
                "captured_at": captured,
                "expires_at": _iso(expires_at) if expires_at is not None else None,
                "capture_id": capture_id,
                "scope": scope,
                "complete": int(complete),
                "payload_schema_version": payload_schema_version,
                "locale": locale,
                "provenance_json": provenance_json,
            }
            if persisted is None or any(
                persisted[column] != value for column, value in expected.items()
            ):
                raise ValueError(
                    "Snapshot ID was reused with different observation data"
                )
            self.connection.execute(
                """
                UPDATE capture_sessions
                SET status=?,complete=?,observed_at=?,completed_at=?,
                    payload_schema_version=?,locale=COALESCE(?,locale),
                    error=NULL
                WHERE capture_id=?
                """,
                (
                    "completed" if complete else "partial",
                    int(complete),
                    captured,
                    captured,
                    payload_schema_version,
                    locale,
                    capture_id,
                ),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        return snapshot_id

    def latest_snapshot(
        self,
        kind: str,
        *,
        scope: str | None = None,
        max_age_seconds: int | None = None,
        now: datetime | str | None = None,
        include_expired: bool = False,
        complete_only: bool = True,
    ) -> dict[str, Any] | None:
        reference = datetime.fromisoformat(_iso(now))
        parameters: list[object] = [kind]
        scope_filter = ""
        if scope is not None:
            scope_filter = " AND scope=?"
            parameters.append(scope)
        expiry_filter = ""
        if not include_expired:
            expiry_filter = " AND (expires_at IS NULL OR expires_at > ?)"
            parameters.append(reference.isoformat())
        complete_filter = " AND complete=1" if complete_only else ""
        age_filter = ""
        if max_age_seconds is not None:
            if max_age_seconds < 0:
                raise ValueError("max_age_seconds cannot be negative")
            age_filter = " AND captured_at >= ?"
            parameters.append(
                (reference - timedelta(seconds=max_age_seconds)).isoformat()
            )
        row = self.connection.execute(
            f"""
            SELECT * FROM snapshots
            WHERE kind=?{scope_filter}{expiry_filter}{complete_filter}{age_filter}
            ORDER BY captured_at DESC,snapshot_id DESC LIMIT 1
            """,
            parameters,
        ).fetchone()
        return _decoded_row(row, "payload", "provenance")

    def latest_memory_snapshot(
        self,
        kind: str,
        *,
        scope: str | None = None,
    ) -> dict[str, Any] | None:
        return self.latest_snapshot(
            kind,
            scope=scope,
            include_expired=True,
            complete_only=True,
        )

    def snapshot_observations(
        self,
        kind: str,
        *,
        scope: str | None = None,
        include_expired: bool = True,
        complete_only: bool = True,
        limit: int = 50,
        now: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("Snapshot observation limit must be between 1 and 1000")
        reference = _iso(now)
        parameters: list[object] = [kind]
        scope_filter = ""
        if scope is not None:
            scope_filter = " AND scope=?"
            parameters.append(scope)
        expiry_filter = ""
        if not include_expired:
            expiry_filter = " AND (expires_at IS NULL OR expires_at > ?)"
            parameters.append(reference)
        complete_filter = " AND complete=1" if complete_only else ""
        parameters.append(limit)
        rows = self.connection.execute(
            f"""
            SELECT * FROM snapshots
            WHERE kind=?{scope_filter}{expiry_filter}{complete_filter}
            ORDER BY captured_at DESC,snapshot_id DESC LIMIT ?
            """,
            parameters,
        ).fetchall()
        return [
            _decoded_row(row, "payload", "provenance")  # type: ignore[arg-type]
            for row in rows
        ]

    def clear_scanned_memory(
        self,
        *,
        kind: str | None = None,
        scope: str | None = None,
        cleared_at: datetime | str | None = None,
    ) -> dict[str, int]:
        timestamp = _iso(cleared_at)
        filters: list[str] = []
        parameters: list[object] = []
        if kind is not None:
            filters.append("kind=?")
            parameters.append(kind)
        if scope is not None:
            filters.append("scope=?")
            parameters.append(scope)
        if kind is None:
            placeholders = ",".join("?" for _ in SCANNED_MEMORY_KINDS)
            filters.append(f"kind IN ({placeholders})")
            parameters.extend(SCANNED_MEMORY_KINDS)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            snapshot_ids = [
                str(row["snapshot_id"])
                for row in self.connection.execute(
                    f"SELECT snapshot_id FROM snapshots{where}",
                    parameters,
                ).fetchall()
            ]
            query_filter = where
            cleared_queries = self.connection.execute(
                f"""
                UPDATE live_query_callbacks
                SET snapshot_id=NULL,result_json=NULL,memory_cleared_at=?,
                    updated_at=?
                {query_filter}
                """,
                [timestamp, timestamp, *parameters],
            ).rowcount
            retained_captures = self.connection.execute(
                f"""
                UPDATE capture_sessions
                SET memory_cleared_at=?
                {where}
                """,
                [timestamp, *parameters],
            ).rowcount
            deleted = self.connection.execute(
                f"DELETE FROM snapshots{where}",
                parameters,
            ).rowcount
            self.connection.commit()
            return {
                "snapshots_deleted": deleted,
                "capture_sessions_retained": retained_captures,
                "live_query_results_cleared": cleared_queries,
                "snapshot_ids_cleared": len(snapshot_ids),
            }
        except Exception:
            self.connection.rollback()
            raise

    def prune_snapshots(self, before: datetime | str) -> int:
        cursor = self.connection.execute(
            "DELETE FROM snapshots WHERE captured_at < ?", (_iso(before),)
        )
        self.connection.commit()
        return cursor.rowcount

    # Idempotent live-query callbacks -----------------------------------

    def put_live_query(
        self,
        query_key: str,
        kind: str,
        scope: str,
        request: dict[str, Any],
        *,
        created_at: datetime | str | None = None,
        ttl_hours: int = 24,
    ) -> dict[str, Any]:
        if ttl_hours < 1:
            raise ValueError("ttl_hours must be positive")
        created = datetime.fromisoformat(_iso(created_at))
        expires = (created + timedelta(hours=ttl_hours)).isoformat()
        self.connection.execute(
            """
            INSERT OR IGNORE INTO live_query_callbacks(
                query_key,kind,scope,request_json,status,created_at,updated_at,
                expires_at
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            (
                query_key,
                kind,
                scope,
                _canonical_json(request),
                "pending",
                created.isoformat(),
                created.isoformat(),
                expires,
            ),
        )
        self.connection.commit()
        row = self.connection.execute(
            "SELECT * FROM live_query_callbacks WHERE query_key=?",
            (query_key,),
        ).fetchone()
        if row is None:
            raise RuntimeError("Unable to persist live query")
        if row["kind"] != kind or row["scope"] != scope:
            raise ValueError("Live-query key was reused for another kind/scope")
        decoded = _decoded_row(row, "request", "result")
        assert decoded is not None
        return decoded

    def live_query(self, query_key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM live_query_callbacks WHERE query_key=?",
            (query_key,),
        ).fetchone()
        return _decoded_row(row, "request", "result")

    def claim_live_query(
        self,
        query_key: str | None = None,
        *,
        now: datetime | str | None = None,
    ) -> dict[str, Any] | None:
        timestamp = _iso(now)
        self.expire_live_queries(timestamp)
        parameters: list[object] = [timestamp]
        key_filter = ""
        if query_key is not None:
            key_filter = " AND query_key=?"
            parameters.append(query_key)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                f"""
                SELECT * FROM live_query_callbacks
                WHERE status='pending' AND expires_at>?
                {key_filter}
                ORDER BY created_at LIMIT 1
                """,
                parameters,
            ).fetchone()
            if row is None:
                self.connection.commit()
                return None
            self.connection.execute(
                """
                UPDATE live_query_callbacks
                SET status='running',claimed_at=?,updated_at=?,
                    attempts=attempts+1,error=NULL
                WHERE query_key=?
                """,
                (timestamp, timestamp, str(row["query_key"])),
            )
            updated = self.connection.execute(
                "SELECT * FROM live_query_callbacks WHERE query_key=?",
                (str(row["query_key"]),),
            ).fetchone()
            self.connection.commit()
            return _decoded_row(updated, "request", "result")
        except Exception:
            self.connection.rollback()
            raise

    def complete_live_query(
        self,
        query_key: str,
        *,
        snapshot_id: str | None = None,
        capture_id: str | None = None,
        result: Any = None,
        completed_at: datetime | str | None = None,
    ) -> None:
        timestamp = _iso(completed_at)
        cursor = self.connection.execute(
            """
            UPDATE live_query_callbacks
            SET status='completed',updated_at=?,completed_at=?,snapshot_id=?,
                capture_id=?,result_json=?,error=NULL
            WHERE query_key=? AND status IN ('pending','running')
            """,
            (
                timestamp,
                timestamp,
                snapshot_id,
                capture_id,
                _canonical_json(result) if result is not None else None,
                query_key,
            ),
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            raise KeyError(query_key)

    def fail_live_query(
        self,
        query_key: str,
        error: str,
        *,
        failed_at: datetime | str | None = None,
    ) -> None:
        timestamp = _iso(failed_at)
        cursor = self.connection.execute(
            """
            UPDATE live_query_callbacks
            SET status='failed',updated_at=?,claimed_at=NULL,error=?
            WHERE query_key=? AND status='running'
            """,
            (timestamp, error[:2000], query_key),
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            raise KeyError(query_key)

    def expire_live_queries(
        self,
        now: datetime | str | None = None,
    ) -> int:
        timestamp = _iso(now)
        cursor = self.connection.execute(
            """
            UPDATE live_query_callbacks
            SET status='expired',updated_at=?,completed_at=COALESCE(completed_at,?)
            WHERE status IN ('pending','failed') AND expires_at<=?
            """,
            (timestamp, timestamp, timestamp),
        )
        self.connection.commit()
        return cursor.rowcount

    def recover_running_live_queries(
        self,
        now: datetime | str | None = None,
    ) -> dict[str, int]:
        """Make interrupted callback work terminal after a process restart.

        Retrying a read sounds harmless, but it can still reactivate the iPhone.
        A callback therefore gets one physical attempt. The user can issue a new
        explicit ``/live`` request after an interruption.
        """

        timestamp = _iso(now)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            expired = self.connection.execute(
                """
                UPDATE live_query_callbacks
                SET status='expired',updated_at=?,
                    completed_at=COALESCE(completed_at,?),claimed_at=NULL
                WHERE status='running' AND expires_at<=?
                """,
                (timestamp, timestamp, timestamp),
            ).rowcount
            failed = self.connection.execute(
                """
                UPDATE live_query_callbacks
                SET status='failed',updated_at=?,claimed_at=NULL,
                    completed_at=COALESCE(completed_at,?),
                    error=COALESCE(
                        error,
                        'Interrupted live read was not retried after restart.'
                    )
                WHERE status='running' AND expires_at>?
                """,
                (timestamp, timestamp, timestamp),
            ).rowcount
            self.connection.commit()
            return {"failed": failed, "expired": expired}
        except Exception:
            self.connection.rollback()
            raise

    # Guarded pending actions -------------------------------------------

    def put_pending_action(
        self,
        action_id: str,
        action_type: str,
        approval_hash: str,
        payload: dict[str, Any],
        expires_at: datetime | str,
        idempotency_key: str,
        *,
        status: str = "awaiting_confirmation",
        telegram_message_id: int | None = None,
        created_at: datetime | str | None = None,
    ) -> dict[str, Any]:
        timestamp = _iso(created_at)
        expiry = _iso(expires_at)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(
                """
                INSERT OR IGNORE INTO pending_actions(
                    action_id,action_type,status,approval_hash,idempotency_key,
                    payload_json,created_at,updated_at,expires_at,telegram_message_id
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    action_id,
                    action_type,
                    status,
                    approval_hash,
                    idempotency_key,
                    _canonical_json(payload),
                    timestamp,
                    timestamp,
                    expiry,
                    telegram_message_id,
                ),
            )
            row = self.connection.execute(
                """
                SELECT * FROM pending_actions
                WHERE action_id=? OR idempotency_key=?
                ORDER BY action_id=? DESC LIMIT 1
                """,
                (action_id, idempotency_key, action_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("Unable to persist pending action")
            expected = {
                "action_id": action_id,
                "action_type": action_type,
                "approval_hash": approval_hash,
                "idempotency_key": idempotency_key,
                "payload_json": _canonical_json(payload),
                "expires_at": expiry,
            }
            if any(row[key] != value for key, value in expected.items()):
                raise ValueError(
                    "Pending action identity was reused with different contents"
                )
            self.connection.commit()
            decoded = _decoded_row(row, "payload")
            assert decoded is not None
            return decoded
        except Exception:
            self.connection.rollback()
            raise

    def pending_action(self, action_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM pending_actions WHERE action_id=?", (action_id,)
        ).fetchone()
        return _decoded_row(row, "payload", "result")

    def pending_actions_with_status(
        self,
        status: str,
    ) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT * FROM pending_actions
            WHERE status=?
            ORDER BY created_at,action_id
            """,
            (status,),
        ).fetchall()
        return [
            decoded
            for row in rows
            if (decoded := _decoded_row(row, "payload", "result")) is not None
        ]

    def expire_pending_action_if_awaiting(
        self,
        action_id: str,
        *,
        updated_at: datetime | str | None = None,
    ) -> bool:
        timestamp = _iso(updated_at)
        cursor = self.connection.execute(
            """
            UPDATE pending_actions
            SET status='expired',updated_at=?,
                completed_at=COALESCE(completed_at,?)
            WHERE action_id=? AND status='awaiting_confirmation'
            """,
            (timestamp, timestamp, action_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def pending_action_by_idempotency_key(
        self,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM pending_actions WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        return _decoded_row(row, "payload", "result")

    def pending_action_by_token(self, token: str) -> dict[str, Any] | None:
        if not token or len(token) > 32:
            return None
        rows = self.connection.execute(
            "SELECT * FROM pending_actions WHERE substr(action_id,1,?)=? "
            "ORDER BY created_at DESC LIMIT 2",
            (len(token), token),
        ).fetchall()
        if len(rows) != 1:
            return None
        return _decoded_row(rows[0], "payload", "result")

    def current_pending_action(
        self,
        action_type: str | None = None,
        *,
        now: datetime | str | None = None,
    ) -> dict[str, Any] | None:
        self.expire_pending_actions(now)
        parameters: list[object] = []
        type_filter = ""
        if action_type is not None:
            type_filter = " AND action_type=?"
            parameters.append(action_type)
        row = self.connection.execute(
            f"""
            SELECT * FROM pending_actions
            WHERE status IN ('awaiting_confirmation','approved','executing')
            {type_filter}
            ORDER BY created_at DESC LIMIT 1
            """,
            parameters,
        ).fetchone()
        return _decoded_row(row, "payload", "result")

    def recover_pending_actions_after_restart(
        self,
        enabled_action_types: set[str] | frozenset[str] | None = None,
        *,
        recovered_at: datetime | str | None = None,
    ) -> dict[str, int]:
        """Conservatively recover confirmed actions after a daemon restart.

        ``approved`` proves a live mutation was never claimed, so it is
        terminally blocked and the user can issue a fresh confirmation.
        ``executing`` live mutations are uncertain and become
        ``recovery_required``. Their affected memory scopes are invalidated in
        the same transaction. ``forget_memory`` is local and idempotent, so an
        interrupted or approved clear remains approved for safe replay.
        """

        # Kept in the signature for compatibility and audit visibility. A restart
        # never resumes an external mutation automatically, even when enabled.
        del enabled_action_types
        timestamp = _iso(recovered_at)
        blocked_result = _canonical_json(
            {
                "changed": False,
                "recovery": "live_mutation_disabled_after_restart",
            }
        )
        uncertain_result = _canonical_json(
            {
                "changed": None,
                "recovery": "manual_reconciliation_required",
            }
        )
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            approved_rows = self.connection.execute(
                """
                SELECT action_id,action_type FROM pending_actions
                WHERE status='approved' AND action_type!='forget_memory'
                """
            ).fetchall()
            blocked = 0
            for row in approved_rows:
                self.connection.execute(
                    """
                    UPDATE pending_actions
                    SET status='blocked',updated_at=?,completed_at=?,
                        result_json=?,error=?
                    WHERE action_id=? AND status='approved'
                    """,
                    (
                        timestamp,
                        timestamp,
                        blocked_result,
                        "Restart recovery blocked a disabled live mutation.",
                        str(row["action_id"]),
                    ),
                )
                blocked += 1
            executing_rows = self.connection.execute(
                """
                SELECT action_id,action_type,payload_json
                FROM pending_actions WHERE status='executing'
                """
            ).fetchall()
            uncertain = 0
            retained_approved = int(
                self.connection.execute(
                    """
                    SELECT COUNT(*) FROM pending_actions
                    WHERE status='approved' AND action_type='forget_memory'
                    """
                ).fetchone()[0]
            )
            for row in executing_rows:
                action_id = str(row["action_id"])
                action_type = str(row["action_type"])
                if action_type == "forget_memory":
                    self.connection.execute(
                        """
                        UPDATE pending_actions
                        SET status='approved',updated_at=?,claimed_at=NULL,
                            completed_at=NULL,error=NULL
                        WHERE action_id=? AND status='executing'
                        """,
                        (timestamp, action_id),
                    )
                    retained_approved += 1
                    continue
                if action_type in {"cancel_order", "replace_order"}:
                    payload = json.loads(str(row["payload_json"]))
                    raw_date = payload.get("delivery_date")
                    old_order = payload.get("old_order")
                    if not raw_date and isinstance(old_order, dict):
                        raw_date = old_order.get("delivery_date")
                    invalidation_keys = [
                        "memory_invalidated:orders:active_schedule"
                    ]
                    if raw_date:
                        invalidation_keys.append(
                            f"memory_invalidated:menu_offers:{raw_date}"
                        )
                    for key in invalidation_keys:
                        self.connection.execute(
                            """
                            INSERT INTO meta(key,value) VALUES(?,?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value
                            """,
                            (key, timestamp),
                        )
                self.connection.execute(
                    """
                    UPDATE pending_actions
                    SET status='recovery_required',updated_at=?,completed_at=?,
                        result_json=?,error=?
                    WHERE action_id=? AND status='executing'
                    """,
                    (
                        timestamp,
                        timestamp,
                        uncertain_result,
                        "Interrupted mutation was not retried; verify live Kulina state.",
                        action_id,
                    ),
                )
                uncertain += 1
            self.connection.commit()
            return {
                "blocked": blocked,
                "recovery_required": uncertain,
                "retained_approved": retained_approved,
            }
        except Exception:
            self.connection.rollback()
            raise

    def update_pending_action(
        self,
        action_id: str,
        status: str,
        *,
        telegram_message_id: int | None = None,
        result: Any = None,
        error: str | None = None,
        updated_at: datetime | str | None = None,
    ) -> None:
        timestamp = _iso(updated_at)
        assignments = ["status=?", "updated_at=?"]
        parameters: list[object] = [status, timestamp]
        if telegram_message_id is not None:
            assignments.append("telegram_message_id=?")
            parameters.append(telegram_message_id)
        if result is not None:
            assignments.append("result_json=?")
            parameters.append(_canonical_json(result))
        if error is not None:
            assignments.append("error=?")
            parameters.append(error[:2000])
        if status == "approved":
            assignments.append("approved_at=COALESCE(approved_at,?)")
            parameters.append(timestamp)
        elif status == "executing":
            assignments.append("claimed_at=COALESCE(claimed_at,?)")
            parameters.append(timestamp)
        elif status in {
            "completed",
            "failed",
            "cancelled",
            "discarded",
            "expired",
            "blocked",
            "recovery_required",
        }:
            assignments.append("completed_at=COALESCE(completed_at,?)")
            parameters.append(timestamp)
        parameters.append(action_id)
        cursor = self.connection.execute(
            f"UPDATE pending_actions SET {', '.join(assignments)} WHERE action_id=?",
            parameters,
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            raise KeyError(action_id)

    def approve_pending_action(
        self,
        action_id: str,
        approval_hash: str,
        *,
        now: datetime | str | None = None,
    ) -> dict[str, Any] | None:
        timestamp = _iso(now)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT * FROM pending_actions WHERE action_id=?", (action_id,)
            ).fetchone()
            if row is None or not hmac.compare_digest(
                str(row["approval_hash"]), approval_hash
            ):
                self.connection.commit()
                return None
            if str(row["expires_at"]) <= timestamp:
                self.connection.execute(
                    """
                    UPDATE pending_actions
                    SET status='expired',updated_at=?,completed_at=COALESCE(completed_at,?)
                    WHERE action_id=? AND status='awaiting_confirmation'
                    """,
                    (timestamp, timestamp, action_id),
                )
            elif row["status"] == "awaiting_confirmation":
                self.connection.execute(
                    """
                    UPDATE pending_actions
                    SET status='approved',updated_at=?,approved_at=?
                    WHERE action_id=? AND status='awaiting_confirmation'
                    """,
                    (timestamp, timestamp, action_id),
                )
            updated = self.connection.execute(
                "SELECT * FROM pending_actions WHERE action_id=?", (action_id,)
            ).fetchone()
            self.connection.commit()
            return _decoded_row(updated, "payload", "result")
        except Exception:
            self.connection.rollback()
            raise

    def claim_pending_action(
        self,
        action_id: str | None = None,
        *,
        now: datetime | str | None = None,
    ) -> dict[str, Any] | None:
        timestamp = _iso(now)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            parameters: list[object] = []
            id_filter = ""
            if action_id is not None:
                id_filter = " AND action_id=?"
                parameters.append(action_id)
            row = self.connection.execute(
                f"""
                SELECT * FROM pending_actions
                WHERE status='approved'{id_filter}
                ORDER BY approved_at,created_at LIMIT 1
                """,
                parameters,
            ).fetchone()
            if row is None:
                self.connection.commit()
                return None
            self.connection.execute(
                """
                UPDATE pending_actions
                SET status='executing',updated_at=?,claimed_at=?
                WHERE action_id=? AND status='approved'
                """,
                (timestamp, timestamp, str(row["action_id"])),
            )
            updated = self.connection.execute(
                "SELECT * FROM pending_actions WHERE action_id=?",
                (str(row["action_id"]),),
            ).fetchone()
            self.connection.commit()
            return _decoded_row(updated, "payload", "result")
        except Exception:
            self.connection.rollback()
            raise

    def expire_pending_actions(
        self, now: datetime | str | None = None
    ) -> int:
        timestamp = _iso(now)
        cursor = self.connection.execute(
            """
            UPDATE pending_actions
            SET status='expired',updated_at=?,completed_at=COALESCE(completed_at,?)
            WHERE status='awaiting_confirmation' AND expires_at <= ?
            """,
            (timestamp, timestamp, timestamp),
        )
        self.connection.commit()
        return cursor.rowcount

    # Generic idempotent operations -------------------------------------

    def claim_idempotency(
        self,
        idempotency_key: str,
        scope: str,
        *,
        payload: Any = None,
        now: datetime | str | None = None,
    ) -> bool:
        timestamp = _iso(now)
        payload_hash = (
            hashlib.sha256(_canonical_json(payload).encode()).hexdigest()
            if payload is not None
            else None
        )
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row is not None:
                if row["scope"] != scope or (
                    row["payload_hash"] is not None
                    and payload_hash is not None
                    and row["payload_hash"] != payload_hash
                ):
                    raise ValueError(
                        "Idempotency key was reused for a different operation"
                    )
                self.connection.commit()
                return False
            self.connection.execute(
                """
                INSERT INTO idempotency_keys(
                    idempotency_key,scope,status,created_at,updated_at,payload_hash
                ) VALUES(?,?,?,?,?,?)
                """,
                (
                    idempotency_key,
                    scope,
                    "executing",
                    timestamp,
                    timestamp,
                    payload_hash,
                ),
            )
            self.connection.commit()
            return True
        except Exception:
            self.connection.rollback()
            raise

    def complete_idempotency(
        self,
        idempotency_key: str,
        result: Any = None,
        *,
        now: datetime | str | None = None,
    ) -> None:
        cursor = self.connection.execute(
            """
            UPDATE idempotency_keys
            SET status='completed',updated_at=?,result_json=?,error=NULL
            WHERE idempotency_key=?
            """,
            (
                _iso(now),
                _canonical_json(result) if result is not None else None,
                idempotency_key,
            ),
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            raise KeyError(idempotency_key)

    def fail_idempotency(
        self,
        idempotency_key: str,
        error: str,
        *,
        now: datetime | str | None = None,
    ) -> None:
        cursor = self.connection.execute(
            """
            UPDATE idempotency_keys
            SET status='failed',updated_at=?,error=?
            WHERE idempotency_key=?
            """,
            (_iso(now), error[:2000], idempotency_key),
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            raise KeyError(idempotency_key)

    def idempotency_record(self, idempotency_key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        return _decoded_row(row, "result")
