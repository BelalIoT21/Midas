"""
SQLite store — bot state, OANDA accounts, subscribers.
"""
import sqlite3
from datetime import datetime, timezone
from config import DATA_DIR

DB_PATH = DATA_DIR / "signals.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                chat_id TEXT NOT NULL DEFAULT '',
                key     TEXT NOT NULL,
                value   TEXT NOT NULL,
                PRIMARY KEY (chat_id, key)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                chat_id   TEXT PRIMARY KEY,
                joined_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS oanda_accounts (
                chat_id            TEXT PRIMARY KEY,
                login              INTEGER NOT NULL DEFAULT 0,
                password           TEXT NOT NULL DEFAULT '',
                server             TEXT NOT NULL DEFAULT '',
                metaapi_account_id TEXT NOT NULL DEFAULT '',
                lot_size           REAL NOT NULL DEFAULT 0.02,
                connected_at       TEXT NOT NULL
            )
        """)


# ── Bot State ─────────────────────────────────────────────

def get_bot_state(chat_id: str, key: str) -> str:
    with _connect() as conn:
        row = conn.execute(
            "SELECT value FROM bot_state WHERE chat_id = ? AND key = ?", (chat_id, key)
        ).fetchone()
    return row["value"] if row else "0"


def set_bot_state(chat_id: str, key: str, value: str) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO bot_state (chat_id, key, value) VALUES (?, ?, ?)
               ON CONFLICT(chat_id, key) DO UPDATE SET value = excluded.value""",
            (chat_id, key, value),
        )




# ── Subscribers ───────────────────────────────────────────

def add_subscriber(chat_id: str) -> bool:
    """Register a chat_id. Returns True if newly added, False if already exists."""
    with _connect() as conn:
        existing = conn.execute(
            "SELECT chat_id FROM subscribers WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        if existing:
            return False
        conn.execute(
            "INSERT INTO subscribers (chat_id, joined_at) VALUES (?, ?)",
            (chat_id, datetime.now(timezone.utc).isoformat()),
        )
    return True


def get_subscribers() -> list[str]:
    with _connect() as conn:
        rows = conn.execute("SELECT chat_id FROM subscribers").fetchall()
    return [r["chat_id"] for r in rows]


# ── OANDA Accounts ────────────────────────────────────────

def save_oanda_account(chat_id: str, login: int, password: str, server: str, metaapi_account_id: str = "", lot_size: float = 0.02) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO oanda_accounts (chat_id, login, password, server, metaapi_account_id, lot_size, connected_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                   login=excluded.login, password=excluded.password, server=excluded.server,
                   metaapi_account_id=excluded.metaapi_account_id,
                   lot_size=excluded.lot_size, connected_at=excluded.connected_at""",
            (chat_id, login, password, server, metaapi_account_id, lot_size, datetime.now(timezone.utc).isoformat()),
        )


def get_oanda_accounts() -> list:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM oanda_accounts").fetchall()
        return [dict(r) for r in rows]


def get_oanda_account(chat_id: str):
    with _connect() as conn:
        row = conn.execute("SELECT * FROM oanda_accounts WHERE chat_id = ?", (chat_id,)).fetchone()
        return dict(row) if row else None


def delete_oanda_account(chat_id: str) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM oanda_accounts WHERE chat_id = ?", (chat_id,))
        return cur.rowcount > 0


def set_oanda_lot_size(chat_id: str, lot_size: float) -> bool:
    with _connect() as conn:
        cur = conn.execute("UPDATE oanda_accounts SET lot_size = ? WHERE chat_id = ?", (lot_size, chat_id))
        return cur.rowcount > 0
