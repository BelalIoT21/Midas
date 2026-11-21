"""
backtest_nowick.py — backtest the No-Wick candle strategy on OANDA forex data.

Signals come from signals/nowick.py (same code the live trader uses).
Setups are built on 15m / 30m / 1h candles (higher TF wins), external trend
from the 4H. Fills and exits are replayed on 5m bars when available (15m
otherwise), conservatively: SL wins any bar where SL and TP are both
touched, and TP is never credited on the fill bar itself.

Usage:
  python backtest_nowick.py --days 365                 # fetch from OANDA (needs OANDA_API_KEY)
  python backtest_nowick.py --cache-only               # use data/cache/*.parquet only
  python backtest_nowick.py --symbols EUR/USD GBP/USD --start 2025-01-01 --end 2026-05-29
  python backtest_nowick.py --cache-only --sweep       # quick parameter sweep
"""
from __future__ import annotations

import argparse
import itertools
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from signals.nowick import (
    NowickParams, Structure, TF_MINUTES, TF_PRIORITY, build_setup, external_trend_at,
    in_session, nowick_flags, pip_size, resample,
)

CACHE = Path(__file__).parent / "data" / "cache"
NY = "America/New_York"

DEFAULT_SYMBOLS = ["EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "GBP/JPY", "AUD/JPY"]

# Typical OANDA round-trip spread in pips (charged on every trade)
SPREAD_PIPS = {
    "EUR/USD": 1.2, "GBP/USD": 1.8, "USD/JPY": 1.4, "AUD/USD": 1.4,
    "GBP/JPY": 3.0, "AUD/JPY": 2.0, "USD/CAD": 2.0, "NZD/USD": 1.8,
    "EUR/JPY": 2.0, "USD/CHF": 1.8,
}


# ── Data ───────────────────────────────────────────────────────────────────────

def _cache_name(symbol: str, interval: str) -> Path:
    return CACHE / f"{symbol.replace('/', '').replace('_', '')}_{interval}.parquet"


def load(symbol: str, interval: str, start, end, cache_only: bool) -> pd.DataFrame | None:
    if cache_only:
        f = _cache_name(symbol, interval)
        if not f.exists():
            return None
        df = pd.read_parquet(f)
    else:
        from config import OANDA_API_KEY, OANDA_PRACTICE
        from data.oanda_candles import cached_historical
        df = cached_historical(interval, start, end, symbol, OANDA_API_KEY,
                               "practice" if OANDA_PRACTICE else "live")
    df = df[["open", "high", "low", "close"]].astype(float)
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    return df[(df.index >= pd.Timestamp(start)) & (df.index <= pd.Timestamp(end))]


# ── Simulation ─────────────────────────────────────────────────────────────────

def _friday_cutoff(ts: pd.Timestamp) -> pd.Timestamp:
    ny = ts.tz_convert(NY)
    days = (4 - ny.weekday()) % 7
    cut = (ny + pd.Timedelta(days=days)).normalize() + pd.Timedelta(hours=16)
    if cut <= ny:
        cut += pd.Timedelta(days=7)
    return cut.tz_convert("UTC")


def simulate_symbol(symbol: str, df15: pd.DataFrame, dfx: pd.DataFrame, p: NowickParams,
                    exec_minutes: int) -> list[dict]:
    pip = pip_size(symbol)
    tol = p.wick_tol_pips * pip
    spread = SPREAD_PIPS.get(symbol, 2.0) * pip

    frames = {tf: resample(df15, tf) for tf in ("15min", "30min", "1h", "4h")}
    structs = {tf: Structure(frames[tf], p.pivot_n, p.doji_body_frac) for tf in frames}
    flags = {tf: nowick_flags(frames[tf], tol) for tf in frames}

    # all candidate setups
    setups = []
    for tf in TF_PRIORITY:
        df = frames[tf]; st = structs[tf]; bull, bear = flags[tf]
        idx = np.nonzero(bull | bear)[0]
        for i in idx:
            t_close = df.index[i] + pd.Timedelta(minutes=TF_MINUTES[tf])
            ext = external_trend_at(structs["4h"], frames["4h"], t_close)
            s = build_setup(symbol, tf, df, st, int(i), ext, p, bull, bear)
            if s:
                setups.append(s)
    pri = {tf: k for k, tf in enumerate(reversed(TF_PRIORITY))}   # 15m=0 .. 1h=2
    setups.sort(key=lambda s: (s.created, -pri[s.tf]))

    x_open = dfx.index
    xo, xh, xl, xc = (dfx[k].to_numpy() for k in ("open", "high", "low", "close"))
    trades = []
    busy_until = pd.Timestamp.min.tz_localize("UTC")
    k = 0
    while k < len(setups):
        s = setups[k]
        if s.created < busy_until:
            k += 1; continue
        # a same-time higher-TF setup has priority (already sorted first) — skip the rest at that time
        d = 1 if s.direction == "BUY" else -1
        # replacement: a later setup of >= priority created before we fill
        nxt = next((j for j in range(k + 1, len(setups))
                    if setups[j].created > s.created and pri[setups[j].tf] >= pri[s.tf]), None)
        deadline = s.expires
        if nxt is not None:
            deadline = min(deadline, setups[nxt].created)

        # fill search
        a = x_open.searchsorted(s.created, side="left")
        b = x_open.searchsorted(deadline, side="left")
        fill_j = None
        for j in range(a, b):
            if p.use_sessions and not in_session(x_open[j]):
                break
            if (d == 1 and xl[j] <= s.entry) or (d == -1 and xh[j] >= s.entry):
                fill_j = j
                break
        if fill_j is None:
            k = nxt if (nxt is not None and setups[nxt].created < s.expires) else k + 1
            continue

        entry, sl, tp = s.entry, s.sl, s.tp
        risk = s.risk
        fill_t = x_open[fill_j]
        cutoff = _friday_cutoff(fill_t)

        # management events: opposite no-wick closes on the setup TF after fill
        tf_df = frames[s.tf]; bull, bear = flags[s.tf]
        opp = bear if d == 1 else bull
        tf_close_times = tf_df.index + pd.Timedelta(minutes=TF_MINUTES[s.tf])
        mgmt = {}
        m0 = tf_close_times.searchsorted(fill_t + pd.Timedelta(minutes=exec_minutes), side="left")
        for m in range(m0, min(m0 + 400, len(tf_df))):
            if opp[m]:
                mgmt[tf_close_times[m]] = float(tf_df["close"].iloc[m])

        exit_px = None; reason = ""; managed = ""
        j = fill_j
        # fill bar: only the stop can be hit after entry
        if (d == 1 and xl[j] <= sl) or (d == -1 and xh[j] >= sl):
            exit_px, reason = sl, "SL"
        j += 1
        mgmt_times = sorted(mgmt)
        mi = 0
        while exit_px is None and j < len(dfx):
            t = x_open[j]
            while mi < len(mgmt_times) and mgmt_times[mi] <= t:
                cpx = mgmt[mgmt_times[mi]]
                if p.manage != "none":
                    if (cpx - entry) * d > 0:
                        sl = entry; managed = "SL→BE"
                    elif p.manage == "both":
                        tp = entry; managed = "TP→BE"
                mi += 1
            if t >= cutoff:
                exit_px, reason = xo[j], "Friday close"
                break
            hit_sl = (d == 1 and xl[j] <= sl) or (d == -1 and xh[j] >= sl)
            hit_tp = (d == 1 and xh[j] >= tp) or (d == -1 and xl[j] <= tp)
            if hit_sl:
                exit_px, reason = sl, ("BE" if sl == entry else "SL")
            elif hit_tp:
                exit_px, reason = tp, ("BE" if tp == entry else "TP")
            j += 1
        if exit_px is None:
            break
        exit_t = x_open[min(j, len(dfx) - 1)]
        r = ((exit_px - entry) * d - spread) / risk
        trades.append({
            "symbol": symbol, "tf": s.tf, "dir": s.direction, "created": s.created,
            "fill": fill_t, "exit": exit_t, "entry": entry, "sl": s.sl, "tp": s.tp,
            "exit_px": exit_px, "reason": reason, "managed": managed, "R": r,
            "pre": s.preentry, "capped": bool(s.note), "risk_pips": risk / pip,
        })
        busy_until = exit_t
        k += 1
    return trades


# ── Reporting ──────────────────────────────────────────────────────────────────

def summarize(trades: pd.DataFrame, label: str = "") -> dict:
    if trades.empty:
        return {"label": label, "n": 0}
    r = trades["R"].to_numpy()
    wins = (r > 0.05).sum(); losses = (r < -0.05).sum()
    gp = r[r > 0].sum(); gl = -r[r < 0].sum()
    eq = np.cumsum(r); dd = (np.maximum.accumulate(np.concatenate([[0], eq]))[1:] - eq).max()
    return {
        "label": label, "n": len(r), "wins": int(wins), "losses": int(losses),
        "be": int(len(r) - wins - losses),
        "wr": wins / max(1, wins + losses) * 100,
        "netR": r.sum(), "avgR": r.mean(), "pf": gp / gl if gl else float("inf"),
        "maxDD_R": dd,
    }


def fmt(s: dict) -> str:
    if not s.get("n"):
        return f"{s['label']:<14} no trades"
    return (f"{s['label']:<14} n={s['n']:>4}  W/L/BE={s['wins']}/{s['losses']}/{s['be']}  "
            f"WR={s['wr']:5.1f}%  netR={s['netR']:+7.2f}  avgR={s['avgR']:+.3f}  "
            f"PF={s['pf']:.2f}  maxDD={s['maxDD_R']:.1f}R")


def run(symbols, start, end, p: NowickParams, cache_only: bool, verbose=True) -> pd.DataFrame:
    all_tr = []
    for sym in symbols:
        df15 = load(sym, "15min", start, end, cache_only)
        if df15 is None or df15.empty:
            if verbose:
                print(f"  {sym}: no 15m data — skipped")
            continue
        dfx = load(sym, "5min", start, end, cache_only)
        exec_min = 5
        if dfx is None or dfx.empty or dfx.index.min() > df15.index.min() + pd.Timedelta(days=7):
            dfx, exec_min = df15, 15
        all_tr += simulate_symbol(sym, df15, dfx, p, exec_min)
    return pd.DataFrame(all_tr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=DEFAULT_SYMBOLS)
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--cache-only", action="store_true")
    ap.add_argument("--sweep", action="store_true")
    ap.add_argument("--csv", help="write trades to this csv")
    ap.add_argument("--sl-mode", choices=["structure", "prev_candle"])
    ap.add_argument("--no-preentry", action="store_true")
    ap.add_argument("--no-sessions", action="store_true")
    args = ap.parse_args()

    end = pd.Timestamp(args.end, tz="UTC") if args.end else pd.Timestamp.now(tz="UTC").floor("min")
    start = pd.Timestamp(args.start, tz="UTC") if args.start else end - pd.Timedelta(days=args.days)
    p = NowickParams()
    if args.sl_mode:
        p.sl_mode = args.sl_mode
    if args.no_preentry:
        p.preentry = False
    if args.no_sessions:
        p.use_sessions = False

    print(f"No-Wick backtest {start.date()} → {end.date()}  symbols={args.symbols}")
    if args.sweep:
        grid = {
            "preentry": [True, False],
            "sl_mode": ["structure", "prev_candle"],
            "min_sl_pips": [3.0, 6.0, 9.0],
            "manage": ["both", "sl_only", "none"],
            "max_trend_bos": [2, 0],
        }
        rows = []
        for combo in itertools.product(*grid.values()):
            q = replace(p, **dict(zip(grid.keys(), combo)))
            tr = run(args.symbols, start, end, q, args.cache_only, verbose=False)
            s = summarize(tr, str(combo)); rows.append(s); print(fmt(s))
        best = max((r for r in rows if r.get("n")), key=lambda r: r["netR"] / max(1, r["maxDD_R"]))
        print("\nBest by netR/maxDD:", fmt(best))
        return

    tr = run(args.symbols, start, end, p, args.cache_only)
    if tr.empty:
        print("No trades."); return
    print(fmt(summarize(tr, "ALL")))
    for sym, g in tr.groupby("symbol"):
        print(fmt(summarize(g, sym)))
    for tf, g in tr.groupby("tf"):
        print(fmt(summarize(g, f"tf {tf}")))
    for flag, g in tr.groupby("pre"):
        print(fmt(summarize(g, f"pre-entry={flag}")))
    print("exit reasons:", tr["reason"].value_counts().to_dict())
    print("managed:", tr["managed"].value_counts().to_dict())
    span_days = (end - start).days or 1
    print(f"trades/week ≈ {len(tr) / span_days * 7:.1f}   avg SL ≈ {tr['risk_pips'].mean():.1f} pips")
    if args.csv:
        tr.to_csv(args.csv, index=False); print("wrote", args.csv)


if __name__ == "__main__":
    main()
