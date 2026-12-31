"""SQLite persistence layer with WAL mode and strictly parameterized queries."""

from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3
from typing import Any, Iterator


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _get_connection(db_path: str) -> Iterator[sqlite3.Connection]:
    """Open a configured SQLite connection, commit on success, and always close it."""
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str) -> None:
    """Create database tables and indexes if they do not exist."""
    with _get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                phone TEXT PRIMARY KEY,
                customer_name TEXT,
                event_type TEXT,
                event_date TEXT,
                guest_count INTEGER,
                owner_notified INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                meta_message_id TEXT,
                direction TEXT NOT NULL CHECK(direction IN ('inbound', 'outbound')),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (phone) REFERENCES leads(phone)
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_message_ids (
                message_id TEXT PRIMARY KEY,
                processed_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_messages_phone_id
            ON messages(phone, id DESC);
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_leads_updated_at
            ON leads(updated_at DESC);
            """
        )


def try_mark_message_processed(db_path: str, message_id: str) -> bool:
    """Atomically record a Meta message ID. Returns True only the first time."""
    if not message_id:
        return False
    with _get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO processed_message_ids (message_id, processed_at)
            VALUES (?, ?);
            """,
            (message_id, _utc_now_iso()),
        )
        return cursor.rowcount == 1


def upsert_lead(
    db_path: str,
    phone: str,
    customer_name: str | None = None,
    event_type: str | None = None,
    event_date: str | None = None,
    guest_count: int | None = None,
) -> dict[str, Any]:
    """Insert or update a lead while preserving previously captured non-null fields."""
    now = _utc_now_iso()
    clean_name = customer_name.strip() if customer_name else None
    clean_event_type = event_type.strip() if event_type else None
    clean_event_date = event_date.strip() if event_date else None

    with _get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO leads (
                phone, customer_name, event_type, event_date, guest_count,
                owner_notified, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(phone) DO UPDATE SET
                customer_name = COALESCE(excluded.customer_name, leads.customer_name),
                event_type = COALESCE(excluded.event_type, leads.event_type),
                event_date = COALESCE(excluded.event_date, leads.event_date),
                guest_count = COALESCE(excluded.guest_count, leads.guest_count),
                updated_at = excluded.updated_at;
            """,
            (
                phone,
                clean_name,
                clean_event_type,
                clean_event_date,
                guest_count,
                now,
                now,
            ),
        )
        row = conn.execute(
            """
            SELECT phone, customer_name, event_type, event_date, guest_count,
                   owner_notified, created_at, updated_at
            FROM leads
            WHERE phone = ?;
            """,
            (phone,),
        ).fetchone()
        return dict(row)


def get_lead(db_path: str, phone: str) -> dict[str, Any] | None:
    """Fetch a single lead by phone number."""
    with _get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT phone, customer_name, event_type, event_date, guest_count,
                   owner_notified, created_at, updated_at
            FROM leads
            WHERE phone = ?;
            """,
            (phone,),
        ).fetchone()
        return dict(row) if row else None


def get_recent_leads(db_path: str, limit: int = 50) -> list[dict[str, Any]]:
    """Return the most recently updated leads."""
    safe_limit = max(1, min(limit, 200))
    with _get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT phone, customer_name, event_type, event_date, guest_count,
                   owner_notified, created_at, updated_at
            FROM leads
            ORDER BY updated_at DESC
            LIMIT ?;
            """,
            (safe_limit,),
        ).fetchall()
        return [dict(row) for row in rows]


def claim_owner_notification(db_path: str, phone: str) -> bool:
    """Atomically transition owner_notified from 0 to 1. Returns True if claimed."""
    with _get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE leads
            SET owner_notified = 1, updated_at = ?
            WHERE phone = ? AND owner_notified = 0;
            """,
            (_utc_now_iso(), phone),
        )
        return cursor.rowcount == 1


def reset_owner_notification(db_path: str, phone: str) -> None:
    """Revert owner_notified back to 0 if sending the owner alert failed."""
    with _get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE leads
            SET owner_notified = 0, updated_at = ?
            WHERE phone = ?;
            """,
            (_utc_now_iso(), phone),
        )


def save_message(
    db_path: str,
    phone: str,
    direction: str,
    content: str,
    meta_message_id: str | None = None,
) -> None:
    """Persist an inbound or outbound message linked to a lead."""
    with _get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO messages (phone, meta_message_id, direction, content, created_at)
            VALUES (?, ?, ?, ?, ?);
            """,
            (phone, meta_message_id, direction, content, _utc_now_iso()),
        )


def get_recent_messages(
    db_path: str, phone: str, limit: int = 10
) -> list[dict[str, Any]]:
    """Fetch recent conversation messages for a phone in chronological order."""
    safe_limit = max(1, min(limit, 50))
    with _get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT direction, content, created_at
            FROM messages
            WHERE phone = ?
            ORDER BY id DESC
            LIMIT ?;
            """,
            (phone, safe_limit),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]
