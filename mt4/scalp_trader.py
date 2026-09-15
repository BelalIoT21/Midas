"""
mt4/scalp_trader.py — Opening Range Breakout (ORB) Auto-Trader

Strategy:
  • Trades once a day per symbol, only at the NYSE cash open (9:30 AM ET,
    DST-aware), on whatever's currently listed in SYMBOLS below (NAS100 +
    US30 as of 2026-09-14 — XAU/USD paused, see SYMBOLS)
  • Reference candle is the one BEFORE the bell's own candle (9:28:00-9:28:59
    ET, not 9:29:00-9:29:59) — it closes well ahead of 9:30:00, so the range
    is known, the trade is sized, and the stop orders are resting at OANDA
    PLACE_LEAD_SECS (30s) before the bell instead of being decided in a race
    against the opening burst. Everything slow (balance, margin available,
    margin rates) is pre-staged at ~9:29 on top of that. Both sides of the
    bracket always go in, at their correct distance from the opening range —
    no side is skipped for being "already through", no fill is voided for
    landing before 9:30:00 (2026-07-30: skipping on that basis just meant no
    bracket at all some days), and no side is skipped based on any prior-day
    signal (2026-09-14's trend/bias filter shipped and was reverted
    2026-09-15 after one live day — see git log). Whichever side the market
    actually reaches first is taken as the real signal, and its own SL/OCO
    immediately cancels the other side:
      - a buy-stop  above that candle's high
      - a sell-stop below that candle's low
    offset by each symbol's own buffer (auto-tuned daily — see
    mt4/tuned_params.py), placed on every symbol in SYMBOLS simultaneously
  • Initial SL on fill = the opposite side of the opening range (classic ORB
    stop placement) — whichever side triggers first cancels the other
  • Risk: flat ORB_RISK_PCT of balance per trade, same across all symbols
  • No TP — checkpoint-trail exit: SL locks to the last-passed checkpoint
    (per-symbol checkpoint_pct, see mt4/tuned_params.py) once price gives
    back a fraction of one checkpoint's distance from peak. That giveback
    fraction widens with checkpoints hit (see _pullback_frac_for), so
    winners past the first checkpoint get more room instead of every trade
    being clipped at the same tiny pullback
  • Any stop order still unfilled after ORB_WINDOW_MINUTES is cancelled —
    at most len(SYMBOLS) trades a day, no re-entries, nothing outside the
    open window
"""
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
from zoneinfo import ZoneInfo

from config import (
    DATA_DIR, ORB_RISK_PCT, ORB_WINDOW_MINUTES, ORB_MAX_SPREAD_FRAC,
    ORB_DAILY_MAX_LOSS_R, ORB_SKIP_NFP, ORB_SKIP_DATES,
)

logger = logging.getLogger(__name__)

UTC   = timezone.utc
NY_TZ = ZoneInfo("America/New_York")

# ── Strategy constants ─────────────────────────────────────────────────────────
POLL_SECS          = 1      # scan / trail interval in seconds
# CHECKPOINT_PCT/BREAKEVEN_PCT/PULLBACK_FRAC below stopped being what actually
# trades 2026-08-13 — they're now only the seed defaults mt4/tuned_params.py
# falls back to the first time a symbol has no saved state. The live trader
# reads per-symbol values from tuned_params.get(symbol) instead, which
# mt4/auto_tuner.py adjusts daily. The history below (why these numbers were
# picked) still applies as the starting point every symbol was seeded from.
# CHECKPOINT_PCT/PULLBACK_FRAC widened 2026-08-03: direct inspection of the live
# trade log showed 68% of all XAU winners were closing at just 0.15-0.2R (the
# old CHECKPOINT_PCT) — the trail was locking in on the first tiny pullback
# after clearing the first checkpoint (giveback tolerance was only
# 0.30*0.15=0.045R, a hair-trigger). avg win size was flat (~0.3-0.4R)
# regardless of entry buffer, proving buffer distance was never the lever —
# the trail was cutting every trade short before it could ride a real move.
# Swept CHECKPOINT_PCT x PULLBACK_FRAC on the full 12mo S5-resolution
# backtest at unchanged buffers/trade count (729 trades/yr, both years).
# Picked by risk-adjusted return (NetR/MaxDD), not raw NetR — raw NetR kept
# climbing the looser the trail got (up to +534R at the extreme), but that
# was just trading more drawdown for a worse ratio (MaxDD 17.76R->66.21R,
# NetR/MaxDD 0.35->8.08 at the loosest tested value). NetR/MaxDD actually
# peaks at CHECKPOINT_PCT=0.25, PULLBACK_FRAC=1.00: PF 1.04->1.83,
# NetR +6.30->+187.10R/yr, and MaxDD *drops* 17.76R->13.30R despite the
# profit increase (ratio 0.35->14.06, the best of the whole grid).
CHECKPOINT_PCT     = 0.25   # lock SL to the last-passed N×risk checkpoint on a reversal candle
BREAKEVEN_PCT      = 0.25   # move SL to entry (zero risk) once real R reaches this. Raised from
                             # 0.08 (2026-07-22) — a stop-entry fill already confirms breakout
                             # momentum, so a tiny post-fill tick shouldn't be treated as a
                             # reversal signal. At 0.08 (below CHECKPOINT_PCT), breakeven fired
                             # before the trade ever reached its first checkpoint, so ordinary
                             # post-open noise scratched most winners flat within seconds
                             # (2026-07-21: several trades held 0.0-0.3m). Set above
                             # CHECKPOINT_PCT so a trade clears checkpoint 1 first — the
                             # checkpoint trail's own pullback-from-peak requirement becomes
                             # the real safety net instead of an instant SL-to-entry snap.
                             # Backtested 2026-07-26 against 0.05-0.30 (--s5, 2025-07-06 to
                             # 2026-07-06): 0.08/0.05 both land ~263-266R; anything >=
                             # CHECKPOINT_PCT (0.15-0.30, all identical) clears +266.81R, WR
                             # 57.5%, and cuts scratch-at-breakeven exits from 21 to 13 — this
                             # is the actual mechanism at work, not a specific magic number.
PULLBACK_FRAC      = 0.80   # trail trigger at checkpoint 1: lock the last-passed checkpoint
                             # once price gives back this fraction of one checkpoint's distance
                             # from peak — reacts every poll (~1s) instead of waiting up to 60s
                             # for a full 1-min reversal candle to close.
                             # Widened from 0.50 (2026-08-10) — the 2026-08-04 sweep that picked
                             # 0.50 ran on backtest_orb.py's exit walk, which was 1-min-bar-only
                             # (`_simulate_exit` only ever saw `df_1m[df_1m.index > fill_ts]`) and
                             # so was structurally blind to any reversal inside the fill's own
                             # 1-min candle — exactly the live failure mode hit twice (2026-08-03,
                             # 2026-08-10, both NAS100: filled and stopped out within the same
                             # minute). Fixed the exit walk to actually replay S5 bars through the
                             # rest of the entry window before falling back to 1-min (verified: the
                             # corrected sim now reproduces the 08-10 NAS100 stoploss instead of
                             # scoring it a checkpoint win) — which means every PULLBACK_FRAC
                             # conclusion drawn before this date was fit against a sim that
                             # couldn't see same-candle reversals at all. Re-swept 0.30-2.00 on the
                             # corrected engine (full year, 2025-08-10 to 2026-08-09): the tighten-
                             # vs-loosen relationship flips — NetR/DD peaks at 0.80 (+98.46R,
                             # MaxDD 22.8%, ratio 4.33) vs 0.50's (+38.96R, MaxDD 44.6%, ratio
                             # 0.87), and every symbol individually improves. Re-confirmed jointly
                             # with the 2026-08-10 ORB_BUFFER_BY_SYMBOL retune (config.py) via
                             # coordinate-descent refinement: NetR +151.69R, MaxDD 21.5%, NetR/DD
                             # 7.04. WR drops 69%->60% (more small losses, bigger wins) — expect
                             # it to feel choppier day-to-day despite the better risk-adjusted
                             # return. Re-verify against live results before tuning further.
PULLBACK_FRAC_STEPS = {2: 1.60, 3: 2.66}   # from checkpoint 2 onward, loosen the giveback
                             # tolerance instead of holding it at PULLBACK_FRAC forever — a
                             # trade that's proven itself past the first checkpoint gets more
                             # room. Scaled proportionally to the 2026-08-10 PULLBACK_FRAC=0.80
                             # change to preserve the original ratio (2x / 3.33x base).
MAX_PULLBACK_GBP   = 100.0  # hard ceiling (2026-08-04): regardless of what the R-based pullback
                             # above would otherwise allow, never let more than this much real
                             # £ profit slip away unlocked from its peak — a bigger position
                             # (larger lot/initial_risk) makes the R-based giveback bigger in
                             # cash terms too, and this caps that in absolute terms. Judged live/
                             # forward-test only — the backtest engine sizes trades in R, not
                             # live account balance per trade, so this can't be swept there.
NY_OPEN_HOUR       = 9
NY_OPEN_MINUTE     = 30
CANDLE_SETTLE_SECS = 1       # first attempt to read the reference candle this long after it closes
PRESTAGE_SECS      = 75      # fetch balance/margin/margin-rates this long before the open
REF_RETRY_SECS     = 20      # keep polling for the reference candle this long before skipping the day
SPREAD_WAIT_SECS   = 12      # give a blown-out spread this long to normalise before skipping.
                             # Was cut to 3s (2026-07-29) purely because PLACE_LEAD_SECS=2 left no
                             # budget for a longer wait — now that lead time is back to 30s there's
                             # ~29s of runway before this even starts, so restore the original 12s
                             # instead of skipping symbols on a spread that would've settled given
                             # a few more seconds.
PLACE_LEAD_SECS    = 30      # brackets must be resting with OANDA at least this long before the
                             # bell (2026-07-27: placing after the open meant the wrong-side guard
                             # was reading mid-price *after* the opening burst had already moved,
                             # skipping the side that would've been fine and leaving the other to
                             # get whipsawed. Reference candle moved back a minute so it closes
                             # well before the open, giving real time to fetch it and size the
                             # trade before the bell — instead of racing the open to decide).
                             # Raised back to 30 (2026-08-01): a lead time of just 2s left almost
                             # no runway to fetch the reference candle, size the trade and place
                             # both stop orders before the bell — any hiccup pushed placement past
                             # the open entirely (2026-07-30 US30/XAU both skipped as
                             # "already through at the open"). 30s of resting time is intentional
                             # now: the bracket sits at its correct distance from the range through
                             # the open, and whichever side the market actually breaks takes the
                             # fill — cutting the lead time short was never the fix for an early
                             # fill, it just traded "arrives too early" risk for "doesn't arrive at
                             # all" risk.
_EMERGENCY_FLOOR   = 200.0  # minimum emergency-stop threshold (£) — protects tiny accounts
_EMERGENCY_R_MULT  = 3.0    # scale the threshold to N x the trade's own intended 1R risk,
                             # so it only catches genuine anomalies (SL failed to attach, a
                             # gap past the stop, monitoring stalled) instead of firing on
                             # ordinary price noise once position size scales with balance

PNL_CORRECTION_DELAY_SECS = 90    # how long to wait before re-checking an estimated P&L
                                   # against OANDA's settled realizedPL. get_trade_pnl already
                                   # waits up to ~100s for the settled figure before the caller
                                   # ever falls back to an estimate (2026-08-26), so this only
                                   # fires in the rare case OANDA is still unsettled after that —
                                   # a final safety net, not the primary path to the real number
PNL_CORRECTION_TOLERANCE_GBP = 0.005  # ignore only float dust — 2026-09-01: 0.05 let a genuine
                                       # 1p gap through uncorrected on top of the _fmt_gbp
                                       # display-rounding fix above; this only matters for the
                                       # rare case this safety net actually fires

SYMBOLS = [
    {"symbol": "NAS100",  "oanda": "NAS100_USD"},
    {"symbol": "US30",    "oanda": "US30_USD"},
]
# XAU/USD paused 2026-09-14: consistent net loser in every backtest window
# (-7.32R over Jun-Sep, -1.15R over the trailing month) and the only symbol
# whose auto_tuner fit-period R stayed negative for days straight in live
# logs (see mt4/auto_tuner.py). NAS100/US30 backtest breakeven-to-positive
# over the same windows. Re-add once a walk-forward window shows it
# clearing the same gate the other two symbols pass.

# place_trade()/place_stop_entry_order() send units = lot * 100 to OANDA
# (mt4/trader.py), so lot sizing here must divide by that same 100 to
# actually hit ORB_RISK_PCT of the balance.
_MAX_LOT_HARD = {
    "XAU/USD": 200.0,
    "NAS100":  20.0,
    "US30":    10.0,
}

_DB = DATA_DIR / "signals.db"


# ── Lot sizing ─────────────────────────────────────────────────────────────────

def _lot_size(symbol: str, balance: float, sl_distance: float, risk_pct: float) -> float:
    if sl_distance <= 0:
        return 0.01
    lot = (balance * risk_pct) / (sl_distance * 100)
    hard_max = _MAX_LOT_HARD.get(symbol, float("inf"))
    return min(max(0.01, round(lot, 2)), hard_max)


# ── Trade log ──────────────────────────────────────────────────────────────────

def _init_db() -> None:
    with sqlite3.connect(_DB) as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS scalp_trades (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     TEXT    NOT NULL,
                symbol      TEXT    NOT NULL,
                direction   TEXT    NOT NULL,
                lot         REAL    NOT NULL,
                entry       REAL    NOT NULL,
                sl          REAL    NOT NULL,
                entry_time  REAL    NOT NULL,
                close_time  REAL,
                final_pnl   REAL,
                exit_reason TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS orb_state (
                chat_id          TEXT PRIMARY KEY,
                last_traded_date TEXT
            )
        """)


def _get_last_traded_date(chat_id: str) -> Optional[str]:
    with sqlite3.connect(_DB) as c:
        row = c.execute(
            "SELECT last_traded_date FROM orb_state WHERE chat_id=?", (chat_id,)
        ).fetchone()
        return row[0] if row else None


def _set_last_traded_date(chat_id: str, date_str: str) -> None:
    with sqlite3.connect(_DB) as c:
        c.execute("""
            INSERT INTO orb_state (chat_id, last_traded_date) VALUES (?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET last_traded_date=excluded.last_traded_date
        """, (chat_id, date_str))


def _log_open(chat_id, symbol, direction, lot, entry, sl) -> int:
    with sqlite3.connect(_DB) as c:
        cur = c.execute("""
            INSERT INTO scalp_trades (chat_id, symbol, direction, lot, entry, sl, entry_time)
            VALUES (?,?,?,?,?,?,?)
        """, (chat_id, symbol, direction, lot, entry, sl, time.time()))
        return cur.lastrowid


def _log_close(row_id: int, pnl: float, reason: str) -> None:
    with sqlite3.connect(_DB) as c:
        c.execute("""
            UPDATE scalp_trades SET close_time=?, final_pnl=?, exit_reason=?
             WHERE id=?
        """, (time.time(), pnl, reason, row_id))


def _schedule_pnl_correction(
    log_id:      int,
    trade_id:    str,
    symbol:      str,
    direction:   str,
    reported_pnl: float,
    acct_id:     str,
    api_key:     str,
    env_flag:    str,
    notify_fn,
) -> None:
    """
    Re-check an estimated close P&L once OANDA has had more time to settle
    realizedPL, and correct the record + notify if it turns out different.
    Runs in its own daemon thread so it never blocks the trade loop moving
    on to the next symbol.
    """
    from mt4.trader import get_trade_pnl

    def _worker() -> None:
        time.sleep(PNL_CORRECTION_DELAY_SECS)
        real_pnl = get_trade_pnl(trade_id, acct_id, api_key, env_flag)
        if real_pnl is None:
            logger.warning(f"[scalp] {symbol} P&L correction check: still no realizedPL from OANDA")
            return
        if abs(real_pnl - reported_pnl) < PNL_CORRECTION_TOLERANCE_GBP:
            return
        _log_close(log_id, real_pnl, "corrected")
        notify_fn(
            f"P&L correction — {symbol} ({direction})\n"
            f"Reported: £{_fmt_gbp(reported_pnl)} (estimated)  →  Actual: £{_fmt_gbp(real_pnl)}"
        )

    threading.Thread(target=_worker, daemon=True, name=f"pnl-correct-{symbol}-{trade_id}").start()


def _realized_pnl_since(chat_id: str, since_ts: float) -> float:
    """Sum of closed-trade P&L (£) for this chat since the given epoch."""
    try:
        with sqlite3.connect(_DB) as c:
            row = c.execute(
                "SELECT SUM(final_pnl) FROM scalp_trades "
                "WHERE chat_id=? AND close_time>=? AND final_pnl IS NOT NULL",
                (chat_id, since_ts),
            ).fetchone()
        return float(row[0] or 0.0)
    except Exception:
        return 0.0


# Trades before this are from the old momentum-scalper strategy (replaced by
# ORB on Jul 8, 2026) and would skew win rate/P&L for the current strategy.
_ORB_STRATEGY_START_TS = 1783468800.0   # 2026-07-08 00:00:00 UTC


def get_stats() -> dict:
    try:
        with sqlite3.connect(_DB) as c:
            c.row_factory = sqlite3.Row
            row = c.execute("""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN final_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                       SUM(final_pnl) AS total_pnl
                  FROM scalp_trades
                 WHERE final_pnl IS NOT NULL AND entry_time >= ?
            """, (_ORB_STRATEGY_START_TS,)).fetchone()
        if not row or row["total"] == 0:
            return {"total": 0, "wins": 0, "total_pnl": 0.0}
        return {
            "total":     row["total"],
            "wins":      row["wins"] or 0,
            "total_pnl": round(row["total_pnl"] or 0, 2),
        }
    except Exception:
        return {"total": 0, "wins": 0, "total_pnl": 0.0}


def get_recent_trades(n: int = 10) -> list[dict]:
    try:
        with sqlite3.connect(_DB) as c:
            c.row_factory = sqlite3.Row
            rows = c.execute("""
                SELECT * FROM scalp_trades WHERE entry_time >= ?
                 ORDER BY entry_time DESC LIMIT ?
            """, (_ORB_STRATEGY_START_TS, n)).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


# ── Process state ──────────────────────────────────────────────────────────────

_stop_events: dict[str, threading.Event] = {}
_stop_lock    = threading.Lock()

_active_symbols: dict[str, set[str]] = {}   # chat_id → symbols currently in a trade
_active_lock     = threading.Lock()


def is_running(chat_id: str) -> bool:
    evt = _stop_events.get(chat_id)
    return evt is not None and not evt.is_set()


def has_open_trade(chat_id: str) -> bool:
    return bool(_active_symbols.get(chat_id))


def _mark_active(chat_id: str, symbol: str) -> None:
    with _active_lock:
        _active_symbols.setdefault(chat_id, set()).add(symbol)


def _mark_inactive(chat_id: str, symbol: str) -> None:
    with _active_lock:
        s = _active_symbols.get(chat_id)
        if s:
            s.discard(symbol)


def start(chat_id: str, account: dict, notify_fn) -> bool:
    _init_db()
    with _stop_lock:
        if is_running(chat_id):
            return False
        stop = threading.Event()
        _stop_events[chat_id] = stop
    threading.Thread(
        target=_main_loop,
        args=(chat_id, account, notify_fn, stop),
        daemon=True,
        name=f"orb-{chat_id}",
    ).start()
    return True


def stop(chat_id: str) -> bool:
    with _stop_lock:
        evt = _stop_events.get(chat_id)
        if not evt or evt.is_set():
            return False
        evt.set()
    return True


# ── Test / dry-run order placement ──────────────────────────────────────────────

_TEST_DISTANCE_PCT = 0.03   # 3% away from current price — visible in the order
                            # book but not expected to fill within a short test
_TEST_GTD_MINUTES   = 15    # safety net: auto-expire even if never cancelled

def test_orb(chat_id: str, account: dict, notify_fn) -> None:
    """Places a real buy-stop/sell-stop bracket on all 3 ORB symbols, far
    enough from the current price that they shouldn't fill, purely so the
    order-placement mechanics can be visually confirmed on a demo account.
    Not wired into the normal ORB day-trading loop."""
    from data.oanda_candles import fetch_candles
    from mt4.trader import place_stop_entry_order

    acct_id  = account["metaapi_account_id"]
    api_key  = account["password"]
    env_flag = account.get("server", "practice")

    if env_flag == "live":
        notify_fn("[test] Refusing to run on a LIVE account — switch to demo first.")
        return

    gtd_time = (datetime.now(UTC) + timedelta(minutes=_TEST_GTD_MINUTES)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    ) + ".000000000Z"

    for sym_cfg in SYMBOLS:
        symbol, oanda_instr = sym_cfg["symbol"], sym_cfg["oanda"]
        fmt = _fmt_for(symbol)
        try:
            df_1m = fetch_candles("1min", 1, symbol, api_key, env_flag)
            price = float(df_1m["close"].iloc[-1])
        except Exception as e:
            notify_fn(f"[test] {symbol} — couldn't fetch current price: {e}")
            continue

        buy_price  = price * (1 + _TEST_DISTANCE_PCT)
        sell_price = price * (1 - _TEST_DISTANCE_PCT)

        buy_id = place_stop_entry_order(
            account_id=acct_id, direction="BUY", stop_price=buy_price, sl=price,
            lot_size=0.01, api_key=api_key, env_flag=env_flag,
            instrument=oanda_instr, gtd_time=gtd_time,
        )
        sell_id = place_stop_entry_order(
            account_id=acct_id, direction="SELL", stop_price=sell_price, sl=price,
            lot_size=0.01, api_key=api_key, env_flag=env_flag,
            instrument=oanda_instr, gtd_time=gtd_time,
        )
        fail_tag = lambda oid: "  [REJECTED]" if not oid else ""
        notify_fn(
            f"[test] ORB Bracket — {symbol}\n"
            f"{'='*28}\n"
            f"Current price: {fmt(price)}\n"
            f"BUY stop  @ {fmt(buy_price)}  (lot 0.01){fail_tag(buy_id)}\n"
            f"SELL stop @ {fmt(sell_price)}  (lot 0.01){fail_tag(sell_id)}\n"
            f"Auto-expires in {_TEST_GTD_MINUTES}m if you don't delete them first."
        )


def test_candle_match(chat_id: str, account: dict, notify_fn) -> None:
    """Read-only diagnostic for the exact lookup the real ORB entry uses:
    fetch recent 1-min candles, then find one by exact index equality —
    same mechanism as matching the 9:29 reference candle at market open,
    just run against the most recent completed candle instead (since
    9:29 hasn't happened yet). Proves the fetch + index-match path is
    sound without waiting for the actual open."""
    from data.oanda_candles import fetch_candles

    api_key  = account["password"]
    env_flag = account.get("server", "practice")

    for sym_cfg in SYMBOLS:
        symbol = sym_cfg["symbol"]
        try:
            df_1m = fetch_candles("1min", 5, symbol, api_key, env_flag)
        except Exception as e:
            notify_fn(f"[candle-test] {symbol} — fetch failed: {e}")
            continue

        if df_1m.empty:
            notify_fn(f"[candle-test] {symbol} — no candles returned.")
            continue

        target = df_1m.index[-1]   # most recent completed candle, same role as the 9:29 ref candle
        match  = df_1m[df_1m.index == target]

        notify_fn(
            f"[candle-test] {symbol}\n"
            f"{'='*28}\n"
            f"Candles returned: {len(df_1m)}\n"
            f"Target index: {target} (tz={target.tzinfo})\n"
            f"Exact-match found: {'YES' if not match.empty else 'NO — would skip today!'}\n"
            f"Close @ target: {match['close'].iloc[0] if not match.empty else 'n/a'}"
        )


# ── Timing helpers ───────────────────────────────────────────────────────────────

def _todays_ny_open_utc(now_utc: datetime) -> datetime:
    """Today's NYSE cash open (9:30 AM America/New_York) expressed in UTC.
    Using ZoneInfo instead of a fixed UTC offset makes this auto-adjust for DST."""
    ny_now = now_utc.astimezone(NY_TZ)
    ny_open = ny_now.replace(hour=NY_OPEN_HOUR, minute=NY_OPEN_MINUTE, second=0, microsecond=0)
    return ny_open.astimezone(UTC)


def _fmt_for(symbol: str):
    is_forex = symbol in ("GBP/USD", "EUR/USD")
    is_index = symbol in ("NAS100", "US30")
    if is_forex:
        return lambda v: f"{v:.5f}"
    if is_index:
        return lambda v: f"${v:,.1f}"
    return lambda v: f"${v:,.2f}"


def _fmt_gbp(x: float, signed: bool = True) -> str:
    """Format a £ P&L figure, rounding half-up on the decimal value.
    Python's %.2f rounds the underlying binary double, which round-half-
    -evens: 341.645 is stored as ~341.64499999999998 and formats as
    "341.64" instead of the "341.65" a human (and OANDA's own statement)
    would show. NAS100's £-per-point lands on exact .xx5 boundaries far
    more often than XAU/US30's, which is why only its reports drifted a
    penny short (2026-08-27)."""
    q = Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{q:+.2f}" if signed else f"{q:.2f}"


# ── Main loop ──────────────────────────────────────────────────────────────────

def _main_loop(
    chat_id:    str,
    account:    dict,
    notify_fn,
    stop_event: threading.Event,
) -> None:
    from data.oanda_candles import fetch_candles
    from mt4.trader import (
        fetch_balance, fetch_margin_available, fetch_margin_rate, fetch_mid_price,
        fetch_spread, fetch_all_open_trades, place_stop_entry_order, cancel_order,
        close_trade,
    )

    acct_id  = account["metaapi_account_id"]
    api_key  = account["password"]
    env_flag = account.get("server", "practice")

    # commands.py already sends a "started" confirmation when /trade is
    # called — sending another one here duplicated it on every start.
    last_traded_date: Optional[str] = _get_last_traded_date(chat_id)
    last_balance_fail_date: Optional[str] = None   # so the market-open alert fires once/day
    monitored_trade_ids: set[str] = set()   # trades we've already spawned a monitor thread for
    logged_new_day: Optional[str] = None    # date we last logged "waiting for today's open" for
    staged_date: Optional[str] = None       # date the pre-open account snapshot below was taken
    staged_balance: Optional[float] = None
    staged_margin_available: Optional[float] = None
    staged_margin_rates: dict[str, Optional[float]] = {}

    logger.info(f"[orb] loop running for {chat_id}, last_traded_date={last_traded_date}")

    while not stop_event.is_set():
        try:
            now    = datetime.now(UTC)
            ny_now = now.astimezone(NY_TZ)
            # The trading "day" must follow the NY calendar, matching
            # _todays_ny_open_utc(). Using the UTC date here made the loop
            # roll to a new day at 00:00 UTC (8 PM NY) while window_deadline
            # still pointed at yesterday's open, so it skipped every day
            # before the market even opened.
            today = ny_now.strftime("%Y-%m-%d")

            if ny_now.weekday() >= 5:
                stop_event.wait(30)
                continue

            # News-day filter — NFP mornings (first Friday, 8:30 ET release)
            # and any explicit ORB_SKIP_DATES gap through both levels too
            # often to be worth bracketing.
            is_nfp = ORB_SKIP_NFP and ny_now.weekday() == 4 and ny_now.day <= 7
            if (is_nfp or today in ORB_SKIP_DATES) and last_traded_date != today:
                last_traded_date = today
                _set_last_traded_date(chat_id, today)
                why = "NFP day" if is_nfp else "skip-listed date"
                logger.info(f"[orb] {today} — {why}, no brackets today")
                notify_fn(f"ORB — {today} is a {why}, sitting out today's open.")
                continue

            # Orphan recovery — resume trailing on any live trade on our
            # watched instruments that this process isn't already monitoring
            # (e.g. a crash/restart mid-day after a stop order filled).
            known_instruments = {s["oanda"]: s for s in SYMBOLS}
            live_trades = fetch_all_open_trades(acct_id, api_key, env_flag) or []
            for t in live_trades:
                if t["instrument"] not in known_instruments:
                    continue
                if t["trade_id"] in monitored_trade_ids:
                    continue
                sym_cfg = known_instruments[t["instrument"]]
                if t["sl"] is None:
                    # Same rule as a same-session fill with no SL attached
                    # (below, in the fill-watching loop) — never leave a
                    # position unmanaged. Previously this silently `continue`d
                    # forever with no log or alert, so a trade that lost its
                    # SL (OANDA hiccup, manual removal) before a bot restart
                    # would sit open indefinitely with zero risk management
                    # and zero visibility. Mark it seen so this fires once,
                    # not every ~30s loop tick.
                    monitored_trade_ids.add(t["trade_id"])
                    notify_fn(
                        f"[warning] {sym_cfg['symbol']} — found untracked trade with "
                        f"no SL attached, closing for safety."
                    )
                    close_trade(t["trade_id"], acct_id, api_key, env_flag)
                    continue
                direction = "BUY" if t["units"] > 0 else "SELL"
                lot       = abs(t["units"]) / 100
                monitored_trade_ids.add(t["trade_id"])
                notify_fn(
                    f"[recovery] Found untracked {sym_cfg['symbol']} trade — "
                    f"resuming trail management."
                )
                _spawn_monitor(
                    chat_id=chat_id, symbol=sym_cfg["symbol"], oanda_instr=t["instrument"],
                    trade_id=t["trade_id"], direction=direction, entry=t["price"],
                    initial_sl=t["sl"], lot=lot,
                    acct_id=acct_id, api_key=api_key, env_flag=env_flag, notify_fn=notify_fn,
                )
                last_traded_date = today   # a live trade today means today's shot is used
                _set_last_traded_date(chat_id, today)

            if today == last_traded_date:
                stop_event.wait(30)
                continue

            if logged_new_day != today:
                logger.info(f"[orb] {today} — not yet traded (last_traded_date={last_traded_date}), watching for open")
                logged_new_day = today

            open_utc        = _todays_ny_open_utc(now)
            # Reference candle is the one BEFORE the bell's own candle (ET
            # 9:28:00-9:28:59), not the 9:29:00-9:29:59 candle that closes
            # exactly at the open. That one-minute shift means the range is
            # known a full PLACE_LEAD_SECS+ ahead of 9:30:00, so brackets can
            # be sized and resting at OANDA before the bell instead of being
            # fetched/decided/placed in a race against the opening burst
            # (everything slow — balance, margin, margin rates — is still
            # pre-staged at ~9:29 on top of that, see below).
            ref_candle_open  = open_utc - timedelta(minutes=2)
            ref_candle_close = open_utc - timedelta(minutes=1)
            prestage_at      = open_utc - timedelta(seconds=PRESTAGE_SECS)
            candle_ready     = ref_candle_close + timedelta(seconds=CANDLE_SETTLE_SECS)
            place_deadline   = open_utc - timedelta(seconds=PLACE_LEAD_SECS)
            window_deadline  = open_utc + timedelta(minutes=ORB_WINDOW_MINUTES)

            if now > window_deadline:
                # Started too late (or was stopped through the window) — no
                # trading opportunity left today, wait for tomorrow.
                logger.warning(
                    f"[orb] {today} — now ({now}) already past window_deadline "
                    f"({window_deadline}), skipping today with no brackets placed"
                )
                last_traded_date = today
                _set_last_traded_date(chat_id, today)
                continue

            if now < prestage_at:
                stop_event.wait(min((prestage_at - now).total_seconds(), 30))
                continue

            # ── Pre-stage account data BEFORE the bell ──────────────────────
            # These OANDA calls used to run after the open and pushed order
            # placement out to 9:30:05+ — long enough for the opening burst
            # to blow through a stop level before it existed. Take the
            # snapshot at ~9:29 instead so the pre-open hot path (once the
            # reference candle closes at ~9:29:00) is fetch-candle →
            # place-orders only.
            if staged_date != today:
                balance = fetch_balance(acct_id, api_key, env_flag)
                if not balance:
                    # Alert once per day the moment this happens, not just an
                    # easy-to-miss retry message — a silent OANDA auth blip
                    # here is exactly what caused a no-trade day before with
                    # zero visibility.
                    if last_balance_fail_date != today:
                        logger.warning(f"[orb] {today} — balance fetch failed before the open, retrying")
                        notify_fn(
                            "🚨 [alert] ORB — couldn't fetch account balance before market "
                            f"open, retrying until the {ORB_WINDOW_MINUTES}m entry window "
                            "closes. If this persists, check OANDA connectivity now."
                        )
                        last_balance_fail_date = today
                    stop_event.wait(2)
                    continue
                staged_balance          = balance
                staged_margin_available = fetch_margin_available(acct_id, api_key, env_flag)
                staged_margin_rates     = {
                    s["symbol"]: fetch_margin_rate(s["oanda"], acct_id, api_key, env_flag)
                    for s in SYMBOLS
                }
                staged_date = today
                logger.info(f"[orb] {today} — pre-staged for the open: balance={staged_balance}")

            if now < candle_ready:
                stop_event.wait(min((candle_ready - now).total_seconds(), 30))
                continue

            # ── Place brackets on all 3 symbols at once ─────────────────────
            # Each symbol's candle-fetch + order-placement runs on its own
            # thread so all 3 sets of stop orders go out concurrently instead
            # of one-by-one — a sequential loop meant the last symbol's orders
            # could go in several seconds after the first.
            balance          = staged_balance
            margin_available = staged_margin_available
            gtd_time = window_deadline.strftime("%Y-%m-%dT%H:%M:%S") + ".000000000Z"

            def _place_bracket(sym_cfg: dict) -> tuple[str, Optional[dict], str]:
                symbol, oanda_instr = sym_cfg["symbol"], sym_cfg["oanda"]
                fmt = _fmt_for(symbol)

                # The reference candle can take a moment to show up in the
                # feed after it closes — poll for it briefly instead of
                # giving up on the whole day after one early fetch. Capped at
                # place_deadline: retrying past that point defeats the reason
                # the reference candle was moved back a minute in the first
                # place (having the brackets resting before the bell).
                retry_deadline = min(place_deadline, candle_ready + timedelta(seconds=REF_RETRY_SECS))
                match = None
                last_err: Optional[Exception] = None
                while not stop_event.is_set():
                    try:
                        df_1m = fetch_candles("1min", 5, symbol, api_key, env_flag)
                        m = df_1m[df_1m.index == ref_candle_open]
                        if not m.empty:
                            match = m
                            break
                    except Exception as e:
                        last_err = e
                        logger.warning(f"[orb] {symbol} — candle fetch failed: {e!r}")
                    if datetime.now(UTC) >= retry_deadline:
                        break
                    stop_event.wait(1)

                if match is None:
                    logger.warning(
                        f"[orb] {symbol} — reference candle ({ref_candle_open}) not available "
                        f"in time to place {PLACE_LEAD_SECS}s before the open (last error: {last_err!r})"
                    )
                    return symbol, None, f"[warning] {symbol} — reference candle not available, skipping today."

                o_high = float(match["high"].iloc[0])
                o_low  = float(match["low"].iloc[0])
                logger.info(f"[orb] {symbol} — opening range {o_low}-{o_high}, balance={balance}")

                # Live per-symbol buffer/trail params — see mt4/tuned_params.py.
                # mt4/auto_tuner.py adjusts these day to day; this always reads
                # whatever's current, no restart needed.
                from mt4.tuned_params import get as get_tuned_params
                buffer = get_tuned_params(symbol)["buffer"]
                # These are the range-anchored levels, used only to size the
                # spread guard below (bracket_width) before price is checked.
                # Final buy_price/sell_price get re-anchored to current price
                # after the spread-check loop below — see that comment for why.
                raw_buy_price  = o_high + buffer
                raw_sell_price = o_low  - buffer

                # Hold here until the spread-check window actually lines up
                # with place_deadline. The candle fetch above usually matches
                # on the first try (no retry needed), so without this wait
                # the code fell straight through to placement early —
                # PLACE_LEAD_SECS capped the retry loops' deadlines but never
                # actually delayed placement itself (2026-07-28: orders went
                # in ~58s before the bell instead of the intended lead time).
                # With PLACE_LEAD_SECS=30/SPREAD_WAIT_SECS=3 this bounds
                # placement to within ~33s-30s before the bell.
                hold_until = place_deadline - timedelta(seconds=SPREAD_WAIT_SECS)
                while not stop_event.is_set():
                    remaining = (hold_until - datetime.now(UTC)).total_seconds()
                    if remaining <= 0:
                        break
                    stop_event.wait(min(remaining, 1))
                if stop_event.is_set():
                    return symbol, None, f"[warning] {symbol} — stopped before placement, no bracket placed today."

                # Spread guard — stops trigger on bid/ask, not mid, and the
                # open can blow the spread out to several points. If the
                # spread is a big fraction of the bracket width, a stop can
                # fire on spread noise with no real breakout behind it. Give
                # it a few seconds to normalise, then skip the symbol.
                bracket_width   = raw_buy_price - raw_sell_price
                spread_deadline = min(place_deadline, datetime.now(UTC) + timedelta(seconds=SPREAD_WAIT_SECS))
                mid = spread = None
                while not stop_event.is_set():
                    spread = fetch_spread(acct_id, api_key, env_flag, oanda_instr)
                    mid    = fetch_mid_price(oanda_instr, acct_id, api_key, env_flag)
                    if spread is None or spread <= ORB_MAX_SPREAD_FRAC * bracket_width:
                        break
                    if datetime.now(UTC) >= spread_deadline:
                        logger.warning(
                            f"[orb] {symbol} — spread {spread:.2f} still > "
                            f"{ORB_MAX_SPREAD_FRAC:.0%} of bracket width {bracket_width:.2f}, skipping today"
                        )
                        return symbol, None, (
                            f"[warning] {symbol} — spread {spread:.1f} too wide vs bracket "
                            f"width {bracket_width:.1f} before the open, skipping today."
                        )
                    stop_event.wait(1)

                # Re-anchor the entry levels to current price, not just the
                # (by now 30-90s stale) reference candle. Orders rest from
                # here until 9:30:00 — if the raw range-anchored level is
                # already within `buffer` of where price actually is, the
                # remaining pre-open seconds of ordinary drift can trigger it
                # on noise, before the real open ever happens. Pushing the
                # level out to `buffer` past *current* price means only a
                # genuine move from here can reach it — the open, not the
                # walk-up to it. If price hasn't drifted, this is a no-op
                # (raw level already satisfies the buffer from current price).
                buy_price  = max(raw_buy_price,  mid + buffer) if mid is not None else raw_buy_price
                sell_price = min(raw_sell_price, mid - buffer) if mid is not None else raw_sell_price

                buy_risk   = buy_price - o_low     # SL on fill = opposite side of the range
                sell_risk  = o_high - sell_price

                buy_lot  = _lot_size(symbol, balance, buy_risk,  ORB_RISK_PCT)
                sell_lot = _lot_size(symbol, balance, sell_risk, ORB_RISK_PCT)

                margin_rate = staged_margin_rates.get(symbol)
                if margin_available is not None and margin_rate:
                    per_symbol_margin = (margin_available / len(SYMBOLS)) * 0.90
                    max_lot = per_symbol_margin / (buy_price * margin_rate * 100)
                    if buy_lot > max_lot:
                        buy_lot = max(0.01, round(max_lot, 2))
                    if sell_lot > max_lot:
                        sell_lot = max(0.01, round(max_lot, 2))

                # Both sides go in every time, at their correct distance from
                # current price, resting PLACE_LEAD_SECS before the bell.
                # (A prior-day trend/bias filter that only armed the side
                # agreeing with yesterday's daily candle shipped 2026-09-14
                # and was reverted 2026-09-15: on its first live day it left
                # both NAS100 and US30 with only the BUY side armed — bias
                # was UP on both from a single prior green candle — and the
                # market sold off, turning a would-be SELL breakout into one
                # big BUY loss (NAS100) and one no-fill (US30, price never
                # reached the lone BUY stop). A single day's bias reading is
                # too noisy a signal to gate out an entire side; re-anchoring
                # above already keeps both levels genuinely out of reach of
                # pre-open drift, so there's no "already through" state to
                # detect either. Whichever level the market actually breaks
                # fills, and its own SL/OCO logic below cancels the other
                # side and manages risk from there.
                buy_id = sell_id = None
                t0 = time.perf_counter()
                buy_id = place_stop_entry_order(
                    account_id=acct_id, direction="BUY", stop_price=buy_price, sl=o_low,
                    lot_size=buy_lot, api_key=api_key, env_flag=env_flag,
                    instrument=oanda_instr, gtd_time=gtd_time,
                )
                sell_id = place_stop_entry_order(
                    account_id=acct_id, direction="SELL", stop_price=sell_price, sl=o_high,
                    lot_size=sell_lot, api_key=api_key, env_flag=env_flag,
                    instrument=oanda_instr, gtd_time=gtd_time,
                )
                place_ms   = (time.perf_counter() - t0) * 1000
                before_open = (open_utc - datetime.now(UTC)).total_seconds()

                # Latency audit — verify the PLACE_LEAD_SECS lead time
                # actually holds from the deployment host before trusting it
                # with size. Should read comfortably positive (placed before
                # the bell); anything near/below 0 means the lead time got
                # eaten by a slow candle fetch or a wide spread.
                logger.info(
                    f"[orb] {symbol} — buy_id={buy_id} sell_id={sell_id} "
                    f"buy_lot={buy_lot} sell_lot={sell_lot} mid={mid} spread={spread} "
                    f"placement={place_ms:.0f}ms, {before_open:+.2f}s before the bell"
                )
                if not buy_id and not sell_id:
                    why = "both stop orders were rejected by OANDA"
                    logger.warning(f"[orb] {symbol} — no bracket placed: {why}")
                    return symbol, None, f"[warning] {symbol} — {why}, no bracket placed today."

                def _tag(oid):
                    return "" if oid else "  [REJECTED]"

                msg = (
                    f"ORB Bracket — {symbol}\n"
                    f"{'='*28}\n"
                    f"Opening range: {fmt(o_low)} - {fmt(o_high)}\n"
                    f"BUY stop  @ {fmt(buy_price)}  (lot {buy_lot}){_tag(buy_id)}\n"
                    f"SELL stop @ {fmt(sell_price)}  (lot {sell_lot}){_tag(sell_id)}\n"
                    f"No TP — checkpoint trail  |  cancels in {ORB_WINDOW_MINUTES}m if unfilled"
                )
                entry = {"oanda": oanda_instr, "buy_id": buy_id, "sell_id": sell_id, "resolved": False}
                return symbol, entry, msg

            pending: dict[str, dict] = {}
            with ThreadPoolExecutor(max_workers=len(SYMBOLS)) as pool:
                results = list(pool.map(_place_bracket, SYMBOLS))

            for symbol, entry, msg in results:
                notify_fn(msg)
                if entry is not None:
                    pending[symbol] = entry

            last_traded_date = today
            _set_last_traded_date(chat_id, today)

            if not pending:
                # With no more routine per-symbol skips (wrong-side guard,
                # one-sided-spike guard both removed), all 3 symbols failing
                # to place together is no longer an expected outcome — it
                # means something broke (OANDA rejecting orders, spread
                # stuck wide, candle feed down), not normal daily variance.
                # Loud alert instead of a message easy to miss in the noise.
                logger.warning(f"[orb] {today} — no brackets placed on ANY symbol, see per-symbol warnings above")
                notify_fn(
                    "🚨 [alert] ORB — no brackets placed on ANY symbol today, see warnings "
                    "above. All 3 markets failing together usually means something's broken "
                    "(OANDA rejections, stuck-wide spread, feed down) — check now."
                )
                continue

            # ── Watch for fills until the entry window closes ─────────────
            ny_midnight_ts = (open_utc - timedelta(hours=NY_OPEN_HOUR, minutes=NY_OPEN_MINUTE)).timestamp()
            daily_loss_cap = ORB_DAILY_MAX_LOSS_R * balance * ORB_RISK_PCT
            while now < window_deadline and not stop_event.is_set() and any(
                not p["resolved"] for p in pending.values()
            ):
                # Daily circuit breaker — once today's realised loss reaches
                # ORB_DAILY_MAX_LOSS_R full-risk losses, pull every bracket
                # that hasn't filled yet. Trades already open keep their SL
                # and monitor; this only stops adding NEW risk on a bad day.
                realized = _realized_pnl_since(chat_id, ny_midnight_ts)
                if realized <= -daily_loss_cap:
                    pulled = []
                    for symbol, p in pending.items():
                        if p["resolved"]:
                            continue
                        if p["buy_id"]:
                            cancel_order(p["buy_id"], acct_id, api_key, env_flag)
                        if p["sell_id"]:
                            cancel_order(p["sell_id"], acct_id, api_key, env_flag)
                        p["resolved"] = True
                        pulled.append(symbol)
                    if pulled:
                        logger.warning(f"[orb] {today} — daily loss cap hit (£{_fmt_gbp(realized)}), pulled {pulled}")
                        notify_fn(
                            f"ORB — daily loss cap hit (£{_fmt_gbp(realized)} ≤ -£{_fmt_gbp(daily_loss_cap, signed=False)}), "
                            f"cancelled unfilled brackets: {', '.join(pulled)}."
                        )
                    break
                live_trades = fetch_all_open_trades(acct_id, api_key, env_flag) or []
                for symbol, p in pending.items():
                    if p["resolved"]:
                        continue
                    fill = next(
                        (t for t in live_trades
                         if t["instrument"] == p["oanda"] and t["trade_id"] not in monitored_trade_ids),
                        None,
                    )
                    if fill is None:
                        continue

                    p["resolved"] = True
                    monitored_trade_ids.add(fill["trade_id"])
                    direction   = "BUY" if fill["units"] > 0 else "SELL"
                    other_id    = p["sell_id"] if direction == "BUY" else p["buy_id"]
                    if other_id:
                        cancel_order(other_id, acct_id, api_key, env_flag)

                    # Brackets now rest PLACE_LEAD_SECS (30s) before the bell
                    # on purpose, so a fill landing slightly ahead of 9:30:00
                    # is expected, not a fault to void — the stop is sitting
                    # at its correct breakout distance from the opening
                    # range, and whichever side the market actually reaches
                    # first is the real signal. Just take the fill and start
                    # trailing it like any other.
                    entry = fill["price"]
                    sl    = fill["sl"]
                    if sl is None:
                        # Should not happen — every stop-entry order here carries
                        # stopLossOnFill — but never trail with an unknown risk basis.
                        notify_fn(f"[warning] {symbol} — filled with no SL attached, closing for safety.")
                        close_trade(fill["trade_id"], acct_id, api_key, env_flag)
                        continue
                    lot   = abs(fill["units"]) / 100

                    notify_fn(
                        f"ORB Fill — {symbol}\n"
                        f"{direction} @ {_fmt_for(symbol)(entry)}  SL: {_fmt_for(symbol)(sl)}"
                    )
                    _spawn_monitor(
                        chat_id=chat_id, symbol=symbol, oanda_instr=p["oanda"],
                        trade_id=fill["trade_id"], direction=direction, entry=entry,
                        initial_sl=sl, lot=lot,
                        acct_id=acct_id, api_key=api_key, env_flag=env_flag, notify_fn=notify_fn,
                    )

                now = datetime.now(UTC)
                if any(not p["resolved"] for p in pending.values()):
                    stop_event.wait(POLL_SECS)

            # Window closed — cancel anything still unfilled (GTD on the
            # order is a backstop; cancel proactively so /status is accurate
            # immediately instead of waiting for OANDA's own expiry).
            for symbol, p in pending.items():
                if p["resolved"]:
                    continue
                if p["buy_id"]:
                    cancel_order(p["buy_id"], acct_id, api_key, env_flag)
                if p["sell_id"]:
                    cancel_order(p["sell_id"], acct_id, api_key, env_flag)
                notify_fn(f"ORB — {symbol}: no breakout within {ORB_WINDOW_MINUTES}m, orders cancelled.")

        except Exception as e:
            logger.exception(f"[orb] loop error for {chat_id}: {e}")
            stop_event.wait(30)

    logger.info(f"[orb] loop stopped for {chat_id}")
    with _stop_lock:
        _stop_events.pop(chat_id, None)


def _spawn_monitor(
    chat_id, symbol, oanda_instr, trade_id, direction, entry, initial_sl, lot,
    acct_id, api_key, env_flag, notify_fn,
) -> None:
    fmt = _fmt_for(symbol)
    log_id = _log_open(chat_id, symbol, direction, lot, entry, initial_sl)
    _mark_active(chat_id, symbol)

    def _run():
        # Runs for as long as the trade stays open — independent of the
        # entry window, since checkpoint-trail management has no time limit.
        stop_event = _stop_events.get(chat_id) or threading.Event()
        try:
            _monitor_trade(
                stop_event=stop_event, chat_id=chat_id, trade_id=trade_id,
                symbol=symbol, oanda_instr=oanda_instr, direction=direction,
                entry=entry, initial_sl=initial_sl, log_id=log_id,
                acct_id=acct_id, api_key=api_key, env_flag=env_flag,
                notify_fn=notify_fn, fmt=fmt, lot=lot,
            )
        finally:
            _mark_inactive(chat_id, symbol)

    threading.Thread(target=_run, daemon=True, name=f"orb-monitor-{chat_id}-{symbol}").start()


# ── Trade monitor ──────────────────────────────────────────────────────────────

def _pullback_frac_for(checkpoints_hit: int, pullback_frac: float = PULLBACK_FRAC) -> float:
    """Giveback tolerance for the checkpoint trail, as a fraction of one
    checkpoint's distance. Shared by live trading and the backtest so the two
    can never drift apart. pullback_frac is per-symbol (mt4/tuned_params.py)
    — this scales the same checkpoint-2/3 ratios (2.0x/3.325x, preserved
    from the original 1.60/0.80 and 2.66/0.80 values) around whatever base
    value is currently live for that symbol."""
    from mt4.tuned_params import PULLBACK_STEP_RATIOS
    if checkpoints_hit >= 3:
        return pullback_frac * PULLBACK_STEP_RATIOS[3]
    if checkpoints_hit == 2:
        return pullback_frac * PULLBACK_STEP_RATIOS[2]
    return pullback_frac


def _monitor_trade(
    stop_event:  threading.Event,
    chat_id:     str,
    trade_id:    str,
    symbol:      str,
    oanda_instr: str,
    direction:   str,
    entry:       float,
    initial_sl:  float,
    log_id:      int,
    acct_id:     str,
    api_key:     str,
    env_flag:    str,
    notify_fn,
    fmt,
    lot:         float = 0.01,
) -> tuple[float, str]:
    """
    Monitor an open ORB trade.
    Checkpoint trail: SL locks to the last-passed 0.15R checkpoint, but only
    moves once price gives back part of a checkpoint's distance from peak —
    gives room through normal pullbacks instead of trailing every tick.
    No TP — only exit is SL hit or manual stop.
    Returns (pnl, reason).
    """
    from mt4.trader import (
        fetch_open_trades, fetch_mid_price, fetch_spread,
        close_trade, get_trade_pnl, get_trade_close_price, update_trade_sl,
    )
    from mt4.tuned_params import get as get_tuned_params

    # Fetched once at trade start, not re-read per poll — a trade's own exit
    # rules shouldn't shift mid-flight if the tuner updates the symbol's
    # params for tomorrow's trade while this one's still open.
    params         = get_tuned_params(symbol)
    checkpoint_pct = params["checkpoint_pct"]
    breakeven_pct  = params["breakeven_pct"]
    pullback_frac  = params["pullback_frac"]

    initial_risk    = abs(entry - initial_sl)
    current_sl      = initial_sl
    checkpoints_hit = 0
    peak            = entry
    peak_pnl        = 0.0   # highest real unrealized £ P&L seen — for MAX_PULLBACK_GBP below
    fetch_fails     = 0
    start_time      = time.time()
    unrl            = 0.0   # last known real unrealized P&L — fallback when OANDA's
                             # per-trade lookup lags right after close (see below)

    # A stop hit closes the position by crossing the spread, so any SL we
    # place to "lock in" profit or breakeven must sit one spread further out
    # than the nominal target, or the round-trip spread cost eats the locked
    # amount. Refreshed periodically below (SPREAD_REFRESH_SECS), not just
    # read once at trade start — a stale reading (or a single failed fetch
    # silently defaulting to 0) would otherwise leave that safety margin
    # wrong for the trade's whole life, e.g. if a news spike widens the
    # spread well past whatever it was at fill.
    spread_buffer = fetch_spread(acct_id, api_key, env_flag, instrument=oanda_instr)
    if spread_buffer is None:
        logger.warning(f"[scalp] {symbol} — initial spread fetch failed, starting with 0 buffer until it refreshes")
        spread_buffer = 0.0
    last_spread_fetch = time.time()
    SPREAD_REFRESH_SECS = 10   # re-check this often rather than every poll —
                               # keeps the buffer current without doubling
                               # API calls on every ~1s tick

    # Scale the emergency-stop to this trade's own position size instead of a
    # flat £ figure — see _EMERGENCY_R_MULT above.
    emergency_threshold = max(_EMERGENCY_FLOOR, initial_risk * lot * 100 * _EMERGENCY_R_MULT)

    while not stop_event.is_set():
        stop_event.wait(POLL_SECS)

        trades = fetch_open_trades([trade_id], acct_id, api_key, env_flag)

        if trades is None:
            fetch_fails += 1
            if fetch_fails >= 20:     # 5 minutes of failures
                pnl = get_trade_pnl(trade_id, acct_id, api_key, env_flag)
                if pnl is None:
                    pnl = unrl
                    _schedule_pnl_correction(log_id, trade_id, symbol, direction, pnl,
                                              acct_id, api_key, env_flag, notify_fn)
                _log_close(log_id, pnl, "oanda_timeout")
                notify_fn(f"OANDA unreachable — check {symbol} trade manually.")
                return pnl, "oanda_timeout"
            continue

        fetch_fails = 0

        # Emergency stop
        if trades:
            unrl = trades[0].get("unrealized_pl", 0.0)
            if unrl <= -emergency_threshold:
                close_trade(trade_id, acct_id, api_key, env_flag)
                pnl = get_trade_pnl(trade_id, acct_id, api_key, env_flag)
                if pnl is None:
                    pnl = unrl
                    _schedule_pnl_correction(log_id, trade_id, symbol, direction, pnl,
                                              acct_id, api_key, env_flag, notify_fn)
                _log_close(log_id, pnl, "emergency_stop")
                notify_fn(
                    f"Emergency Stop — {symbol}\n"
                    f"P&L: £{_fmt_gbp(pnl)}  |  Held: {(time.time()-start_time)/60:.1f}m"
                )
                return pnl, "emergency_stop"

        # Trade closed by OANDA (SL hit)
        if len(trades) == 0:
            pnl = get_trade_pnl(trade_id, acct_id, api_key, env_flag)
            estimated = pnl is None
            if estimated:
                # OANDA's per-trade lookup didn't come back even after
                # retries — fall back to the last polled real unrealized P&L
                # (at most ~1 poll cycle stale) instead of assuming zero.
                # Defaulting to 0.0 here previously reported real stop-loss
                # losses as a risk-free "BE £+0.00" close (2026-07-21).
                pnl = unrl
            won    = pnl > 0
            held   = (time.time() - start_time) / 60
            reason = "profit" if won else ("breakeven" if abs(pnl) < 0.10 else "stoploss")
            icon   = "WIN" if won else ("BE" if abs(pnl) < 0.10 else "LOSS")
            _log_close(log_id, pnl, reason + ("_est" if estimated else ""))
            close_price = get_trade_close_price(trade_id, acct_id, api_key, env_flag)
            exit_label  = f"closed @ {fmt(close_price)}" if close_price is not None else f"SL hit @ {fmt(current_sl)}"
            est_tag = "  (estimated — OANDA lagged on final P&L)" if estimated else ""
            notify_fn(
                f"{icon} — {symbol}\n"
                f"P&L: £{_fmt_gbp(pnl)}{est_tag}  |  Held: {held:.1f}m\n"
                f"{direction} @ {fmt(entry)}  →  {exit_label}"
            )
            if estimated:
                _schedule_pnl_correction(log_id, trade_id, symbol, direction, pnl,
                                          acct_id, api_key, env_flag, notify_fn)
            return pnl, reason

        current = fetch_mid_price(oanda_instr, acct_id, api_key, env_flag)
        if current is None:
            continue

        if time.time() - last_spread_fetch >= SPREAD_REFRESH_SECS:
            fresh_spread = fetch_spread(acct_id, api_key, env_flag, instrument=oanda_instr)
            if fresh_spread is not None:
                spread_buffer = fresh_spread
            last_spread_fetch = time.time()

        if direction == "BUY":
            peak = max(peak, current)
        else:
            peak = min(peak, current)

        # Checkpoints must be judged off OANDA's own unrealized_pl (the real,
        # spread-inclusive P&L), not off mid price.
        r_per_unit_risk = initial_risk * lot * 100
        real_r = (unrl / r_per_unit_risk) if r_per_unit_risk else 0.0
        checkpoints_hit = max(checkpoints_hit, int(real_r / checkpoint_pct))

        # Fast breakeven — move SL to entry the moment real profit reaches
        # breakeven_pct, without waiting for a full checkpoint or a reversal
        # signal.
        be_target = entry + spread_buffer if direction == "BUY" else entry - spread_buffer
        at_breakeven = (direction == "BUY" and current_sl >= be_target) or \
                       (direction == "SELL" and current_sl <= be_target)
        if not at_breakeven and real_r >= breakeven_pct:
            if update_trade_sl(trade_id, acct_id, api_key, env_flag,
                               new_sl=be_target, instrument=oanda_instr):
                current_sl = be_target
                notify_fn(f"Breakeven — {symbol}  SL locked @ {fmt(be_target)}  (risk-free)")

        peak_pnl = max(peak_pnl, unrl)

        # Trail trigger: once at least one checkpoint has passed, lock it in
        # as soon as EITHER (a) price gives back the checkpoint-scaled
        # fraction of one checkpoint's distance from peak, OR (b) real £
        # profit has given back MAX_PULLBACK_GBP from its peak — whichever
        # comes first. (b) is the hard ceiling: a bigger position makes (a)'s
        # giveback bigger in cash terms too, and this caps that regardless of
        # position size.
        if checkpoints_hit > 0:
            pullback_dist = _pullback_frac_for(checkpoints_hit, pullback_frac) * checkpoint_pct * initial_risk
            gave_back = (peak - current) if direction == "BUY" else (current - peak)
            gave_back_gbp = peak_pnl - unrl
            if gave_back >= pullback_dist or gave_back_gbp >= MAX_PULLBACK_GBP:
                locked_r  = checkpoints_hit * checkpoint_pct
                candidate = (
                    entry + locked_r * initial_risk + spread_buffer if direction == "BUY"
                    else entry - locked_r * initial_risk - spread_buffer
                )
                better = (
                    (direction == "BUY" and candidate > current_sl) or
                    (direction == "SELL" and candidate < current_sl)
                )
                if better:
                    if update_trade_sl(trade_id, acct_id, api_key, env_flag,
                                       new_sl=candidate, instrument=oanda_instr):
                        current_sl = candidate
                        notify_fn(
                            f"Checkpoint — {symbol}  SL locked @ {fmt(candidate)}  "
                            f"({locked_r:.2f}R secured)"
                        )

    # Manual stop
    close_trade(trade_id, acct_id, api_key, env_flag)
    pnl = get_trade_pnl(trade_id, acct_id, api_key, env_flag)
    if pnl is None:
        pnl = unrl
        _schedule_pnl_correction(log_id, trade_id, symbol, direction, pnl,
                                  acct_id, api_key, env_flag, notify_fn)
    _log_close(log_id, pnl, "manual")
    notify_fn(f"{symbol} closed manually.  P&L: £{_fmt_gbp(pnl)}")
    return pnl, "manual"
