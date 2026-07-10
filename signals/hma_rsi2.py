"""
signals/hma_rsi2.py — HMA(50) + RSI(2) Intraday Trend-Continuity Strategy

Logic:
  LONG : Price > HMA50 AND HMA50 sloping up AND RSI-2 < 10 (deep pullback)
  SHORT: Price < HMA50 AND HMA50 sloping down AND RSI-2 > 90 (deep rally into trend)

Entry: close of the triggering candle
SL:    2 points/pips below lowest low of last 3 candles
TP:    1:1 RR (same distance as SL from entry)

Asset windows (UTC):
  NAS100 : 13:35–16:00   (skip first 5m for spread)
  US30   : 13:35–17:00
  XAU/USD: 07:00–10:00 OR 13:00–16:00
  BTC/USD: 00:00–24:00 (24/7, skip weekend gaps)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd

HMA_PERIOD = 50
RSI_PERIOD = 2
RSI_LONG   = 10   # buy trigger: RSI-2 dips below this
RSI_SHORT  = 90   # sell trigger: RSI-2 spikes above this

# 2-point/pip SL buffer added beyond the 3-candle low/high
SL_BUFFER: dict[str, float] = {
    "NAS100":  2.0,
    "US30":    2.0,
    "XAU/USD": 0.20,
    "BTC/USD": 0.0,   # uses pct-based SL below
}
BTC_SL_PCT = 0.01   # 1% stop for BTC

# Trading windows — list of (start_hour_utc, end_hour_utc) inclusive
WINDOWS: dict[str, list[tuple[int, int]]] = {
    "NAS100":  [(13, 16)],
    "US30":    [(13, 17)],
    "XAU/USD": [(7,  10), (13, 16)],
    "BTC/USD": [(0,  23)],
}

# Entry start (skip first N minutes of session for spread normalisation)
ENTRY_START_MINUTE: dict[str, int] = {
    "NAS100":  35,   # 13:35 UTC
    "US30":    35,   # 13:35 UTC
    "XAU/USD": 0,
    "BTC/USD": 0,
}


@dataclass
class HMARSISignal:
    symbol:     str
    direction:  Literal["BULL", "BEAR"]
    entry:      float
    sl:         float
    tp:         float
    entry_time: pd.Timestamp
    rsi_val:    float
    hma_val:    float


# ── Indicator maths ───────────────────────────────────────────────────────────

def _wma(series: pd.Series, period: int) -> pd.Series:
    weights = np.arange(1, period + 1, dtype=float)
    total   = weights.sum()
    return series.rolling(period).apply(
        lambda x: float(np.dot(x, weights)) / total, raw=True
    )


def hma(close: pd.Series, period: int = HMA_PERIOD) -> pd.Series:
    """Hull Moving Average: WMA(2*WMA(n/2) − WMA(n), sqrt(n))."""
    half   = period // 2
    sqrtn  = int(np.sqrt(period))
    inner  = 2.0 * _wma(close, half) - _wma(close, period)
    return _wma(inner, sqrtn)


def rsi(close: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    """Wilder-smoothed RSI."""
    delta    = close.diff()
    gain     = delta.clip(lower=0.0)
    loss     = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(com=period - 1, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, min_periods=period).mean()
    rs       = avg_gain / avg_loss.replace(0.0, np.nan)
    return 100.0 - 100.0 / (1.0 + rs)


# ── Signal scanner ────────────────────────────────────────────────────────────

def _in_window(ts: pd.Timestamp, symbol: str) -> bool:
    windows = WINDOWS.get(symbol, [(0, 23)])
    start_minute = ENTRY_START_MINUTE.get(symbol, 0)
    for (wstart, wend) in windows:
        if ts.hour == wstart and ts.minute < start_minute:
            continue
        if wstart <= ts.hour <= wend:
            return True
    return False


def scan_hma_rsi2(df: pd.DataFrame, symbol: str) -> list[HMARSISignal]:
    """
    Scan an entire 5-min DataFrame for HMA+RSI-2 signals within trading windows.
    Entry is the CLOSE of the triggering candle.
    """
    close  = df["close"]
    hma_   = hma(close, HMA_PERIOD)
    rsi_   = rsi(close, RSI_PERIOD)
    buf    = SL_BUFFER.get(symbol, 2.0)
    signals: list[HMARSISignal] = []

    for i in range(HMA_PERIOD + 5, len(df)):
        ts = df.index[i]
        if not _in_window(ts, symbol):
            continue

        h_cur = hma_.iloc[i]
        h_prv = hma_.iloc[i - 1]
        r_cur = rsi_.iloc[i]
        price = close.iloc[i]

        if pd.isna(h_cur) or pd.isna(h_prv) or pd.isna(r_cur):
            continue

        hma_up = h_cur > h_prv
        hma_dn = h_cur < h_prv

        # LONG: price above HMA, HMA rising, RSI-2 < 10
        if price > h_cur and hma_up and r_cur < RSI_LONG:
            low3 = df["low"].iloc[max(0, i - 2): i + 1].min()
            sl   = low3 - buf if buf > 0 else price * (1.0 - BTC_SL_PCT)
            risk = price - sl
            if risk <= 0:
                continue
            tp = price + risk
            signals.append(HMARSISignal(symbol, "BULL", price, sl, tp, ts, r_cur, h_cur))

        # SHORT: price below HMA, HMA falling, RSI-2 > 90
        elif price < h_cur and hma_dn and r_cur > RSI_SHORT:
            high3 = df["high"].iloc[max(0, i - 2): i + 1].max()
            sl    = high3 + buf if buf > 0 else price * (1.0 + BTC_SL_PCT)
            risk  = sl - price
            if risk <= 0:
                continue
            tp = price - risk
            signals.append(HMARSISignal(symbol, "BEAR", price, sl, tp, ts, r_cur, h_cur))

    return signals
