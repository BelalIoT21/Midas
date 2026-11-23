"""
claude_ai/market.py — compact chart snapshots from OANDA for Claude to read.

Claude gets numbers, not pictures: the last few bars on 15m / 1H / 4H, plus
ATR, EMAs, RSI and the recent range, so every level it proposes is anchored
to real prices.
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def _rsi(close: pd.Series, n: int = 14) -> float:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    v = 100 - 100 / (1 + rs.iloc[-1])
    return float(v) if np.isfinite(v) else 50.0


def atr(df: pd.DataFrame, n: int = 14) -> float:
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return float(tr.tail(n).mean())


def _fmt(x: float) -> str:
    return f"{x:.5g}" if abs(x) < 1000 else f"{x:.1f}"


def summarize(df: pd.DataFrame, label: str, show_bars: int) -> str:
    c = df["close"]
    lines = [
        f"[{label}] last={_fmt(c.iloc[-1])} ATR14={_fmt(atr(df))} RSI14={_rsi(c):.0f} "
        f"EMA20={_fmt(c.ewm(span=20).mean().iloc[-1])} EMA50={_fmt(c.ewm(span=50).mean().iloc[-1])} "
        f"20-bar high={_fmt(df['high'].tail(20).max())} low={_fmt(df['low'].tail(20).min())}",
        "time(UTC) open high low close",
    ]
    for ts, r in df.tail(show_bars).iterrows():
        lines.append(f"{ts:%m-%d %H:%M} {_fmt(r.open)} {_fmt(r.high)} {_fmt(r.low)} {_fmt(r.close)}")
    return "\n".join(lines)


def snapshot(instrument: str, api_key: str, env: str) -> dict | None:
    """{"instrument", "price", "atr_h1", "text"} or None if OANDA has no data."""
    from data.oanda_candles import fetch_candles
    try:
        m15 = fetch_candles("15min", 120, instrument, api_key, env)
        h1 = fetch_candles("1h", 120, instrument, api_key, env)
        h4 = fetch_candles("4h", 90, instrument, api_key, env)
    except Exception as exc:
        logger.warning(f"[claude] no candles for {instrument}: {exc!r}")
        return None
    text = "\n".join([
        f"=== {instrument} ===",
        summarize(h4, "4H", 8),
        summarize(h1, "1H", 12),
        summarize(m15, "15m", 12),
    ])
    return {"instrument": instrument, "price": float(m15["close"].iloc[-1]),
            "atr_h1": atr(h1), "text": text, "why": hot_reasons(h1, m15)}


def hot_reasons(h1: pd.DataFrame, m15: pd.DataFrame) -> list[str]:
    """Free Python pre-screen: is anything happening that's worth paying Claude to read?"""
    a = atr(h1)
    prior = h1.iloc[-21:-1]
    hi, lo = float(prior["high"].max()), float(prior["low"].min())
    c1, c15 = float(h1["close"].iloc[-1]), float(m15["close"].iloc[-1])
    rsi = _rsi(h1["close"])
    why = []
    if c1 > hi or c15 > hi:
        why.append("closed above 20-bar 1H high")
    elif c1 < lo or c15 < lo:
        why.append("closed below 20-bar 1H low")
    elif hi - c15 <= 0.3 * a:
        why.append("pressing the 1H range high")
    elif c15 - lo <= 0.3 * a:
        why.append("pressing the 1H range low")
    if rsi >= 70 or rsi <= 30:
        why.append(f"1H RSI {rsi:.0f}")
    return why
