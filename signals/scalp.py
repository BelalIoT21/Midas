"""
signals/scalp.py — Momentum candle scalp signal detector.

Entry logic (1-minute candles):
  1. Last closed candle is strong: body >= 55% of total range
  2. Body is meaningful: body >= 1.5x ATR(14)
  3. Volume confirms it: candle volume >= 1.2x the 20-candle average
     (filters out low-participation drift that just happens to look big)
  4. 5-minute trend agrees with the direction (last 3 candles trending same way)
  5. Entry fires immediately on the signal candle's own close — no waiting
     for a follow-through candle. Speed over whipsaw-filtering; fast
     breakeven + checkpoint trail in the trader absorb failed breakouts.
  6. SL at signal candle low (BUY) or high (SELL) + tick buffer

Fast path (scan_scalp_forming): checks the *currently-forming* candle
mid-bar, so a strong move doesn't have to wait for the minute to close
before triggering. Requires a higher body/ATR bar and a bigger volume
spike than the closed-candle path, since the bar isn't finished yet and
could still reverse — volume is what separates real intra-bar momentum
from a random half-formed wick.

No TP — exits are managed entirely by trailing SL in the trader.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

ATR_PERIOD        = 14
MIN_BODY_RATIO     = 0.55   # body must be >= 55% of total candle range
# Momentum entries now require a confirming follow-through candle (see
# scan_scalp below) instead of firing immediately on the momentum candle's
# own close — that was "entering too early" and whipsawing on failed
# breakouts. With confirmation gating, lower thresholds trade more volume
# without losing much quality: at 3% risk, 1.5x ATR gives 956 trades / 68.9%
# WR / 42.6% £500 DD / +459.6% return, vs 1.8x ATR's 705 trades / 70.6% WR /
# 39.2% DD / +403.7% — see scratchpad search4 + risk_sweep3 2026-07-03.
MIN_BODY_ATR       = 1.50   # body must be >= 1.5x ATR — only real momentum candles
VOLUME_LOOKBACK     = 20    # candles used to compute the average volume baseline
MIN_VOLUME_MULT     = 1.20  # closed-candle signal needs volume >= 1.2x average

# A single strong, high-volume candle can still fire in the middle of a flat
# range (a fakeout/whipsaw) — body/ATR and volume alone don't tell you whether
# the move is actually breaking anything or just chopping. Require the signal
# candle to close beyond the recent N-bar high/low so entries are real
# breakouts, not noise inside consolidation. 0 = filter disabled.
BREAKOUT_LOOKBACK   = 20

# Fast path (forming candle) — this is now the PRIMARY entry path. Entering
# on the closed candle means buying only after the move already finished —
# by then price has often already started retracing the same distance it
# just ran, so the "confirmed" signal enters right at the local top/bottom.
# Entering mid-bar, while the move is still happening, gets in during the
# push instead of after it. Thresholds match the closed-candle path (no
# longer stricter) since catching the move early is the whole point.
FORMING_BODY_ATR    = 1.50  # forming candle needs body >= 1.5x ATR, same bar as closed path
FORMING_VOLUME_MULT = 1.20  # ...and volume >= 1.2x average, same bar as closed path
FORMING_MIN_AGE_SECS = 10   # ignore only the first few seconds of a bar (too little data)

# Liquidity sweep reversal — a candle that wicks beyond a recent swing
# high/low (grabbing stops) then closes back inside it, followed by a
# confirming candle that continues in the reversal direction. This is a
# separate, slower entry path from the momentum scan above: it deliberately
# waits one extra candle after the sweep for confirmation before firing,
# instead of entering on the sweep candle itself (which is often a wick-heavy
# bar that would fail MIN_BODY_RATIO anyway).
SWEEP_LOOKBACK      = 20    # bars used to find the swing high/low being swept
SWEEP_MAX_AGE       = 3     # sweep candle must be within this many bars of the confirm candle

# SL sitting right at the signal candle's wick + a fixed tick gets clipped by
# ordinary noise on the very next tick. Widening it by a fraction of ATR
# gives real room without changing $ risk (position size scales down to
# compensate) — trades that would've been a random-noise stopout survive.
# 0 = disabled (tick-only buffer, original behavior).
SL_ATR_BUFFER_MULT  = 0.20

# UTC hours the bot is allowed to trade. With confirmation-gated entries
# (see scan_scalp), the session filter stopped paying for itself — it was
# mostly cutting volume that the confirmation gate already filtered safely
# on its own. Disabled (trade all hours). None = disabled.
SESSION_START_H = None
SESSION_END_H   = None

TICK = {
    "XAU/USD": 0.01,
    "NAS100":  0.25,
    "US30":    1.0,
    "BTC/USD": 1.0,
    "ETH/USD": 0.10,
    "GBP/USD": 0.00001,
    "EUR/USD": 0.00001,
}


@dataclass
class ScalpSignal:
    symbol:      str
    direction:   str            # "BUY" or "SELL"
    entry:       float          # market price at signal time
    sl:          float          # initial stop-loss
    atr:         float          # ATR at signal time (used for trail sizing)
    signal_time: pd.Timestamp


def _in_session(ts: pd.Timestamp) -> bool:
    if SESSION_START_H is None:
        return True
    hour = ts.hour
    if SESSION_START_H <= SESSION_END_H:
        return SESSION_START_H <= hour < SESSION_END_H
    return hour >= SESSION_START_H or hour < SESSION_END_H  # wraps past midnight


def _atr(df: pd.DataFrame, period: int = ATR_PERIOD) -> float:
    high       = df["high"]
    low        = df["low"]
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low  - prev_close).abs(),
    ], axis=1).max(axis=1)
    return float(tr.tail(period).mean())


def _5m_trend(df_5m: pd.DataFrame) -> str | None:
    """Return 'BUY', 'SELL', or None from the last 3 closed 5-min candles."""
    if df_5m is None or len(df_5m) < 3:
        return None
    last3 = df_5m.iloc[-3:]   # fetch_candles() already excludes the forming bar
    closes = last3["close"].tolist()
    if closes[-1] > closes[0]:
        return "BUY"
    if closes[-1] < closes[0]:
        return "SELL"
    return None


def _avg_volume(df: pd.DataFrame, exclude_last: bool, lookback: int = VOLUME_LOOKBACK) -> float:
    """Average volume over the lookback window, excluding the candle being evaluated."""
    window = df.iloc[:-1] if exclude_last else df
    if len(window) == 0:
        return 0.0
    return float(window["volume"].tail(lookback).mean())


def scan_scalp(
    df_1m:  pd.DataFrame,
    df_5m:  pd.DataFrame | None,
    symbol: str,
) -> ScalpSignal | None:
    """
    Scan 1-minute candles for a strong momentum scalp setup.
    df_1m  — 1-minute candles (UTC-indexed), needs at least ATR_PERIOD + 3 rows.
             fetch_candles() only returns CLOSED candles, so iloc[-1] is the
             most recently closed bar — that's the signal candle.
    df_5m  — 5-minute candles for trend filter (optional but recommended)
    symbol — e.g. "XAU/USD"
    Returns ScalpSignal or None.
    """
    if len(df_1m) < ATR_PERIOD + 4:
        return None
    if not _in_session(df_1m.index[-1]):
        return None

    tick = TICK.get(symbol, 0.01)
    atr  = _atr(df_1m)
    if atr <= 0:
        return None

    # Setup candle = the momentum candle itself. Fires immediately on its
    # own close — no follow-through candle required — to minimize entry
    # latency. Fast breakeven + checkpoint trail in the trader are what
    # keep a failed breakout cheap instead of a full stop-loss.
    sig = df_1m.iloc[-1]
    body = sig["close"] - sig["open"]
    rng  = sig["high"]  - sig["low"]

    if rng <= 0 or abs(body) == 0:
        return None

    body_ratio = abs(body) / rng
    body_size  = abs(body)

    # Candle must be strong (mostly body, not wicks)
    if body_ratio < MIN_BODY_RATIO:
        return None

    # Candle must be meaningful in size (not a tiny pip move)
    if body_size < atr * MIN_BODY_ATR:
        return None

    # Volume must confirm the move — filters out drift that just looks big
    avg_vol = df_1m["volume"].iloc[-(VOLUME_LOOKBACK + 1):-1].mean()
    if avg_vol > 0 and sig["volume"] < avg_vol * MIN_VOLUME_MULT:
        return None

    direction = "BUY" if body > 0 else "SELL"

    # 5-minute trend filter — direction must match or trend must be unclear
    trend_5m = _5m_trend(df_5m)
    if trend_5m is not None and trend_5m != direction:
        return None   # higher TF disagrees — skip

    # Breakout filter — the setup candle must actually clear the recent
    # range, not just be a strong candle in the middle of one.
    if BREAKOUT_LOOKBACK > 0 and len(df_1m) > BREAKOUT_LOOKBACK + 1:
        window = df_1m.iloc[-(BREAKOUT_LOOKBACK + 1):-1]
        if direction == "BUY" and sig["close"] <= window["high"].max():
            return None
        if direction == "SELL" and sig["close"] >= window["low"].min():
            return None

    sl_buffer = max(tick, atr * SL_ATR_BUFFER_MULT)
    if direction == "BUY":
        sl = sig["low"] - sl_buffer
    else:
        sl = sig["high"] + sl_buffer

    return ScalpSignal(
        symbol      = symbol,
        direction   = direction,
        entry       = sig["close"],
        sl          = sl,
        atr         = atr,
        signal_time = df_1m.index[-1],
    )


def scan_sweep_reversal(
    df_1m:  pd.DataFrame,
    df_5m:  pd.DataFrame | None,
    symbol: str,
) -> ScalpSignal | None:
    """
    Look for a liquidity sweep followed by a confirming candle:
      1. Within the last SWEEP_MAX_AGE closed candles, one candle ("sweep")
         wicks beyond the prior SWEEP_LOOKBACK-bar swing high/low, then
         closes back inside it (stop-hunt + rejection).
      2. The most recently closed candle ("confirm") closes beyond the
         sweep candle's own extreme, in the reversal direction, and is
         itself a green/red candle agreeing with that direction.
      3. Volume on the confirm candle backs the move.
    SL sits just past the sweep candle's wick — the level that was already
    proven to reject price once.
    """
    if len(df_1m) < ATR_PERIOD + SWEEP_LOOKBACK + SWEEP_MAX_AGE + 2:
        return None
    if not _in_session(df_1m.index[-1]):
        return None

    tick = TICK.get(symbol, 0.01)
    atr  = _atr(df_1m)
    if atr <= 0:
        return None

    confirm = df_1m.iloc[-1]
    avg_vol = _avg_volume(df_1m, exclude_last=True)

    for age in range(1, SWEEP_MAX_AGE + 1):
        sweep_pos = -1 - age
        window = df_1m.iloc[sweep_pos - SWEEP_LOOKBACK: sweep_pos]
        if len(window) < SWEEP_LOOKBACK:
            continue
        sweep = df_1m.iloc[sweep_pos]
        swing_low  = window["low"].min()
        swing_high = window["high"].max()

        direction = None
        sl = None
        sl_buffer = max(tick, atr * SL_ATR_BUFFER_MULT)

        # Bullish sweep: wick below the swing low, closes back above it,
        # then confirm candle closes above the sweep candle's high.
        if (sweep["low"] < swing_low and sweep["close"] > swing_low
                and confirm["close"] > sweep["high"]
                and confirm["close"] > confirm["open"]):
            direction = "BUY"
            sl = sweep["low"] - sl_buffer

        # Bearish sweep: wick above the swing high, closes back below it,
        # then confirm candle closes below the sweep candle's low.
        elif (sweep["high"] > swing_high and sweep["close"] < swing_high
                and confirm["close"] < sweep["low"]
                and confirm["close"] < confirm["open"]):
            direction = "SELL"
            sl = sweep["high"] + sl_buffer

        if direction is None:
            continue

        if avg_vol > 0 and confirm["volume"] < avg_vol * MIN_VOLUME_MULT:
            continue

        trend_5m = _5m_trend(df_5m)
        if trend_5m is not None and trend_5m != direction:
            continue

        return ScalpSignal(
            symbol      = symbol,
            direction   = direction,
            entry       = confirm["close"],
            sl          = sl,
            atr         = atr,
            signal_time = df_1m.index[-1],
        )

    return None


def scan_scalp_forming(
    df_1m:   pd.DataFrame,
    forming: dict,
    df_5m:   pd.DataFrame | None,
    symbol:  str,
    bar_age_secs: float,
) -> ScalpSignal | None:
    """
    Fast path: check the currently-forming 1-min candle mid-bar so a strong
    move doesn't have to wait for the minute to close.
    df_1m    — CLOSED 1-min candles, used for ATR + volume baseline only
    forming  — dict from fetch_forming_candle() for the in-progress bar
    bar_age_secs — how far into the current minute we are (skip if too early)
    Returns ScalpSignal or None.
    """
    if bar_age_secs < FORMING_MIN_AGE_SECS:
        return None
    if len(df_1m) < ATR_PERIOD + 1:
        return None
    if not _in_session(pd.Timestamp.now(tz="UTC")):
        return None

    tick = TICK.get(symbol, 0.01)
    atr  = _atr(df_1m)
    if atr <= 0:
        return None

    body = forming["close"] - forming["open"]
    rng  = forming["high"]  - forming["low"]
    if rng <= 0 or abs(body) == 0:
        return None

    body_ratio = abs(body) / rng
    body_size  = abs(body)

    if body_ratio < MIN_BODY_RATIO:
        return None
    if body_size < atr * FORMING_BODY_ATR:
        return None

    # Stricter volume bar — a half-formed candle needs to already show real
    # participation, not just an early wick, to be trusted before it closes.
    avg_vol = _avg_volume(df_1m, exclude_last=False)
    if avg_vol <= 0 or forming["volume"] < avg_vol * FORMING_VOLUME_MULT:
        return None

    direction = "BUY" if body > 0 else "SELL"

    trend_5m = _5m_trend(df_5m)
    if trend_5m is not None and trend_5m != direction:
        return None

    if BREAKOUT_LOOKBACK > 0 and len(df_1m) > BREAKOUT_LOOKBACK:
        window = df_1m.iloc[-BREAKOUT_LOOKBACK:]
        if direction == "BUY" and forming["close"] <= window["high"].max():
            return None
        if direction == "SELL" and forming["close"] >= window["low"].min():
            return None

    sl_buffer = max(tick, atr * SL_ATR_BUFFER_MULT)
    if direction == "BUY":
        sl = forming["low"] - sl_buffer
    else:
        sl = forming["high"] + sl_buffer

    return ScalpSignal(
        symbol      = symbol,
        direction   = direction,
        entry       = forming["close"],
        sl          = sl,
        atr         = atr,
        signal_time = pd.Timestamp.now(tz="UTC"),
    )
