"""
claude_ai/usage.py — what Claude actually costs. Every API call logs its tokens;
/cost turns them into dollars at CLAUDE_PRICE_IN / CLAUDE_PRICE_OUT per million.
"""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone

from config import DATA_DIR, CLAUDE_PRICE_IN, CLAUDE_PRICE_OUT

_DB = DATA_DIR / "signals.db"


def _init() -> None:
    with sqlite3.connect(_DB) as c:
        c.execute("CREATE TABLE IF NOT EXISTS claude_usage (ts REAL, kind TEXT, tok_in INTEGER, tok_out INTEGER)")


def record(kind: str, usage: dict) -> None:
    _init()
    tin = int(usage.get("input_tokens", 0)) + int(usage.get("cache_creation_input_tokens", 0) or 0) \
        + int(usage.get("cache_read_input_tokens", 0) or 0)
    with sqlite3.connect(_DB) as c:
        c.execute("INSERT INTO claude_usage VALUES (?,?,?,?)",
                  (time.time(), kind, tin, int(usage.get("output_tokens", 0))))


def spend(since_ts: float) -> dict:
    _init()
    with sqlite3.connect(_DB) as c:
        rows = c.execute("SELECT kind, COUNT(*), SUM(tok_in), SUM(tok_out) FROM claude_usage "
                         "WHERE ts>=? GROUP BY kind", (since_ts,)).fetchall()
    out = {"calls": 0, "usd": 0.0, "by_kind": {}}
    for kind, n, tin, tout in rows:
        usd = (tin or 0) / 1e6 * CLAUDE_PRICE_IN + (tout or 0) / 1e6 * CLAUDE_PRICE_OUT
        out["by_kind"][kind] = {"calls": n, "usd": usd}
        out["calls"] += n
        out["usd"] += usd
    return out


def today_start() -> float:
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def month_start() -> float:
    return datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
