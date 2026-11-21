"""
mt4/nowick_trader.py — No-Wick Candle auto-trader (replaces the ORB trader)

Every 15 minutes, right after a candle closes:
  1. For each forex pair, pull fresh 15m + 4H candles from OANDA and build
     the 30m / 1h candles from the 15m.
  2. Look for a no-wick candle that just closed on 1h → 30m → 15m (higher
     timeframe wins), WITH the internal trend, aligned with the 4H external
     trend (or 2 BOS in a row if it's against it) — see signals/nowick.py.
  3. Rest a LIMIT order at the no-wick level (or the pre-entry level) with
     SL beyond structure and TP at 1:1 (capped at opposing structure)
     attached on fill. It auto-expires (GTD) after 9 candles of that
     timeframe if price never taps it.
  4. Once filled, the trade is left alone except: if a no-wick forms AGAINST
     the position → SL to breakeven if in profit (and TP to breakeven if in
     drawdown, when NOWICK_MANAGE=both). Closed before the weekend.
Filters: London / NY (after the open) / late Asia only, red-folder news ±1h,
conflicting no-wicks, late/overextended trends, huge stops.
Daily caps (single-account version of the account-rotation rule): stop for
the day after NOWICK_DAILY_MAX_LOSSES losses or NOWICK_DAILY_MAX_WINS wins.
"""
from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd

from config import (
    DATA_DIR, NOWICK_RISK_PCT, NOWICK_MAX_OPEN, NOWICK_DAILY_MAX_LOSSES,
    NOWICK_DAILY_MAX_WINS, NOWICK_SYMBOLS, NOWICK_NEWS_FILTER, NOWICK_MANAGE,
)
from signals.nowick import (
    NowickParams, Setup, Structure, TF_MINUTES, TF_PRIORITY, build_setup,
    external_trend_at, in_session, nowick_flags, pip_size, price_decimals, resample,
)

logger = logging.getLogger(__name__)

UTC = timezone.utc
NY_TZ = ZoneInfo("America/New_York")

PARAMS = NowickParams(manage=NOWICK_MANAGE)

SYMBOLS = [{"symbol": s, "oanda": s.replace("/", "_")} for s in NOWICK_SYMBOLS]

POLL_SECS        = 10     # pending-order / housekeeping poll
MONITOR_SECS     = 15     # open-trade poll
SETTLE_SECS      = 4      # wait this long after a 15m close before reading the candle
CANDLE_RETRIES   = 6      # re-poll this many times (2s apart) if OANDA hasn't published it yet
M15_COUNT        = 1200   # ~12 trading days of 15m — enough structure for the 1h
H4_COUNT         = 300
FRIDAY_CLOSE_ET  = 16     # flatten open trades Friday 16:00 New York (weekend gap)

_DB = DATA_DIR / "signals.db"
_PRI = {tf: k for k, tf in enumerate(reversed(TF_PRIORITY))}   # 15m=0 < 30m=1 < 1h=2


# ── Trade log ──────────────────────────────────────────────────────────────────

def _init_db() -> None:
    with sqlite3.connect(_DB) as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS nowick_trades (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     TEXT NOT NULL,
                symbol      TEXT NOT NULL,
                tf          TEXT NOT NULL,
                direction   TEXT NOT NULL,
                units       INTEGER NOT NULL,
                entry       REAL NOT NULL,
                sl          REAL NOT NULL,
                tp          REAL NOT NULL,
                risk_gbp    REAL,
                entry_time  REAL NOT NULL,
                close_time  REAL,
                final_pnl   REAL,
                r_mult      REAL,
                exit_reason TEXT
            )
        """)


def _log_open(chat_id, s: Setup, units: int, entry: float, risk_ccy: float) -> int:
    _init_db()
    with sqlite3.connect(_DB) as c:
        cur = c.execute("""
            INSERT INTO nowick_trades (chat_id, symbol, tf, direction, units, entry, sl, tp,
                                       risk_gbp, entry_time)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (chat_id, s.symbol, s.tf, s.direction, units, entry, s.sl, s.tp, risk_ccy, time.time()))
        return cur.lastrowid


def _log_close(row_id: int, pnl: float, r_mult: Optional[float], reason: str) -> None:
    with sqlite3.connect(_DB) as c:
        c.execute("UPDATE nowick_trades SET close_time=?, final_pnl=?, r_mult=?, exit_reason=? WHERE id=?",
                  (time.time(), pnl, r_mult, reason, row_id))


def get_stats() -> dict:
    try:
        _init_db()
        with sqlite3.connect(_DB) as c:
            c.row_factory = sqlite3.Row
            row = c.execute("""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN final_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                       SUM(CASE WHEN final_pnl < 0 THEN 1 ELSE 0 END) AS losses,
                       SUM(final_pnl) AS total_pnl,
                       SUM(r_mult) AS total_r
                  FROM nowick_trades WHERE final_pnl IS NOT NULL
            """).fetchone()
        return {
            "total": row["total"] or 0, "wins": row["wins"] or 0, "losses": row["losses"] or 0,
            "total_pnl": round(row["total_pnl"] or 0, 2), "total_r": round(row["total_r"] or 0, 2),
        }
    except Exception:
        return {"total": 0, "wins": 0, "losses": 0, "total_pnl": 0.0, "total_r": 0.0}


def get_recent_trades(n: int = 10) -> list[dict]:
    try:
        _init_db()
        with sqlite3.connect(_DB) as c:
            c.row_factory = sqlite3.Row
            rows = c.execute("SELECT * FROM nowick_trades ORDER BY entry_time DESC LIMIT ?", (n,)).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


# ── Formatting ─────────────────────────────────────────────────────────────────

def _fmt_px(symbol: str, v: float) -> str:
    return f"{v:.{price_decimals(symbol)}f}"


def _fmt_gbp(x: float, signed: bool = True) -> str:
    q = Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{q:+.2f}" if signed else f"{q:.2f}"


def _arrow(d: int) -> str:
    return "↑" if d > 0 else ("↓" if d < 0 else "–")


def _tf_label(tf: str) -> str:
    return {"15min": "15m", "30min": "30m", "1h": "1H", "4h": "4H"}[tf]


# ── Shared state (per chat) ────────────────────────────────────────────────────

class _ChatState:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending: dict[str, dict] = {}     # symbol -> {order_id, setup, units, risk_ccy}
        self.open: dict[str, dict] = {}        # symbol -> {trade_id, setup, entry, ...}
        self.day = ""
        self.wins = 0
        self.losses = 0
        self.cap_notified = False
        self.last_scan: Optional[datetime] = None
        self.home_ccy = "GBP"


_states: dict[str, _ChatState] = {}
_stop_events: dict[str, threading.Event] = {}
_stop_lock = threading.Lock()


def is_running(chat_id: str) -> bool:
    evt = _stop_events.get(chat_id)
    return evt is not None and not evt.is_set()


def has_open_trade(chat_id: str) -> bool:
    st = _states.get(chat_id)
    return bool(st and st.open)


def snapshot(chat_id: str) -> dict:
    """Read-only view for /status."""
    st = _states.get(chat_id)
    if not st:
        return {"pending": {}, "open": {}, "wins": 0, "losses": 0, "last_scan": None}
    with st.lock:
        return {
            "pending": {k: v["setup"] for k, v in st.pending.items()},
            "open": {k: v["setup"] for k, v in st.open.items()},
            "wins": st.wins, "losses": st.losses, "last_scan": st.last_scan,
        }


def start(chat_id: str, account: dict, notify_fn) -> bool:
    _init_db()
    with _stop_lock:
        if is_running(chat_id):
            return False
        stop_evt = threading.Event()
        _stop_events[chat_id] = stop_evt
        _states[chat_id] = _states.get(chat_id) or _ChatState()
    threading.Thread(target=_main_loop, args=(chat_id, account, notify_fn, stop_evt),
                     daemon=True, name=f"nowick-{chat_id}").start()
    return True


def stop(chat_id: str) -> bool:
    with _stop_lock:
        evt = _stop_events.get(chat_id)
        if not evt or evt.is_set():
            return False
        evt.set()
    return True


# ── OANDA helpers ──────────────────────────────────────────────────────────────

def _fresh_candles(interval: str, count: int, symbol: str, api_key: str, env_flag: str) -> pd.DataFrame:
    from data import oanda_candles as oc
    oc._cache.pop(f"oanda:{symbol}:{interval}:{count}:{env_flag}", None)
    return oc.fetch_candles(interval, count, symbol, api_key, env_flag)


def _account_currency(acct_id: str, api_key: str, env_flag: str) -> str:
    import requests
    from mt4.trader import _get_with_rollover_retry
    base = "https://api-fxtrade.oanda.com" if env_flag == "live" else "https://api-fxpractice.oanda.com"
    try:
        r = _get_with_rollover_retry(f"{base}/v3/accounts/{acct_id}/summary",
                                     headers={"Authorization": f"Bearer {api_key}"}, timeout=20)
        if r.ok:
            return r.json()["account"].get("currency", "GBP")
    except Exception:
        pass
    return "GBP"


def _quote_to_home(instr: str, home: str, acct_id: str, api_key: str, env_flag: str) -> Optional[float]:
    """How much 1 unit of the pair's QUOTE currency is worth in account currency."""
    from mt4.trader import fetch_mid_price
    quote = instr.split("_")[1]
    if quote == home:
        return 1.0
    px = fetch_mid_price(f"{home}_{quote}", acct_id, api_key, env_flag)
    if px:
        return 1.0 / px
    px = fetch_mid_price(f"{quote}_{home}", acct_id, api_key, env_flag)
    return px or None


def _place_limit(acct_id, api_key, env_flag, instr, symbol, s: Setup, units: int) -> Optional[str]:
    from mt4.trader import place_limit_entry_order
    gtd = s.expires.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%S.000000000Z")
    return place_limit_entry_order(
        account_id=acct_id, direction=s.direction, price=s.entry, sl=s.sl, tp=s.tp,
        units=units, api_key=api_key, env_flag=env_flag, instrument=instr,
        gtd_time=gtd, decimals=price_decimals(symbol),
    )


# ── Main loop ──────────────────────────────────────────────────────────────────

def _ny_day(now: datetime) -> str:
    # forex "day" rolls at 17:00 New York
    return (now.astimezone(NY_TZ) + timedelta(hours=7)).strftime("%Y-%m-%d")


def _friday_close_due(now: datetime) -> bool:
    ny = now.astimezone(NY_TZ)
    return ny.weekday() == 4 and ny.hour >= FRIDAY_CLOSE_ET


def _main_loop(chat_id: str, account: dict, notify_fn, stop_event: threading.Event) -> None:
    st = _states[chat_id]
    acct_id = account["metaapi_account_id"]
    api_key = account["password"]
    env_flag = account.get("server", "practice")
    st.home_ccy = _account_currency(acct_id, api_key, env_flag)

    _adopt_existing(chat_id, st, acct_id, api_key, env_flag, notify_fn, stop_event)

    last_boundary = None
    while not stop_event.is_set():
        try:
            now = datetime.now(UTC)
            day = _ny_day(now)
            with st.lock:
                if day != st.day:
                    st.day, st.wins, st.losses, st.cap_notified = day, 0, 0, False

            boundary = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
            if boundary != last_boundary and now >= boundary + timedelta(seconds=SETTLE_SECS):
                last_boundary = boundary
                _scan(chat_id, st, boundary, acct_id, api_key, env_flag, notify_fn, stop_event)

            _poll_pending(chat_id, st, acct_id, api_key, env_flag, notify_fn, stop_event)
        except Exception as exc:
            logger.exception(f"[nowick] loop error: {exc!r}")
        stop_event.wait(POLL_SECS)

    # Stopped: pull resting entries; open trades keep their OANDA SL/TP.
    with st.lock:
        pend = dict(st.pending); st.pending.clear()
    from mt4.trader import cancel_order
    for sym, p in pend.items():
        cancel_order(p["order_id"], acct_id, api_key, env_flag)
    if pend:
        notify_fn(f"⏹ Cancelled {len(pend)} pending order(s): {', '.join(pend)}")


def _adopt_existing(chat_id, st, acct_id, api_key, env_flag, notify_fn, stop_event) -> None:
    """After a restart, don't stack a second position on a pair that already
    has one open — mark those pairs busy so the scanner skips them."""
    from mt4.trader import fetch_all_open_trades
    trades = fetch_all_open_trades(acct_id, api_key, env_flag) or []
    instr_to_sym = {s["oanda"]: s["symbol"] for s in SYMBOLS}
    adopted = []
    for t in trades:
        sym = instr_to_sym.get(t["instrument"])
        if sym and sym not in st.open:
            st.open[sym] = {"trade_id": t["trade_id"], "setup": None, "adopted": True}
            adopted.append(sym)
            threading.Thread(target=_watch_adopted, daemon=True,
                             args=(st, sym, t["trade_id"], acct_id, api_key, env_flag, stop_event)).start()
    if adopted:
        notify_fn("ℹ️ Found open trade(s) on " + ", ".join(adopted) +
                  " from before the restart. Leaving them on their OANDA SL/TP; no new entries on those pairs until they close.")


def _watch_adopted(st, sym, trade_id, acct_id, api_key, env_flag, stop_event) -> None:
    from mt4.trader import fetch_open_trades
    while not stop_event.is_set():
        tr = fetch_open_trades([trade_id], acct_id, api_key, env_flag)
        if tr == []:
            with st.lock:
                st.open.pop(sym, None)
            return
        stop_event.wait(60)


# ── Scanning ───────────────────────────────────────────────────────────────────

def _scan(chat_id, st: _ChatState, boundary: datetime, acct_id, api_key, env_flag, notify_fn, stop_event):
    from mt4.trader import cancel_order, fetch_balance, fetch_mid_price
    st.last_scan = boundary
    b = pd.Timestamp(boundary)

    with st.lock:
        capped = st.losses >= NOWICK_DAILY_MAX_LOSSES or st.wins >= NOWICK_DAILY_MAX_WINS
    if capped:
        if not st.cap_notified:
            st.cap_notified = True
            notify_fn(f"🛑 Daily cap hit ({st.wins}W / {st.losses}L). Done for today, back after 17:00 NY.")
        return
    if not in_session(b) or _friday_close_due(boundary):
        return

    balance = None
    for sym_cfg in SYMBOLS:
        if stop_event.is_set():
            return
        symbol, instr = sym_cfg["symbol"], sym_cfg["oanda"]
        with st.lock:
            if symbol in st.open:
                continue
            open_count = len(st.open)
        if open_count >= NOWICK_MAX_OPEN:
            return

        if NOWICK_NEWS_FILTER:
            from data.news import upcoming
            ev = upcoming(symbol, boundary)
            if ev:
                _cancel_pending(st, symbol, acct_id, api_key, env_flag, notify_fn,
                                f"red-folder news ({ev[1]} {ev[2]} @ {ev[0]:%H:%M} UTC)")
                continue

        try:
            setup = _find_setup(symbol, b, api_key, env_flag)
        except Exception as exc:
            logger.warning(f"[nowick] {symbol} scan failed: {exc!r}")
            continue
        if not setup:
            continue

        with st.lock:
            cur = st.pending.get(symbol)
        if cur and _PRI[setup.tf] < _PRI[cur["setup"].tf]:
            continue    # a higher-timeframe play is already waiting on this pair

        price = fetch_mid_price(instr, acct_id, api_key, env_flag)
        d = 1 if setup.direction == "BUY" else -1
        if price is None or (price - setup.sl) * d <= 0 or (setup.tp - price) * d <= 0:
            continue    # already through the stop or the target — no edge left

        if balance is None:
            balance = fetch_balance(acct_id, api_key, env_flag)
            if balance is None:
                notify_fn("⚠️ Couldn't fetch balance from OANDA — skipping this scan.")
                return
        rate = _quote_to_home(instr, st.home_ccy, acct_id, api_key, env_flag)
        if not rate:
            logger.warning(f"[nowick] {symbol} no conversion rate to {st.home_ccy}")
            continue
        risk_ccy = balance * NOWICK_RISK_PCT
        units = int(math.floor(risk_ccy / (setup.risk * rate)))
        if units < 1:
            continue

        if cur:
            _cancel_pending(st, symbol, acct_id, api_key, env_flag, notify_fn,
                            f"replaced by a new {_tf_label(setup.tf)} no-wick")

        oid = _place_limit(acct_id, api_key, env_flag, instr, symbol, setup, units)
        if not oid:
            notify_fn(f"❌ {symbol} — OANDA rejected the limit order. Check margin / account.")
            continue
        with st.lock:
            st.pending[symbol] = {"order_id": oid, "setup": setup, "units": units, "risk_ccy": risk_ccy}
        _notify_setup(notify_fn, setup, units, risk_ccy, st.home_ccy)


def _find_setup(symbol: str, boundary: pd.Timestamp, api_key: str, env_flag: str) -> Optional[Setup]:
    expected_last_open = boundary - pd.Timedelta(minutes=15)
    df15 = None
    for _ in range(CANDLE_RETRIES):
        df15 = _fresh_candles("15min", M15_COUNT, symbol, api_key, env_flag)
        if not df15.empty and df15.index[-1] >= expected_last_open:
            break
        time.sleep(2)
    if df15 is None or df15.empty or df15.index[-1] < expected_last_open:
        logger.info(f"[nowick] {symbol} 15m candle for {expected_last_open} not published yet — skip")
        return None
    df15 = df15[df15.index <= expected_last_open][["open", "high", "low", "close"]]
    df4h = _fresh_candles("4h", H4_COUNT, symbol, api_key, env_flag)[["open", "high", "low", "close"]]
    st4 = Structure(df4h, PARAMS.pivot_n, PARAMS.doji_body_frac)
    ext = external_trend_at(st4, df4h, boundary)

    tol = PARAMS.wick_tol_pips * pip_size(symbol)
    for tf in TF_PRIORITY:                                  # 1h, 30m, 15m
        df = resample(df15, tf)
        if df.empty or df.index[-1] + pd.Timedelta(minutes=TF_MINUTES[tf]) != boundary:
            continue                                        # this TF didn't just close
        stc = Structure(df, PARAMS.pivot_n, PARAMS.doji_body_frac)
        bull, bear = nowick_flags(df, tol)
        s = build_setup(symbol, tf, df, stc, len(df) - 1, ext, PARAMS, bull, bear)
        if s:
            return s
    return None


def _cancel_pending(st, symbol, acct_id, api_key, env_flag, notify_fn, why: str) -> None:
    from mt4.trader import cancel_order
    with st.lock:
        p = st.pending.pop(symbol, None)
    if p:
        cancel_order(p["order_id"], acct_id, api_key, env_flag)
        notify_fn(f"🚫 {symbol} {_tf_label(p['setup'].tf)} order cancelled — {why}")


def _notify_setup(notify_fn, s: Setup, units: int, risk_ccy: float, home: str) -> None:
    pip = pip_size(s.symbol)
    rr = abs(s.tp - s.entry) / s.risk
    m = s.meta
    entry_tag = " (pre-entry)" if s.preentry else ""
    tp_tag = "  <i>capped at structure</i>" if s.note else ""
    notify_fn(
        f"🎯 <b>No-wick setup — {s.symbol} {_tf_label(s.tf)} {s.direction}</b>\n"
        f"Limit @ <b>{_fmt_px(s.symbol, s.entry)}</b>{entry_tag}\n"
        f"SL {_fmt_px(s.symbol, s.sl)}  ({s.risk / pip:.1f} pips)\n"
        f"TP {_fmt_px(s.symbol, s.tp)}  ({rr:.2f}R){tp_tag}\n"
        f"Trend: {_tf_label(s.tf)} {_arrow(1 if s.direction == 'BUY' else -1)} "
        f"({m.get('internal_streak', 0)} BOS)  •  4H {_arrow(m.get('external', 0))}\n"
        f"Size: {units:,} units  •  Risk ≈ {home} {risk_ccy:,.2f}\n"
        f"Tap window ends {s.expires.tz_convert('UTC'):%H:%M} UTC"
    )


# ── Pending orders → fills ─────────────────────────────────────────────────────

def _poll_pending(chat_id, st, acct_id, api_key, env_flag, notify_fn, stop_event) -> None:
    from mt4.trader import get_order_state, get_filled_trade_id, cancel_order
    now = datetime.now(UTC)
    with st.lock:
        items = list(st.pending.items())
    for symbol, p in items:
        s: Setup = p["setup"]
        state = get_order_state(p["order_id"], acct_id, api_key, env_flag)
        if state == "FILLED":
            trade_id = get_filled_trade_id(p["order_id"], acct_id, api_key, env_flag)
            with st.lock:
                st.pending.pop(symbol, None)
                if trade_id:
                    st.open[symbol] = {"trade_id": trade_id, "setup": s}
            if trade_id:
                threading.Thread(
                    target=_monitor_trade, daemon=True, name=f"nowick-mon-{symbol}",
                    args=(chat_id, st, symbol, trade_id, s, p["units"], p["risk_ccy"],
                          acct_id, api_key, env_flag, notify_fn, stop_event),
                ).start()
            continue
        if state in ("CANCELLED", "TRIGGERED") or (state is None and now > s.expires + timedelta(minutes=5)):
            with st.lock:
                st.pending.pop(symbol, None)
            if now >= s.expires - timedelta(seconds=30):
                notify_fn(f"⌛ {symbol} {_tf_label(s.tf)} — no tap within {PARAMS.tap_window} candles, order expired.")
            else:
                notify_fn(f"🚫 {symbol} {_tf_label(s.tf)} order was cancelled on OANDA.")
            continue
        # still pending — enforce session / news / Friday rules
        if not in_session(pd.Timestamp(now)) or _friday_close_due(now):
            _cancel_pending(st, symbol, acct_id, api_key, env_flag, notify_fn, "outside trading session")
        elif NOWICK_NEWS_FILTER:
            from data.news import upcoming
            ev = upcoming(symbol, now)
            if ev:
                _cancel_pending(st, symbol, acct_id, api_key, env_flag, notify_fn,
                                f"red-folder news ({ev[1]} {ev[2]} @ {ev[0]:%H:%M} UTC)")


# ── Open trade monitor ─────────────────────────────────────────────────────────

def _monitor_trade(chat_id, st, symbol, trade_id, s: Setup, units, risk_ccy,
                   acct_id, api_key, env_flag, notify_fn, stop_event) -> None:
    from mt4.trader import (fetch_open_trades, get_trade_pnl, get_trade_close_price,
                            update_trade_sl, update_trade_sl_tp, close_trade, fetch_spread)
    instr = symbol.replace("/", "_")
    d = 1 if s.direction == "BUY" else -1
    fill_px = s.entry
    tr = fetch_open_trades([trade_id], acct_id, api_key, env_flag)
    if tr:
        fill_px = tr[0]["price"] or s.entry
    log_id = _log_open(chat_id, s, units, fill_px, risk_ccy)
    notify_fn(
        f"✅ <b>Filled — {symbol} {s.direction}</b> @ {_fmt_px(symbol, fill_px)}\n"
        f"SL {_fmt_px(symbol, s.sl)}  •  TP {_fmt_px(symbol, s.tp)}  ({_tf_label(s.tf)} no-wick)"
    )

    cur_sl, cur_tp = s.sl, s.tp
    managed = False
    unrl = 0.0
    fails = 0
    start = time.time()
    tf_min = TF_MINUTES[s.tf]
    last_mgmt_check = None

    def _finish(pnl: float, reason: str, estimated: bool = False):
        r_mult = pnl / risk_ccy if risk_ccy else None
        _log_close(log_id, pnl, r_mult, reason)
        with st.lock:
            st.open.pop(symbol, None)
            if pnl > 0.01:
                st.wins += 1
            elif pnl < -0.01:
                st.losses += 1
        icon = "🏆 WIN" if pnl > 0.01 else ("🟰 BE" if abs(pnl) <= 0.01 or reason == "breakeven" else "🔻 LOSS")
        close_px = get_trade_close_price(trade_id, acct_id, api_key, env_flag)
        held = (time.time() - start) / 60
        r_txt = f"  ({r_mult:+.2f}R)" if r_mult is not None else ""
        notify_fn(
            f"{icon} — <b>{symbol}</b> {s.direction}\n"
            f"P&L: <b>{st.home_ccy} {_fmt_gbp(pnl)}</b>{r_txt}{'  (est.)' if estimated else ''}\n"
            f"{_fmt_px(symbol, fill_px)} → {_fmt_px(symbol, close_px) if close_px else '?'}  •  "
            f"held {held:.0f}m  •  {reason}\n"
            f"Today: {st.wins}W / {st.losses}L"
        )

    while True:
        if stop_event.wait(MONITOR_SECS):
            # bot stopped — the trade keeps its SL/TP on OANDA
            with st.lock:
                st.open.pop(symbol, None)
            notify_fn(f"ℹ️ Midas stopped — {symbol} trade left open with SL/TP on OANDA.")
            return

        trades = fetch_open_trades([trade_id], acct_id, api_key, env_flag)
        if trades is None:
            fails += 1
            if fails == 20:
                notify_fn(f"⚠️ OANDA unreachable for 5 min — {symbol} still protected by its SL/TP.")
            continue
        fails = 0
        if not trades:
            pnl = get_trade_pnl(trade_id, acct_id, api_key, env_flag)
            est = pnl is None
            if est:
                pnl = unrl
            reason = "take profit" if pnl > 0.01 else ("breakeven" if managed and abs(pnl) < 0.2 * risk_ccy else "stop loss")
            _finish(pnl, reason, est)
            return
        unrl = trades[0].get("unrealized_pl", 0.0)
        now = datetime.now(UTC)

        if _friday_close_due(now):
            close_trade(trade_id, acct_id, api_key, env_flag)
            pnl = get_trade_pnl(trade_id, acct_id, api_key, env_flag)
            _finish(pnl if pnl is not None else unrl, "weekend close", pnl is None)
            return

        # management: check each new close of the setup timeframe
        if managed or PARAMS.manage == "none":
            continue
        tf_boundary = pd.Timestamp(now).floor(f"{tf_min}min")
        if tf_boundary == last_mgmt_check or (now - tf_boundary.to_pydatetime()).total_seconds() < SETTLE_SECS:
            continue
        last_mgmt_check = tf_boundary
        try:
            df15 = _fresh_candles("15min", 200, symbol, api_key, env_flag)[["open", "high", "low", "close"]]
            df = resample(df15, s.tf)
            if df.empty or df.index[-1] + pd.Timedelta(minutes=tf_min) != tf_boundary:
                continue
            if df.index[-1] < pd.Timestamp(datetime.fromtimestamp(start, UTC)).floor(f"{tf_min}min"):
                continue
            bull, bear = nowick_flags(df.iloc[-1:], PARAMS.wick_tol_pips * pip_size(symbol))
            against = bool(bear[0]) if d == 1 else bool(bull[0])
            if not against:
                continue
        except Exception as exc:
            logger.warning(f"[nowick] {symbol} mgmt check failed: {exc!r}")
            continue

        spread = fetch_spread(acct_id, api_key, env_flag, instrument=instr) or 0.0
        if unrl > 0:
            be = fill_px + d * spread
            if update_trade_sl(trade_id, acct_id, api_key, env_flag, new_sl=be, instrument=instr):
                cur_sl, managed = be, True
                notify_fn(f"🛡 {symbol} — opposite no-wick formed. SL → breakeven @ {_fmt_px(symbol, be)}")
        elif PARAMS.manage == "both":
            be = fill_px + d * spread
            if update_trade_sl_tp(trade_id, acct_id, api_key, env_flag, new_sl=cur_sl, new_tp=be, instrument=instr):
                cur_tp, managed = be, True
                notify_fn(f"🛡 {symbol} — opposite no-wick while in drawdown. TP → breakeven @ {_fmt_px(symbol, be)}")
