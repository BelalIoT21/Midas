"""
backtest_orb.py — Opening Range Breakout (ORB) strategy backtest

Simulates the exact live strategy in mt4/scalp_trader.py:
  - one bracket/day at NYSE open (9:30 AM ET, DST-aware)
  - reference candle = 9:28:00-9:28:59 ET, not the 9:29:00-9:29:59 candle
    that closes exactly at the open — it closes a full PLACE_LEAD_SECS+
    ahead of 9:30:00 so the live bot can size the trade and have the
    brackets resting at OANDA before the bell instead of racing the
    opening burst to place them (matches mt4/scalp_trader.py)
  - buy-stop ORB_BUFFER_POINTS above its high, sell-stop ORB_BUFFER_POINTS
    below its low, on XAU/USD + NAS100 + US30
  - initial SL = opposite side of the reference range
  - unfilled brackets expire after ORB_WINDOW_MINUTES
  - no TP; breakeven at BREAKEVEN_PCT, then checkpoint trail at
    CHECKPOINT_PCT, locked in once price gives back a fraction of one
    checkpoint's distance from peak (that fraction widens with checkpoints
    hit — see _pullback_frac_for — so a trade that keeps running gets more
    room instead of being clipped at the same tiny giveback every time;
    approximated at 1-min bar resolution — OANDA history is bar data, the
    live bot polls mid-price every ~1s)

Usage:
  python backtest_orb.py --days 30
  python backtest_orb.py --start 2025-07-06 --end 2026-07-06
  python backtest_orb.py --start 2025-07-06 --end 2026-07-06 --s5

--s5 replays the fill window on 5-second OANDA candles instead of 1-minute
bars, modelling what the live bot actually does:
  - orders go live PLACE_LEAD_SECS (30s) before the bell and both sides stay
    resting through the whole entry window — no wrong-side guard, no voiding
    a fill for landing before 9:30:00; whichever level the market reaches
    first is the fill, exactly like the live bot
  - the exit walk also uses S5 bars for as long as S5 coverage exists past
    the fill (through the rest of the fetched entry window), THEN falls back
    to 1-min bars once S5 data runs out. Without this, a reversal that
    happens within the same 1-min candle as the fill is invisible to the
    sim — exactly the failure mode of a same-minute open-spike whipsaw
    (confirmed live 2026-08-03 and 2026-08-10: both times the fill and the
    stop-out happened inside one 1-min bar, so the old 1-min-only exit walk
    scored those trades as a small checkpoint win instead of the real
    stoploss). A `--s5` config comment claimed this was already fixed
    2026-08-03 but that version only ever lived in a throwaway scratchpad
    script — this is the actual fix, verified against the live log for
    2026-08-10 NAS100 (backtest now matches: stoploss, not checkpoint win).
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from dotenv import load_dotenv

load_dotenv()
sys.path.insert(0, str(Path(__file__).parent))

from data.oanda_candles import fetch_historical_range
from mt4.scalp_trader import SYMBOLS, BREAKEVEN_PCT, CHECKPOINT_PCT, PULLBACK_FRAC, PLACE_LEAD_SECS, _pullback_frac_for
from mt4.tuned_params import get as get_tuned_params
from config import ORB_RISK_PCT, ORB_WINDOW_MINUTES, ORB_SKIP_NFP, ORB_SKIP_DATES

UTC   = timezone.utc
NY_TZ = ZoneInfo("America/New_York")

INITIAL_BALANCE = 500.0

# Estimated round-trip spread cost per trade (price points), charged against
# every fill — stop entries cross the spread going in, stop exits cross it
# coming out, so round-trip = 2x the one-way bid/ask spread.
# Updated 2026-08-01 from real historical OANDA bid/ask S5 candles (practice
# account), sampled in a +-35s window around the actual 9:30 NY open across
# the last 45 trading days per symbol (not a random mid-session snapshot —
# see scratchpad/open_spread_check.py methodology). Average one-way spreads
# at the open: XAU/USD 0.629, NAS100 2.246, US30 4.717 -> round-trip 1.26 /
# 4.49 / 9.43. The previous values (1.1 / 3.0 / 6.0) came from a mid-session
# check and understated the open specifically, worst on the indices (NAS100
# +50%, US30 +57%) — the open genuinely trades wider than mid-day.
SPREAD_COST = {
    "XAU/USD": 1.26,
    "NAS100":  4.49,
    "US30":    9.43,
}


def _buffer_for(symbol: str) -> float:
    return get_tuned_params(symbol)["buffer"]


# ── Trend/bias filter ────────────────────────────────────────────────────────
# Validated 2026-09-14: only taking the ORB breakout that agrees with the
# PRIOR day's OANDA daily candle direction (close >= open -> UP -> only take
# BUY; else only SELL) roughly triples per-trade edge on the side that
# agrees vs. the side that disagrees (6mo sample, 257 trades: WITH bias WR
# 63.5%/PF 2.22/+0.317R avg, AGAINST bias WR 53.8%/PF 1.30/+0.088R avg —
# still net positive, not a pure loser, but consistently weaker on both
# NAS100 and US30 individually and across every window tested). Chose to
# skip the against-bias side entirely (not half-size it) for a simpler,
# higher-quality, lower-variance strategy — see scratchpad
# trend_filter_oanda_daily.py in that session for the full comparison.
# An earlier pass using a UTC-midnight day split (not OANDA's actual daily
# candle) overstated this effect (looked like against-bias was a net
# loser) — that was a day-boundary artifact, not a real reason it's this
# strong; the number backing the live decision is the OANDA-daily-candle
# one above.
def _daily_bias(df_daily: "pd.DataFrame") -> dict:
    """date -> 'UP'/'DOWN', from the prior COMPLETE OANDA daily candle.

    OANDA 'D' candles are timestamped at their OPEN (21:00 UTC = 5pm NY,
    the forex day rollover), so a row dated e.g. Aug 26 actually spans
    Aug 26 21:00 UTC -> Aug 27 21:00 UTC and describes the session most
    people would call "Aug 27" (that's when its own NY hours fall). A row
    at index i therefore represents calendar day dates[i].date()+1, not
    dates[i].date() — bias for that day comes from the PRIOR row (i-1).
    Getting this off by one silently guts the filter (confirmed
    2026-09-14: without the +1, ~85% of days still passed both sides
    through instead of the validated ~55%)."""
    bias: dict = {}
    dates = list(df_daily.index)
    for i in range(1, len(dates)):
        prev = df_daily.iloc[i - 1]
        session_day = dates[i].date() + timedelta(days=1)
        bias[session_day] = "UP" if prev["close"] >= prev["open"] else "DOWN"
    return bias


def _is_skip_day(d: date) -> bool:
    """News-day filter — mirrors the live bot: NFP (first Friday of the
    month, 8:30 ET release) plus any explicit ORB_SKIP_DATES."""
    if ORB_SKIP_NFP and d.weekday() == 4 and d.day <= 7:
        return True
    return str(d) in ORB_SKIP_DATES


@dataclass
class OrbTrade:
    day:          str
    symbol:       str
    direction:    str
    entry:        float
    sl:           float
    exit_price:   float
    pnl_r:        float
    exit_reason:  str
    minutes_held: float


def _ny_open_utc(d: date) -> datetime:
    ny_dt = datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY_TZ)
    return ny_dt.astimezone(UTC)


def _fetch_s5_window(symbol: str, start: datetime, end: datetime, api_key: str, env_flag: str) -> pd.DataFrame:
    """One OANDA request for the S5 candles between start and end (UTC)."""
    from data.oanda_candles import _get_with_retry, _base_url, _SYMBOL_MAP

    instrument = _SYMBOL_MAP.get(symbol, symbol.replace("/", "_"))
    resp = _get_with_retry(
        f"{_base_url(env_flag)}/v3/instruments/{instrument}/candles",
        headers={"Authorization": f"Bearer {api_key}"},
        params={
            "from":        start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "to":          end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "granularity": "S5",
            "price":       "M",
        },
    )
    resp.raise_for_status()
    candles = [c for c in resp.json().get("candles", []) if c.get("complete")]
    if not candles:
        return pd.DataFrame()
    rows = [{
        "datetime": c["time"],
        "open":  float(c["mid"]["o"]),
        "high":  float(c["mid"]["h"]),
        "low":   float(c["mid"]["l"]),
        "close": float(c["mid"]["c"]),
    } for c in candles]
    df = pd.DataFrame(rows)
    df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
    return df.set_index("datetime").sort_index()


# Buffer beyond PLACE_LEAD_SECS so the S5 fetch window always covers the
# brackets' actual resting period, plus margin for future lead-time changes.
_S5_PRE_OPEN_BUFFER_SECS = 30

def _build_s5_data(symbol: str, start_dt: datetime, end_dt: datetime,
                   api_key: str, env_flag: str, cache_dir: Path,
                   open_time_fn=None, session_label: str = "ny") -> pd.DataFrame:
    """S5 candles for every trading day's fill window, cached as one parquet.
    Starts PLACE_LEAD_SECS+buffer before the open — brackets rest live from
    open_utc - PLACE_LEAD_SECS, so fetching from open_utc onward (as this did
    before 2026-08-01) silently couldn't simulate any fill in that pre-open
    window at all. The cache filename bakes in the lead time so a later
    PLACE_LEAD_SECS change can't silently reuse a window that's now too
    short.

    open_time_fn(date) -> datetime picks the session open (default: NY cash
    open, _ny_open_utc) — pass a different one to test another session
    (e.g. a fixed-UTC-hour lambda) without touching the NY-open cache."""
    open_time_fn = open_time_fn or _ny_open_utc
    label_suffix = "" if session_label == "ny" else f"_{session_label}"
    safe_sym   = symbol.replace("/", "")
    lead_secs  = PLACE_LEAD_SECS + _S5_PRE_OPEN_BUFFER_SECS
    cache_file = cache_dir / f"{safe_sym}_s5open{label_suffix}_{start_dt.date()}_{end_dt.date()}_lead{lead_secs}.parquet"
    if cache_file.exists():
        df = pd.read_parquet(cache_file)
        print(f"  {symbol}: {len(df):,} S5 bars (cached)")
        return df

    frames: list[pd.DataFrame] = []
    d = start_dt.date()
    fetched = 0
    while d <= end_dt.date():
        if d.weekday() < 5:
            open_utc = open_time_fn(d)
            try:
                win = _fetch_s5_window(
                    symbol, open_utc - timedelta(seconds=lead_secs),
                    open_utc + timedelta(minutes=ORB_WINDOW_MINUTES + 1),
                    api_key, env_flag,
                )
                if not win.empty:
                    frames.append(win)
            except Exception as e:
                print(f"\n  {symbol} {d}: S5 fetch failed — {e}")
            fetched += 1
            if fetched % 25 == 0:
                print(f"  {symbol}: {fetched} days fetched...", flush=True)
        d += timedelta(days=1)

    df = pd.concat(frames).sort_index() if frames else pd.DataFrame()
    if not df.empty:
        df.to_parquet(cache_file)
    print(f"  {symbol}: {len(df):,} S5 bars fetched")
    return df


def _find_fill_s5(df_1m: pd.DataFrame, df_s5: pd.DataFrame, open_utc: datetime,
                  buffer: float, allowed_direction: str | None = None):
    """S5-resolution fill search modelling live placement latency + guard.
    allowed_direction=None checks both sides (default); "BUY"/"SELL" means
    only that side's stop order was ever placed — mirrors the live trend
    filter, which only arms the bracket side agreeing with the prior day's
    bias, so a disagreeing level breaching is a non-event, not a fill.
    Returns (direction, entry, initial_sl, fill_ts) or None."""
    # Reference candle moved back a minute (2026-07-27, mirrors the live
    # bot): it closes a full PLACE_LEAD_SECS+ before the open instead of
    # exactly at it, so the bracket is resting at OANDA before the bell
    # instead of racing the opening burst to get placed.
    ref = df_1m[df_1m.index == open_utc - timedelta(minutes=2)]
    if ref.empty:
        return None

    o_high = float(ref["high"].iloc[0])
    o_low  = float(ref["low"].iloc[0])
    raw_buy_price  = o_high + buffer
    raw_sell_price = o_low  - buffer

    # Orders are resting by open_utc - PLACE_LEAD_SECS (30s before the bell)
    # and both sides stay live from there through the whole entry window — no
    # wrong-side guard, no voiding a fill for landing before 9:30:00 (matches
    # the live bot as of 2026-08-01).
    live_from  = open_utc - timedelta(seconds=PLACE_LEAD_SECS)
    window_end = open_utc + timedelta(minutes=ORB_WINDOW_MINUTES)

    # Re-anchor to current price at placement time (2026-08-01), same as the
    # live bot: the reference candle is 30-90s stale by live_from, so a level
    # anchored purely to it can already be within `buffer` of wherever price
    # has drifted to — meaning ordinary pre-open wobble in the remaining
    # seconds before 9:30:00 could trigger it, not a real breakout. Approximate
    # "current price at live_from" as the last S5 close at/before that instant
    # (or the first bar's open if the window starts exactly there).
    pre_live = df_s5[df_s5.index <= live_from]
    if not pre_live.empty:
        mid_at_placement = float(pre_live.iloc[-1]["close"])
    else:
        first_bar = df_s5[df_s5.index >= live_from]
        mid_at_placement = float(first_bar.iloc[0]["open"]) if not first_bar.empty else None

    if mid_at_placement is not None:
        buy_price  = max(raw_buy_price,  mid_at_placement + buffer)
        sell_price = min(raw_sell_price, mid_at_placement - buffer)
    else:
        buy_price, sell_price = raw_buy_price, raw_sell_price

    window = df_s5[(df_s5.index >= live_from) & (df_s5.index < window_end)]
    if window.empty:
        return None

    for ts, bar in window.iterrows():
        o, h, l = bar["open"], bar["high"], bar["low"]
        buy_hit  = (allowed_direction != "SELL") and h >= buy_price
        sell_hit = (allowed_direction != "BUY")  and l <= sell_price
        if buy_hit and sell_hit:
            if abs(o - buy_price) <= abs(o - sell_price):
                return "BUY", buy_price, o_low, ts
            return "SELL", sell_price, o_high, ts
        if buy_hit:
            return "BUY", buy_price, o_low, ts
        if sell_hit:
            return "SELL", sell_price, o_high, ts
    return None


def _find_fill(df_1m: pd.DataFrame, open_utc: datetime,
               buffer: float, allowed_direction: str | None = None):
    """Returns (direction, entry, initial_sl, fill_ts) or None if no fill / no data.
    allowed_direction: see _find_fill_s5."""
    # Mirrors the live bot's reference candle (2026-07-27): the one before
    # the bell's own candle, not the one that closes exactly at the open.
    ref_time = open_utc - timedelta(minutes=2)
    ref = df_1m[df_1m.index == ref_time]
    if ref.empty:
        return None

    o_high = float(ref["high"].iloc[0])
    o_low  = float(ref["low"].iloc[0])
    buy_price  = o_high + buffer
    sell_price = o_low  - buffer

    window_end = open_utc + timedelta(minutes=ORB_WINDOW_MINUTES)
    window = df_1m[(df_1m.index >= open_utc) & (df_1m.index < window_end)]
    if window.empty:
        return None

    for ts, bar in window.iterrows():
        o, h, l = bar["open"], bar["high"], bar["low"]
        buy_hit  = (allowed_direction != "SELL") and h >= buy_price
        sell_hit = (allowed_direction != "BUY")  and l <= sell_price
        if buy_hit and sell_hit:
            # Bar data can't tell us which was touched first — assume
            # whichever stop sat closer to the bar's open was hit first.
            if abs(o - buy_price) <= abs(o - sell_price):
                return "BUY", buy_price, o_low, ts
            return "SELL", sell_price, o_high, ts
        if buy_hit:
            return "BUY", buy_price, o_low, ts
        if sell_hit:
            return "SELL", sell_price, o_high, ts
    return None


def _simulate_exit(df_after: pd.DataFrame, direction: str, entry: float, sl: float, risk: float,
                   fill_ts: datetime, checkpoint_pct: float = CHECKPOINT_PCT,
                   breakeven_pct: float = BREAKEVEN_PCT, pullback_frac: float = PULLBACK_FRAC):
    """Walk bars after fill (S5 where available, 1-min once S5 coverage runs
    out — see _run_symbol): breakeven + checkpoint/pullback trail, no TP.
    checkpoint_pct/breakeven_pct/pullback_frac default to the shared
    constants but are normally passed in per-symbol from tuned_params.
    Returns (pnl_r, exit_reason, minutes_held)."""
    current_sl      = sl
    peak            = entry
    checkpoints_hit = 0
    be_set          = False

    for ts, bar in df_after.iterrows():
        h, l, c = bar["high"], bar["low"], bar["close"]

        if direction == "BUY":
            if l <= current_sl:
                pts    = current_sl - entry
                reason = "breakeven" if (be_set and abs(current_sl - entry) < 1e-9) else \
                         ("checkpoint_stop" if checkpoints_hit > 0 else "stoploss")
                return pts / risk, reason, (ts - fill_ts).total_seconds() / 60
        else:
            if h >= current_sl:
                pts    = entry - current_sl
                reason = "breakeven" if (be_set and abs(current_sl - entry) < 1e-9) else \
                         ("checkpoint_stop" if checkpoints_hit > 0 else "stoploss")
                return pts / risk, reason, (ts - fill_ts).total_seconds() / 60

        peak = max(peak, h) if direction == "BUY" else min(peak, l)
        real_r = ((peak - entry) if direction == "BUY" else (entry - peak)) / risk

        if not be_set and real_r >= breakeven_pct:
            current_sl = entry
            be_set = True

        checkpoints_hit = max(checkpoints_hit, int(real_r / checkpoint_pct))

        if checkpoints_hit > 0:
            pullback_dist = _pullback_frac_for(checkpoints_hit, pullback_frac) * checkpoint_pct * risk
            gave_back = (peak - c) if direction == "BUY" else (c - peak)
            if gave_back >= pullback_dist:
                locked_r  = checkpoints_hit * checkpoint_pct
                candidate = entry + locked_r * risk if direction == "BUY" else entry - locked_r * risk
                better = (direction == "BUY" and candidate > current_sl) or \
                         (direction == "SELL" and candidate < current_sl)
                if better:
                    current_sl = candidate

    # Ran out of data before a stop-out — mark to the last known close.
    if len(df_after) == 0:
        return 0.0, "no_data", 0.0
    c   = df_after.iloc[-1]["close"]
    pts = (c - entry) if direction == "BUY" else (entry - c)
    held_min = (df_after.index[-1] - fill_ts).total_seconds() / 60
    return pts / risk, "data_end", held_min


def _run_symbol(symbol: str, df_1m: pd.DataFrame, df_s5: pd.DataFrame | None = None,
                buffer: float | None = None, checkpoint_pct: float | None = None,
                breakeven_pct: float | None = None, pullback_frac: float | None = None,
                charge_spread: bool = True, df_daily: pd.DataFrame | None = None,
                use_trend_filter: bool = True) -> list[OrbTrade]:
    """Any of buffer/checkpoint_pct/breakeven_pct/pullback_frac left as None
    defaults to that symbol's current live value (mt4/tuned_params.py) —
    pass explicit values to test a candidate without touching live state.

    df_daily + use_trend_filter (default on IF df_daily is passed — the live
    bot does not use this filter as of 2026-09-15, see mt4/scalp_trader.py):
    only take the breakout side agreeing with the prior day's bias (see
    _daily_bias). No df_daily, or no prior-day bias for a given date, falls
    back to both sides that day."""
    is_index = symbol in ("NAS100", "US30")
    fmt = (lambda v: f"{v:,.1f}") if is_index else (lambda v: f"{v:,.2f}")

    tp  = get_tuned_params(symbol)
    buf = tp["buffer"]         if buffer         is None else buffer
    chk = tp["checkpoint_pct"] if checkpoint_pct  is None else checkpoint_pct
    bep = tp["breakeven_pct"]  if breakeven_pct   is None else breakeven_pct
    pbk = tp["pullback_frac"]  if pullback_frac   is None else pullback_frac
    spread_cost = SPREAD_COST.get(symbol, 0.0) if charge_spread else 0.0

    bias_map = _daily_bias(df_daily) if (use_trend_filter and df_daily is not None and not df_daily.empty) else {}
    _ALLOWED = {"UP": "BUY", "DOWN": "SELL"}

    start_day = df_1m.index.min().date()
    end_day   = df_1m.index.max().date()

    trades: list[OrbTrade] = []
    d = start_day
    while d <= end_day:
        if d.weekday() < 5 and not _is_skip_day(d):
            open_utc = _ny_open_utc(d)
            allowed_direction = _ALLOWED.get(bias_map.get(d))
            if df_s5 is not None and not df_s5.empty:
                fill = _find_fill_s5(df_1m, df_s5, open_utc, buf, allowed_direction)
            else:
                fill = _find_fill(df_1m, open_utc, buf, allowed_direction)
            if fill is not None:
                direction, entry, sl, fill_ts = fill
                risk = abs(entry - sl)
                if risk > 0:
                    # S5 coverage only extends through the fetched entry
                    # window (open_utc + ORB_WINDOW_MINUTES) — walk on that
                    # finer resolution while it lasts (this is what actually
                    # sees a same-minute reversal after the fill), then
                    # continue on 1-min bars for the rest of the trade.
                    window_end = open_utc + timedelta(minutes=ORB_WINDOW_MINUTES)
                    if df_s5 is not None and not df_s5.empty:
                        s5_tail = df_s5[(df_s5.index > fill_ts) & (df_s5.index < window_end)]
                        s5_tail = s5_tail[["open", "high", "low", "close"]]
                    else:
                        s5_tail = pd.DataFrame(columns=["open", "high", "low", "close"])
                    onemin_tail = df_1m[df_1m.index >= window_end][["open", "high", "low", "close"]]
                    after = pd.concat([s5_tail, onemin_tail]).sort_index()
                    pnl_r, reason, minutes_held = _simulate_exit(
                        after, direction, entry, sl, risk, fill_ts,
                        checkpoint_pct=chk, breakeven_pct=bep, pullback_frac=pbk,
                    )
                    pnl_r -= spread_cost / risk   # round-trip spread, in R
                    exit_price = entry + pnl_r * risk if direction == "BUY" else entry - pnl_r * risk
                    trades.append(OrbTrade(
                        day=str(d), symbol=symbol, direction=direction, entry=entry, sl=sl,
                        exit_price=exit_price, pnl_r=pnl_r, exit_reason=reason,
                        minutes_held=minutes_held,
                    ))
        d += timedelta(days=1)

    return trades


def _report(trades: list[OrbTrade], initial: float, trading_days: int) -> None:
    if not trades:
        print("\nNo trades.")
        return

    total  = len(trades)
    wins   = sum(1 for t in trades if t.pnl_r > 0.01)
    be_    = sum(1 for t in trades if abs(t.pnl_r) <= 0.01)
    losses = total - wins - be_
    wr     = wins / total * 100

    gross_win  = sum(t.pnl_r for t in trades if t.pnl_r > 0.01)
    gross_loss = abs(sum(t.pnl_r for t in trades if t.pnl_r < -0.01))
    pf         = gross_win / gross_loss if gross_loss > 0 else float("inf")
    avg_win    = gross_win  / wins   if wins   > 0 else 0
    avg_loss   = gross_loss / losses if losses > 0 else 0
    net_r      = sum(t.pnl_r for t in trades)

    # Balance simulation — flat ORB_RISK_PCT per trade, sequential by fill time.
    ordered = sorted(trades, key=lambda t: t.day)
    balance = initial
    peak    = initial
    max_dd  = 0.0
    for t in ordered:
        balance += balance * ORB_RISK_PCT * t.pnl_r
        peak     = max(peak, balance)
        dd       = (peak - balance) / peak
        max_dd   = max(max_dd, dd)

    sym_stats: dict[str, dict] = {}
    for t in trades:
        s = sym_stats.setdefault(t.symbol, {"trades": 0, "wins": 0, "net_r": 0.0})
        s["trades"] += 1
        s["wins"]   += 1 if t.pnl_r > 0.01 else 0
        s["net_r"]  += t.pnl_r

    reason_counts: dict[str, int] = {}
    for t in trades:
        reason_counts[t.exit_reason] = reason_counts.get(t.exit_reason, 0) + 1

    fills_possible = trading_days * len(sym_stats)
    fill_rate = total / fills_possible * 100 if fills_possible else 0

    print(f"\n{'='*62}")
    print("  ORB Backtest Results")
    print(f"{'='*62}")
    print(f"  Trading days : {trading_days}")
    print(f"  Trades       : {total}  ({wins}W / {be_}BE / {losses}L)")
    print(f"  Fill rate    : {fill_rate:.1f}%  ({total} filled of {fills_possible} possible brackets)")
    print(f"  Win rate     : {wr:.1f}%")
    print(f"  PF           : {pf:.2f}   AvgW: +{avg_win:.2f}R   AvgL: -{avg_loss:.2f}R")
    print(f"  Net R        : {net_r:+.2f}R")
    print(f"  Balance      : £{initial:.0f} -> £{balance:.0f}  ({(balance-initial)/initial*100:+.1f}%)")
    print(f"  Max DD       : {max_dd*100:.1f}%")
    print(f"\n  Exit reasons:")
    for reason, cnt in sorted(reason_counts.items(), key=lambda x: -x[1]):
        print(f"    {reason:16s}  {cnt:4d}  ({cnt/total*100:.0f}%)")
    print(f"\n  Per-symbol:")
    for sym, s in sorted(sym_stats.items()):
        wr_s = s["wins"] / s["trades"] * 100
        print(f"    {sym:10s}  {s['trades']:4d} trades  WR {wr_s:.0f}%  {s['net_r']:+.2f}R")
    print(f"{'='*62}")


def _print_breakdown(trades: list[OrbTrade]) -> None:
    """Per-symbol × weekday performance — spots symbols carried by one day."""
    weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri"]
    print(f"\n{'='*62}")
    print("  Weekday breakdown (net R / trades / WR)")
    print(f"{'='*62}")
    symbols = sorted({t.symbol for t in trades})
    print(f"  {'':10s}" + "".join(f"{w:>16s}" for w in weekdays))
    for sym in symbols:
        cells = []
        for wd in range(5):
            sub = [t for t in trades if t.symbol == sym
                   and date.fromisoformat(t.day).weekday() == wd]
            if not sub:
                cells.append(f"{'—':>16s}")
                continue
            net  = sum(t.pnl_r for t in sub)
            wins = sum(1 for t in sub if t.pnl_r > 0.01)
            cells.append(f"{net:+7.1f}R {len(sub):3d} {wins/len(sub)*100:3.0f}%")
        print(f"  {sym:10s}" + "".join(cells))
    print(f"{'='*62}")


def main() -> None:
    import os

    parser = argparse.ArgumentParser(description="ORB strategy backtest")
    parser.add_argument("--days",  type=int, default=None)
    parser.add_argument("--start", type=str, default=None)
    parser.add_argument("--end",   type=str, default=None)
    parser.add_argument("--s5", action="store_true",
                        help="replay fills on 5-second candles (models placement latency, 30s-early resting brackets)")
    parser.add_argument("--raw", action="store_true",
                        help="skip the per-trade spread charge (optimistic mid-price fills)")
    parser.add_argument("--breakdown", action="store_true",
                        help="print per-symbol weekday breakdown")
    parser.add_argument("--trend-filter", action="store_true",
                        help="enable the prior-day trend/bias filter (default: off, matches live — "
                             "reverted 2026-09-15, see mt4/scalp_trader.py. Flag kept for re-testing the idea.)")
    args = parser.parse_args()

    api_key  = os.getenv("OANDA_API_KEY", "")
    env_flag = "live" if os.getenv("OANDA_PRACTICE", "true").lower() == "false" else "practice"
    if not api_key:
        print("ERROR: OANDA_API_KEY not set in .env")
        sys.exit(1)

    end_dt = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if args.end:
        end_dt = datetime.strptime(args.end, "%Y-%m-%d").replace(tzinfo=UTC)
    if args.start:
        start_dt = datetime.strptime(args.start, "%Y-%m-%d").replace(tzinfo=UTC)
    elif args.days:
        start_dt = end_dt - timedelta(days=args.days)
    else:
        start_dt = end_dt - timedelta(days=30)

    print(f"\nORB Backtest: {start_dt.date()} to {end_dt.date()}")
    print("Symbols:", ", ".join(s["symbol"] for s in SYMBOLS))

    print("\nFetching 1-min data...")
    cache_dir = Path(__file__).parent / "data" / "cache" / "backtest_range"
    cache_dir.mkdir(parents=True, exist_ok=True)
    sym_data: dict[str, pd.DataFrame] = {}
    for sym_cfg in SYMBOLS:
        sym = sym_cfg["symbol"]
        safe_sym = sym.replace("/", "")
        cache_file = cache_dir / f"{safe_sym}_1min_{start_dt.date()}_{end_dt.date()}.parquet"
        try:
            if cache_file.exists():
                df = pd.read_parquet(cache_file)
                print(f"  {sym}: {len(df):,} bars (cached)")
            else:
                df = fetch_historical_range("1min", start_dt, end_dt, sym, api_key, env_flag)
                df.to_parquet(cache_file)
                print(f"  {sym}: {len(df):,} bars")
            sym_data[sym] = df
        except Exception as e:
            print(f"  {sym}: FAILED — {e}")

    if not sym_data:
        print("No data. Check credentials.")
        sys.exit(1)

    s5_data: dict[str, pd.DataFrame] = {}
    if args.s5:
        print("\nFetching 5-second open-window data (one request per trading day)...")
        for sym_cfg in SYMBOLS:
            sym = sym_cfg["symbol"]
            if sym not in sym_data:
                continue
            s5_data[sym] = _build_s5_data(sym, start_dt, end_dt, api_key, env_flag, cache_dir)

    trading_days = sum(
        1 for d in pd.bdate_range(start_dt.date(), end_dt.date())
        if not _is_skip_day(d.date())
    )

    buffers = {s["symbol"]: _buffer_for(s["symbol"]) for s in SYMBOLS}
    use_trend_filter = args.trend_filter
    print(f"\nBuffers: {buffers}  |  spread charge: {'OFF' if args.raw else SPREAD_COST}"
          f"  |  NFP filter: {'ON' if ORB_SKIP_NFP else 'off'}"
          f"  |  trend filter: {'on' if use_trend_filter else 'OFF'}")

    daily_data: dict[str, pd.DataFrame] = {}
    if use_trend_filter:
        daily_start = start_dt - timedelta(days=7)  # margin so day 1 has a prior daily candle
        for sym_cfg in SYMBOLS:
            sym = sym_cfg["symbol"]
            if sym not in sym_data:
                continue
            try:
                daily_data[sym] = fetch_historical_range("1day", daily_start, end_dt, sym, api_key, env_flag)
            except Exception as e:
                print(f"  {sym}: daily-candle fetch FAILED — {e} (trend filter falls back to both sides)")

    all_trades: list[OrbTrade] = []
    for sym, df in sym_data.items():
        all_trades.extend(_run_symbol(
            sym, df, s5_data.get(sym), charge_spread=not args.raw,
            df_daily=daily_data.get(sym), use_trend_filter=use_trend_filter,
        ))

    _report(all_trades, INITIAL_BALANCE, trading_days)
    if args.breakdown:
        _print_breakdown(all_trades)


if __name__ == "__main__":
    main()
