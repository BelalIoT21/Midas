"""
mt4/trend_trader.py — slow trend-following portfolio (Midas default strategy)

Backed by backtest_longhistory.py (1972-2026): long-only 12-month momentum on
stocks / bonds / gold plus two-sided USD/JPY, each market sized to the same
volatility, rebalanced monthly. No stops, no take-profits: a position is held
while its 12-month trend is up and dropped (or flipped, for "both" markets)
when it turns.

Rebalance (first weekday of the month after 14:00 UTC by default):
  for each instrument
    momentum = close / close 252 trading days ago - 1
    signal   = long  → 1 if momentum > 0 else 0
               both  → +1 / -1 by the sign of momentum
    vol      = stdev of the last 60 daily returns, annualised
    target   = NAV × TREND_TARGET_VOL / vol / N × signal   (in account ccy)
  total exposure capped at TREND_MAX_LEVERAGE × NAV; only trade when the
  position is more than TREND_MIN_CHANGE away from target (avoids churn).

Safety: refuses to run on a LIVE OANDA account unless TREND_ALLOW_LIVE=true.
"""
from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Optional

import numpy as np

from config import (
    DATA_DIR, TREND_INSTRUMENTS, TREND_TARGET_VOL, TREND_LOOKBACK_DAYS, TREND_VOL_DAYS,
    TREND_REBALANCE, TREND_MAX_LEVERAGE, TREND_MIN_CHANGE, TREND_ALLOW_LIVE,
)

logger = logging.getLogger(__name__)
UTC = timezone.utc
_DB = DATA_DIR / "signals.db"
CHECK_SECS = 300
REBALANCE_HOUR_UTC = 14          # markets (incl. US indices) are open

NAMES = {"SPX500_USD": "S&P 500", "NAS100_USD": "Nasdaq 100", "XAU_USD": "Gold",
         "USB10Y_USD": "US 10Y bond", "USD_JPY": "USD/JPY", "US30_USD": "Dow 30",
         "DE30_EUR": "DAX", "JP225_USD": "Nikkei", "XAG_USD": "Silver"}


def _name(instr: str) -> str:
    return NAMES.get(instr, instr.replace("_", "/"))


# ── DB ─────────────────────────────────────────────────────────────────────────

def _init_db() -> None:
    with sqlite3.connect(_DB) as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS trend_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT, ts REAL, instrument TEXT,
                from_units REAL, to_units REAL, price REAL,
                momentum REAL, vol REAL, ok INTEGER
            )""")
        c.execute("""
            CREATE TABLE IF NOT EXISTS trend_state (
                chat_id TEXT PRIMARY KEY, last_period TEXT, start_nav REAL, start_ts REAL
            )""")


def _get_state(chat_id: str) -> tuple[Optional[str], Optional[float], Optional[float]]:
    with sqlite3.connect(_DB) as c:
        row = c.execute("SELECT last_period, start_nav, start_ts FROM trend_state WHERE chat_id=?",
                        (chat_id,)).fetchone()
    return row if row else (None, None, None)


def _set_state(chat_id: str, period: Optional[str] = None, start_nav: Optional[float] = None) -> None:
    lp, sn, st = _get_state(chat_id)
    lp = period if period is not None else lp
    if sn is None and start_nav is not None:
        sn, st = start_nav, time.time()
    with sqlite3.connect(_DB) as c:
        c.execute("""INSERT INTO trend_state (chat_id, last_period, start_nav, start_ts) VALUES (?,?,?,?)
                     ON CONFLICT(chat_id) DO UPDATE SET last_period=excluded.last_period,
                     start_nav=excluded.start_nav, start_ts=excluded.start_ts""", (chat_id, lp, sn, st))


def get_recent_orders(n: int = 10) -> list[dict]:
    try:
        _init_db()
        with sqlite3.connect(_DB) as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(
                "SELECT * FROM trend_orders ORDER BY ts DESC LIMIT ?", (n,)).fetchall()]
    except Exception:
        return []


def get_start(chat_id: str) -> tuple[Optional[float], Optional[float]]:
    try:
        _init_db()
        _, sn, st = _get_state(chat_id)
        return sn, st
    except Exception:
        return None, None


# ── Process state ──────────────────────────────────────────────────────────────

_stop_events: dict[str, threading.Event] = {}
_force: dict[str, threading.Event] = {}
_last_plan: dict[str, list[dict]] = {}
_lock = threading.Lock()


def is_running(chat_id: str) -> bool:
    e = _stop_events.get(chat_id)
    return e is not None and not e.is_set()


def start(chat_id: str, account: dict, notify_fn) -> bool:
    _init_db()
    if account.get("server") == "live" and not TREND_ALLOW_LIVE:
        notify_fn("⛔ Trend trader is set to <b>practice accounts only</b>. "
                  "Link a demo account with /connect, or set TREND_ALLOW_LIVE=true when you're ready.")
        return False
    with _lock:
        if is_running(chat_id):
            return False
        _stop_events[chat_id] = threading.Event()
        _force[chat_id] = threading.Event()
    threading.Thread(target=_loop, args=(chat_id, account, notify_fn, _stop_events[chat_id]),
                     daemon=True, name=f"trend-{chat_id}").start()
    return True


def stop(chat_id: str) -> bool:
    with _lock:
        e = _stop_events.get(chat_id)
        if not e or e.is_set():
            return False
        e.set()
    return True


def force_rebalance(chat_id: str) -> bool:
    e = _force.get(chat_id)
    if not e or not is_running(chat_id):
        return False
    e.set()
    return True


def last_plan(chat_id: str) -> list[dict]:
    return _last_plan.get(chat_id, [])


# ── Signals ────────────────────────────────────────────────────────────────────

def _period(now: datetime) -> str:
    if TREND_REBALANCE == "weekly":
        y, w, _ = now.isocalendar()
        return f"{y}-W{w:02d}"
    return now.strftime("%Y-%m")


def _due(now: datetime, last_period: Optional[str]) -> bool:
    if now.weekday() >= 5 or now.hour < REBALANCE_HOUR_UTC:
        return False
    return _period(now) != last_period


def compute_signal(closes: np.ndarray, mode: str) -> dict:
    """Pure: momentum / vol / signal from daily closes (oldest first)."""
    if len(closes) < TREND_LOOKBACK_DAYS + 1:
        return {"ok": False, "why": f"only {len(closes)} daily candles"}
    mom = closes[-1] / closes[-1 - TREND_LOOKBACK_DAYS] - 1
    rets = np.diff(np.log(closes[-(TREND_VOL_DAYS + 1):]))
    vol = float(np.std(rets, ddof=1) * math.sqrt(252))
    if mode == "both":
        sig = 1.0 if mom > 0 else -1.0
    else:
        sig = 1.0 if mom > 0 else 0.0
    return {"ok": True, "momentum": float(mom), "vol": vol, "signal": sig, "price": float(closes[-1])}


def build_plan(account: dict, home_ccy: str) -> tuple[list[dict], Optional[float]]:
    """Read-only: what the portfolio should hold right now. Used by /signals and the rebalance."""
    from data.oanda_candles import fetch_candles, _cache
    from mt4.trader import fetch_nav, fetch_positions, fetch_instrument_spec
    from mt4.nowick_trader import _quote_to_home

    acct_id, api_key, env = account["metaapi_account_id"], account["password"], account.get("server", "practice")
    nav = fetch_nav(acct_id, api_key, env)
    positions = fetch_positions(acct_id, api_key, env) or {}
    n = len(TREND_INSTRUMENTS)
    plan = []
    for instr, mode in TREND_INSTRUMENTS:
        row = {"instrument": instr, "mode": mode, "current": positions.get(instr, {}).get("units", 0.0),
               "upl": positions.get(instr, {}).get("upl", 0.0)}
        try:
            _cache.pop(f"oanda:{instr}:1day:{TREND_LOOKBACK_DAYS + 40}:{env}", None)
            df = fetch_candles("1day", TREND_LOOKBACK_DAYS + 40, instr, api_key, env)
            row.update(compute_signal(df["close"].to_numpy(dtype=float), mode))
        except Exception as exc:
            row.update({"ok": False, "why": f"no data ({exc.__class__.__name__})"})
        if row.get("ok") and nav:
            rate = _quote_to_home(instr, home_ccy, acct_id, api_key, env)
            if not rate or row["vol"] <= 0:
                row.update({"ok": False, "why": "no conversion rate"})
            else:
                notional = nav * TREND_TARGET_VOL / row["vol"] / n * row["signal"]
                row["notional"] = notional
                row["unit_value"] = row["price"] * rate
        plan.append(row)
    gross = sum(abs(r.get("notional", 0)) for r in plan)
    scale = min(1.0, (TREND_MAX_LEVERAGE * nav) / gross) if nav and gross else 1.0
    for r in plan:
        if "notional" in r:
            r["notional"] *= scale
            prec, min_size = fetch_instrument_spec(acct_id, api_key, env, r["instrument"])
            raw = r["notional"] / r["unit_value"]
            q = 10 ** prec
            tgt = math.floor(abs(raw) * q) / q * (1 if raw >= 0 else -1)
            r["precision"] = prec
            if r["signal"] != 0 and abs(tgt) < min_size:
                r["too_small"] = True        # account too small to hold even the minimum size
                tgt = 0.0
            r["target"] = float(tgt)
    return plan, nav


# ── Loop / execution ───────────────────────────────────────────────────────────

def _loop(chat_id: str, account: dict, notify_fn, stop_evt: threading.Event) -> None:
    from mt4.nowick_trader import _account_currency
    from mt4.trader import fetch_nav
    acct_id, api_key, env = account["metaapi_account_id"], account["password"], account.get("server", "practice")
    home = _account_currency(acct_id, api_key, env)
    nav = fetch_nav(acct_id, api_key, env)
    if nav:
        _set_state(chat_id, start_nav=nav)
    last_period, _, _ = _get_state(chat_id)
    notify_fn(
        "📈 <b>Trend trader running</b>"
        f" ({'LIVE' if env == 'live' else 'practice'})\n"
        f"Markets: {', '.join(_name(i) for i, _ in TREND_INSTRUMENTS)}\n"
        f"Rebalances {TREND_REBALANCE} (first weekday, after {REBALANCE_HOUR_UTC}:00 UTC)."
        + ("" if last_period else "\nFirst rebalance runs now.")
    )
    while not stop_evt.is_set():
        try:
            now = datetime.now(UTC)
            forced = _force[chat_id].is_set()
            if forced or _due(now, last_period) or (last_period is None and now.weekday() < 5):
                _force[chat_id].clear()
                if _rebalance(chat_id, account, home, notify_fn, forced):
                    last_period = _period(now)
                    _set_state(chat_id, period=last_period)
        except Exception as exc:
            logger.exception(f"[trend] loop error: {exc!r}")
        stop_evt.wait(CHECK_SECS if not _force[chat_id].is_set() else 1)


def _rebalance(chat_id: str, account: dict, home: str, notify_fn, forced: bool) -> bool:
    from mt4.trader import place_market_units
    acct_id, api_key, env = account["metaapi_account_id"], account["password"], account.get("server", "practice")
    plan, nav = build_plan(account, home)
    if not nav:
        notify_fn("⚠️ Trend rebalance skipped: couldn't read account NAV from OANDA. Will retry.")
        return False
    _last_plan[chat_id] = plan
    lines = [f"🔁 <b>{'Manual' if forced else 'Monthly' if TREND_REBALANCE == 'monthly' else 'Weekly'} rebalance</b>",
             f"NAV {home} {nav:,.2f}", ""]
    any_fail = False
    for r in plan:
        nm = _name(r["instrument"])
        if not r.get("ok"):
            lines.append(f"⚪ {nm}: skipped, {r.get('why')}")
            continue
        cur, tgt = r["current"], r["target"]
        if r.get("too_small"):
            lines.append(f"⚠️ {nm}: trend is {'up' if r['signal'] > 0 else 'down'} but the account is too small "
                         f"for OANDA's minimum size, so no position")
            if cur == 0:
                continue
        arrow = "🟢 long" if r["signal"] > 0 else ("🔴 short" if r["signal"] < 0 else "⚪ flat")
        info = f"12m {r['momentum'] * 100:+.1f}%"
        need = (tgt == 0 and cur != 0) or (tgt != 0 and abs(tgt - cur) > TREND_MIN_CHANGE * abs(tgt)) \
            or (tgt != 0 and cur != 0 and np.sign(tgt) != np.sign(cur))
        if not need:
            lines.append(f"{arrow} {nm}: hold {cur:,.{r.get('precision', 0)}f} units ({info})")
            continue
        delta = tgt - cur
        ok = place_market_units(acct_id, api_key, env, r["instrument"], delta, r.get("precision", 0))
        any_fail |= not ok
        with sqlite3.connect(_DB) as c:
            c.execute("""INSERT INTO trend_orders (chat_id, ts, instrument, from_units, to_units, price,
                         momentum, vol, ok) VALUES (?,?,?,?,?,?,?,?,?)""",
                      (chat_id, time.time(), r["instrument"], cur, tgt, r["price"], r["momentum"], r["vol"], int(ok)))
        verb = "close" if tgt == 0 else ("buy" if delta > 0 else "sell")
        lines.append(f"{arrow} {nm}: {verb} {abs(delta):,.{r.get('precision', 0)}f} → {tgt:,.{r.get('precision', 0)}f} units ({info})"
                     + ("" if ok else "  ❌ REJECTED"))
    gross = sum(abs(r.get("target", 0)) * r.get("unit_value", 0) for r in plan)
    lines += ["", f"Exposure: {gross / nav:.1f}× NAV"]
    if any_fail:
        lines.append("Some orders were rejected (market closed, instrument not offered, or margin). "
                     "Use /rebalance to retry.")
    notify_fn("\n".join(lines))
    return True        # don't auto-retry every 5 min on a rejection; /rebalance retries on demand
