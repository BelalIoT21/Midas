"""
data/news.py — red-folder (high impact) news filter for the No-Wick trader.

Rule from the strategy: don't trade during red folder news — skip 1 hour
before and 1 hour after. Uses the free ForexFactory weekly calendar feed.
If the feed can't be reached the filter fails OPEN (trading continues) and
logs a warning once per outage, so a dead feed never silently stops Midas.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

logger = logging.getLogger(__name__)

_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
_REFRESH_SECS = 3600
_lock = threading.Lock()
_events: list[tuple[datetime, str, str]] = []     # (utc time, currency, title)
_last_fetch = 0.0
_warned = False


def _refresh() -> None:
    global _events, _last_fetch, _warned
    try:
        resp = requests.get(_FEED_URL, timeout=15, headers={"User-Agent": "Midas/1.0"})
        resp.raise_for_status()
        out = []
        for ev in resp.json():
            if str(ev.get("impact", "")).lower() != "high":
                continue
            try:
                t = datetime.fromisoformat(ev["date"]).astimezone(timezone.utc)
            except Exception:
                continue
            out.append((t, str(ev.get("country", "")).upper(), str(ev.get("title", ""))))
        _events = out
        _last_fetch = time.time()
        _warned = False
    except Exception as exc:
        _last_fetch = time.time() - _REFRESH_SECS + 300     # retry in 5 min
        if not _warned:
            logger.warning(f"[news] calendar fetch failed ({exc!r}) — news filter OFF until it recovers")
            _warned = True


def upcoming(symbol: str, now: datetime | None = None, window_min: int = 60) -> tuple[datetime, str, str] | None:
    """Return the red-folder event blocking `symbol` right now, or None.
    Blocks from window_min before to window_min after any high-impact event
    for either currency in the pair (e.g. EUR/USD ← EUR or USD news)."""
    now = now or datetime.now(timezone.utc)
    with _lock:
        if time.time() - _last_fetch > _REFRESH_SECS:
            _refresh()
        events = list(_events)
    ccys = {c.upper() for c in symbol.replace("_", "/").split("/")}
    w = timedelta(minutes=window_min)
    for t, ccy, title in events:
        if ccy in ccys and t - w <= now <= t + w:
            return t, ccy, title
    return None
