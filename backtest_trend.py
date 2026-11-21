"""
backtest_trend.py — trend-following vs buy-and-hold on Midas's cached markets.

Strategies (daily bars built from 15m cache, one decision per day at the close,
traded at the NEXT day's return — no lookahead):
  • TSMOM-L    : time-series momentum. Long if the last L-day return > 0, short if < 0.
  • DONCHIAN   : Turtle-style breakout. Long on a close above the N-day high, short on a
                 close below the N-day low, exit on the opposite M-day extreme.
  • MA 50/200  : long when 50-day MA > 200-day MA, short when below.
  • BUY&HOLD   : benchmark.
Every strategy is volatility-targeted (each market sized to ~10% annual vol from
its own last 30 days) and equal-weighted across markets, with per-trade costs.
Financing / swap costs are NOT modelled.

  python backtest_trend.py                  # uses data/cache/*_15min.parquet
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

CACHE = Path(__file__).parent / "data" / "cache"
MARKETS = ["EURUSD", "GBPUSD", "XAUUSD", "NAS100", "US30", "BTCUSD", "ETHUSD"]
COST_BPS = {"EURUSD": 1.0, "GBPUSD": 1.5, "XAUUSD": 2.0, "NAS100": 1.5, "US30": 1.5,
            "BTCUSD": 10.0, "ETHUSD": 12.0}          # per unit of turnover, one way
TARGET_VOL = 0.10
VOL_WIN = 30


def daily(sym: str) -> pd.Series:
    df = pd.read_parquet(CACHE / f"{sym}_15min.parquet")
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    c = df["close"].resample("1D").last().dropna()
    if not sym.endswith(("BTCUSD", "ETHUSD")):
        c = c[c.index.dayofweek < 5]
    # Some caches splice two feeds at different price scales (NAS100: ~$450 ETF
    # proxy, then the ~30,000 index). Keep the longest segment between jumps >30%.
    breaks = list(np.nonzero(c.pct_change().abs().to_numpy() > 0.30)[0])
    if breaks:
        edges = [0] + breaks + [len(c)]
        a, b = max(zip(edges[:-1], edges[1:]), key=lambda ab: ab[1] - ab[0])
        c = c.iloc[a:b]
    return c


def sig_tsmom(c: pd.Series, L: int) -> pd.Series:
    return np.sign(c.pct_change(L))


def sig_donchian(c: pd.Series, n: int = 55, m: int = 20) -> pd.Series:
    hi_n, lo_n = c.rolling(n).max().shift(1), c.rolling(n).min().shift(1)
    hi_m, lo_m = c.rolling(m).max().shift(1), c.rolling(m).min().shift(1)
    pos, out = 0, []
    for px, hn, ln, hm, lm in zip(c, hi_n, lo_n, hi_m, lo_m):
        if np.isnan(hn):
            out.append(np.nan); continue
        if pos == 0:
            pos = 1 if px > hn else (-1 if px < ln else 0)
        elif pos == 1 and px < lm:
            pos = -1 if px < ln else 0
        elif pos == -1 and px > hm:
            pos = 1 if px > hn else 0
        out.append(pos)
    return pd.Series(out, index=c.index, dtype=float)


def sig_ma(c: pd.Series, f: int = 50, s: int = 200) -> pd.Series:
    sl = c.rolling(s).mean()
    return np.sign(c.rolling(f).mean() - sl).where(sl.notna())


def sig_hold(c: pd.Series) -> pd.Series:
    return pd.Series(1.0, index=c.index)


def run_market(sym: str, c: pd.Series, signal: pd.Series, ann: int) -> pd.Series:
    r = c.pct_change()
    vol = r.rolling(VOL_WIN).std() * np.sqrt(ann)
    w = (signal * (TARGET_VOL / vol)).clip(-3, 3)           # vol-targeted weight
    w = w.shift(1)                                            # decide today, earn tomorrow
    cost = w.diff().abs() * COST_BPS[sym] / 1e4
    return (w * r - cost).dropna()


def stats(r: pd.Series, ann: int = 252) -> dict:
    if r.empty or r.std() == 0:
        return {"ret": 0, "vol": 0, "sharpe": 0, "maxdd": 0, "days": 0}
    eq = (1 + r).cumprod()
    yrs = len(r) / ann
    cagr = eq.iloc[-1] ** (1 / yrs) - 1
    return {"ret": cagr * 100, "vol": r.std() * np.sqrt(ann) * 100,
            "sharpe": r.mean() / r.std() * np.sqrt(ann),
            "maxdd": (1 - eq / eq.cummax()).max() * 100, "days": len(r)}


def main():
    closes = {m: daily(m) for m in MARKETS if (CACHE / f"{m}_15min.parquet").exists()}
    strategies = {
        "TSMOM 20d": lambda c: sig_tsmom(c, 20),
        "TSMOM 60d": lambda c: sig_tsmom(c, 60),
        "TSMOM 120d": lambda c: sig_tsmom(c, 120),
        "Donchian 55/20": lambda c: sig_donchian(c, 55, 20),
        "Donchian 20/10": lambda c: sig_donchian(c, 20, 10),
        "MA 50/200": lambda c: sig_ma(c, 50, 200),
        "Buy & hold": sig_hold,
    }
    start = max(c.index[0] for c in closes.values()) + pd.Timedelta(days=300)   # common test window
    print(f"Common test window: {start.date()} → {min(c.index[-1] for c in closes.values()).date()}"
          f"  (first ~300 days used to warm up lookbacks)\n")
    rows, per = [], {}
    for name, fn in strategies.items():
        rets = {}
        for m, c in closes.items():
            ann = 365 if m in ("BTCUSD", "ETHUSD") else 252
            r = run_market(m, c, fn(c), ann)
            r.index = r.index.normalize()
            rets[m] = r[r.index >= start]
            per[(name, m)] = stats(rets[m], ann)
        port = pd.DataFrame(rets).fillna(0).mean(axis=1)
        port = port[port.index.dayofweek < 5]
        s = stats(port); s["name"] = name; rows.append(s)

    print(f"{'Portfolio (7 markets)':<18} {'CAGR':>7} {'Vol':>6} {'Sharpe':>7} {'MaxDD':>7}")
    for s in rows:
        print(f"{s['name']:<18} {s['ret']:+6.1f}% {s['vol']:5.1f}% {s['sharpe']:7.2f} {s['maxdd']:6.1f}%")
    print("\nSharpe by market:")
    print(f"{'':<18}" + "".join(f"{m:>8}" for m in closes))
    for name in strategies:
        print(f"{name:<18}" + "".join(f"{per[(name, m)]['sharpe']:8.2f}" for m in closes))


if __name__ == "__main__":
    main()
