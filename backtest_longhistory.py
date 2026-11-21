"""
backtest_longhistory.py — 50+ years of trend following vs buy-and-hold.

Free public data (github.com/datasets): Fed H.10 daily FX since 1971, Shiller
S&P 500 + US 10y yield monthly since 1871, gold monthly, WTI oil daily since
1986, Henry Hub gas daily since 1997. Monthly rebalancing, standard textbook
parameters (no tuning), each market vol-targeted to 10%/yr, equal weight,
5 bps cost per unit of turnover. Returns are price/excess returns: no interest
on cash, no FX carry, S&P dividends excluded except in "B&H incl. divs".

  python backtest_longhistory.py            # downloads into data/cache/longhist/
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import requests

RAW = "https://raw.githubusercontent.com/datasets"
FILES = {
    "fx":   f"{RAW}/exchange-rates/main/data/daily.csv",
    "spx":  f"{RAW}/s-and-p-500/main/data/data.csv",
    "gold": f"{RAW}/gold-prices/main/data/monthly.csv",
    "wti":  f"{RAW}/oil-prices/main/data/wti-daily.csv",
    "gas":  f"{RAW}/natural-gas/main/data/daily.csv",
}
DIR = Path(__file__).parent / "data" / "cache" / "longhist"
START = "1972-01"
COST_BPS = 5.0
TARGET_VOL = 0.10


def _get(name: str) -> pd.DataFrame:
    DIR.mkdir(parents=True, exist_ok=True)
    f = DIR / f"{name}.csv"
    if not f.exists():
        r = requests.get(FILES[name], timeout=60); r.raise_for_status()
        f.write_bytes(r.content)
    return pd.read_csv(f)


def monthly_returns() -> pd.DataFrame:
    out = {}
    fx = _get("fx")
    fx["Date"] = pd.to_datetime(fx["Date"])
    p = fx.pivot_table(index="Date", columns="Country", values="Exchange rate")
    for ctry, name in [("Euro", "EUR"), ("United Kingdom", "GBP"), ("Japan", "JPY"),
                       ("Australia", "AUD"), ("Canada", "CAD"), ("Switzerland", "CHF"),
                       ("New Zealand", "NZD")]:
        s = p[ctry].dropna().resample("ME").last()
        out[name] = (1 / s).pct_change()            # long the currency vs USD
    spx = _get("spx"); spx["Date"] = pd.to_datetime(spx["Date"])
    spx = spx.set_index("Date").resample("ME").last()
    out["SPX"] = spx["SP500"].pct_change()
    y = spx["Long Interest Rate"] / 100            # 10y Treasury, ~8y duration
    out["UST10"] = y.shift(1) / 12 - 8 * y.diff()
    g = _get("gold"); g["Date"] = pd.to_datetime(g["Date"])
    out["GOLD"] = g.set_index("Date")["Price"].resample("ME").last().pct_change()
    for k in ("wti", "gas"):
        d = _get(k); d["Date"] = pd.to_datetime(d["Date"])
        out[k.upper()] = d.set_index("Date")["Price"].resample("ME").last().pct_change()
    df = pd.DataFrame(out)
    df = df[df.index >= START]
    df = df.mask(df.abs() > 0.6)                    # drop the odd bad print (e.g. negative oil 2020)
    spx_div = (spx["Dividend"] / 12 / spx["SP500"].shift(1)).reindex(df.index)
    return df, spx_div


def strategy_weights(r: pd.DataFrame, kind: str) -> pd.DataFrame:
    px = (1 + r.fillna(0)).cumprod().where(r.notna())
    if kind.startswith("TSMOM"):
        L = int(kind.split()[1].rstrip("m"))
        sig = np.sign(px / px.shift(L) - 1)
    elif kind == "MA 10m":
        sig = np.sign(px - px.rolling(10).mean())
    elif kind == "Long-only trend":
        sig = (px / px.shift(12) - 1 > 0).astype(float).where(px.shift(12).notna())
    else:                                            # buy & hold
        sig = r.notna().astype(float).where(r.notna())
    vol = r.rolling(36, min_periods=12).std() * np.sqrt(12)
    return (sig * TARGET_VOL / vol).clip(-4, 4)


def portfolio(r: pd.DataFrame, w: pd.DataFrame) -> pd.Series:
    w = w.shift(1)                                   # decide at month end, earn next month
    pnl = (w * r).sub(w.diff().abs() * COST_BPS / 1e4)
    n = w.notna().sum(axis=1).replace(0, np.nan)
    port = pnl.sum(axis=1, min_count=1) / n
    return port.dropna()


def stats(p: pd.Series) -> dict:
    p = p * (TARGET_VOL / (p.std() * np.sqrt(12)))   # scale to 10% vol so CAGR is comparable
    eq = (1 + p).cumprod()
    return {
        "sharpe": p.mean() / p.std() * np.sqrt(12),
        "cagr": (eq.iloc[-1] ** (12 / len(p)) - 1) * 100,
        "maxdd": (1 - eq / eq.cummax()).max() * 100,
        "win_m": (p > 0).mean() * 100,
        "worst_yr": p.groupby(p.index.year).apply(lambda x: (1 + x).prod() - 1).min() * 100,
    }


def main():
    r, spx_div = monthly_returns()
    kinds = ["TSMOM 12m", "TSMOM 6m", "TSMOM 3m", "MA 10m", "Long-only trend", "Buy & hold"]
    ports = {k: portfolio(r, strategy_weights(r, k)) for k in kinds}
    print(f"Markets: {', '.join(r.columns)}   {r.index[0]:%Y-%m} → {r.index[-1]:%Y-%m}\n")
    print(f"{'Strategy (all scaled to 10% vol)':<34}{'Sharpe':>7}{'CAGR':>8}{'MaxDD':>8}{'Up months':>11}{'Worst yr':>10}")
    for k, p in ports.items():
        s = stats(p)
        print(f"{k:<34}{s['sharpe']:7.2f}{s['cagr']:+7.1f}%{s['maxdd']:7.1f}%{s['win_m']:10.0f}%{s['worst_yr']:+9.1f}%")
    spx_tr = (r["SPX"] + spx_div).dropna()
    s = stats(spx_tr)
    print(f"{'S&P 500 alone, incl. dividends':<34}{s['sharpe']:7.2f}{s['cagr']:+7.1f}%{s['maxdd']:7.1f}%{s['win_m']:10.0f}%{s['worst_yr']:+9.1f}%")

    print("\nSharpe by decade:")
    cols = ["TSMOM 12m", "TSMOM 3m", "MA 10m", "Buy & hold"]
    print(f"{'':<8}" + "".join(f"{c:>12}" for c in cols) + f"{'S&P TR':>10}")
    for dec in range(1970, 2030, 10):
        row = []
        for c in cols:
            p = ports[c]; p = p[(p.index.year >= dec) & (p.index.year < dec + 10)]
            row.append(p.mean() / p.std() * np.sqrt(12) if len(p) > 12 else np.nan)
        q = spx_tr[(spx_tr.index.year >= dec) & (spx_tr.index.year < dec + 10)]
        print(f"{dec}s  " + "".join(f"{v:12.2f}" for v in row) + f"{q.mean() / q.std() * np.sqrt(12):10.2f}")

    print("\nCrisis years (calendar return at 10% vol):")
    for yr in (1974, 1987, 2000, 2001, 2002, 2008, 2020, 2022):
        line = f"{yr}   "
        for c in ["TSMOM 12m", "Buy & hold"]:
            p = ports[c] * (TARGET_VOL / (ports[c].std() * np.sqrt(12)))
            line += f"{c}: {((1 + p[p.index.year == yr]).prod() - 1) * 100:+6.1f}%   "
        q = spx_tr[spx_tr.index.year == yr]
        line += f"S&P: {((1 + q).prod() - 1) * 100:+6.1f}%"
        print(line)

    print("\nSharpe by market, TSMOM 12m vs buy & hold:")
    for m in r.columns:
        out = []
        for k in ("TSMOM 12m", "Buy & hold"):
            w = strategy_weights(r[[m]], k).shift(1)
            p = (w[m] * r[m]).dropna()
            out.append(p.mean() / p.std() * np.sqrt(12))
        print(f"  {m:<6} {out[0]:6.2f}   {out[1]:6.2f}")


if __name__ == "__main__":
    main()
