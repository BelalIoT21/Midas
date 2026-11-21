"""
signals/nowick.py — No-Wick Candle entry model (shared by live trader + backtest)

Rules (from the "No Wick Candle" strategy doc):
  • No-wick candle = bullish candle with NO bottom wick (open == low) or
    bearish candle with NO top wick (open == high). Price only moved one way
    after the open, leaving an imbalance price tends to come back and fill.
  • Only trade them WITH the trend:
      - internal trend = most recent Break Of Structure (BOS) on the
        timeframe being traded, using every small pivot, bodies only
      - external trend = same read on the 4H
      - aligned (internal == external)  → 1 BOS is enough
      - against the external            → need 2 BOS in a row on the internal
  • Mark the candle's flat side (its open). Price must come back and tap it
    within 9 candles (the fewer the better), then enter with the trend.
  • Pre-entry: when the no-wick sits low in the current leg (below the 0.5
    of a Gann box drawn over the leg, closes only) enter one Gann level
    earlier instead of waiting for the exact tap.
  • SL beyond the most recent structure before the no-wick (swing low for
    buys / swing high for sells) + a little breathing room. Dojis are never
    counted as structure.
  • TP = 1:1, pulled in to the nearest unbroken opposing structure if 1:1
    would have to break through it (TP must be easy to hit).
  • Avoid: conflicting no-wicks, very late trend (overextended), huge SLs.
  • Timeframes: 15m, 30m, 1h — a higher-TF no-wick takes priority.

Everything here is pure (no network), so backtest_nowick.py and the live
trader (mt4/nowick_trader.py) make the exact same decisions on the same bars.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

NY_TZ = ZoneInfo("America/New_York")

TF_MINUTES = {"15min": 15, "30min": 30, "1h": 60, "4h": 240}
TF_PRIORITY = ["1h", "30min", "15min"]          # highest first
GANN_LEVELS = [0.0, 0.25, 0.382, 0.5, 0.618, 0.75, 1.0]


@dataclass
class NowickParams:
    pivot_n: int = 2                 # zigzag sensitivity — as low as possible ("every pivot")
    tap_window: int = 9              # tap must happen within this many candles of the TF
    wick_tol_pips: float = 0.0       # 0 = genuinely no wick (matches the TradingView indicator)
    sl_buffer_pips: float = 1.0      # breathing room beyond structure
    min_sl_pips: float = 9.0         # below this the spread eats the edge (backtest 2024-26)
    max_sl_pips: float = 30.0        # "avoid super big stop loss"
    rr: float = 1.0                  # TP at 1:1
    tp_cap: bool = True              # pull TP in to unbroken opposing structure
    min_rr_after_cap: float = 0.6    # skip if capping leaves less than this
    preentry: bool = True
    conflict_lookback: int = 3       # opposite no-wick within N candles = conflicting, skip
    max_trend_bos: int = 4           # early trend beats late trend: skip once trend has this many BOS
    doji_body_frac: float = 0.1      # body < 10% of range = doji (never structure)
    sl_mode: str = "structure"       # "structure" or "prev_candle"
    use_sessions: bool = True
    manage: str = "both"             # opposite no-wick vs position: "both" (SL→BE in profit, TP→BE in
                                     # drawdown, as taught), "sl_only" (only SL→BE), "none"


@dataclass
class Setup:
    symbol: str
    tf: str
    direction: str          # "BUY" / "SELL"
    entry: float
    sl: float
    tp: float
    created: pd.Timestamp   # close time of the no-wick candle
    expires: pd.Timestamp   # tap deadline (tap_window candles of tf after creation)
    nowick_level: float
    preentry: bool = False
    note: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def risk(self) -> float:
        return abs(self.entry - self.sl)


# ── Helpers ────────────────────────────────────────────────────────────────────

def pip_size(symbol: str) -> float:
    return 0.01 if "JPY" in symbol.upper() else 0.0001


def price_decimals(symbol: str) -> int:
    return 3 if "JPY" in symbol.upper() else 5


def resample(df15: pd.DataFrame, tf: str) -> pd.DataFrame:
    """Resample 15m bars to tf. Index = candle OPEN time (OANDA convention)."""
    if tf == "15min":
        return df15
    rule = {"30min": "30min", "1h": "1h", "4h": "4h"}[tf]
    out = df15.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}
    ).dropna()
    return out


def in_session(ts: pd.Timestamp | datetime) -> bool:
    """Trade London, NY (after its open settles) and late Asia.
    Avoid: NY open (08:00-10:00 ET, the news/open burst), late NY
    (15:00-19:00 ET into the close) and the first 3h of Asia (19:00-22:00 ET).
    """
    ny = pd.Timestamp(ts).tz_convert(NY_TZ) if pd.Timestamp(ts).tzinfo else pd.Timestamp(ts).tz_localize("UTC").tz_convert(NY_TZ)
    if ny.weekday() == 5 or (ny.weekday() == 4 and ny.hour >= 15) or (ny.weekday() == 6 and ny.hour < 22):
        return False
    h = ny.hour + ny.minute / 60
    if 8 <= h < 10:
        return False
    if 15 <= h < 22:
        return False
    return True


def nowick_flags(df: pd.DataFrame, tol: float) -> tuple[np.ndarray, np.ndarray]:
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    eps = 1e-9
    bull = (c > o) & ((o - l) <= tol + eps)
    bear = (c < o) & ((h - o) <= tol + eps)
    return bull, bear


# ── Market structure ───────────────────────────────────────────────────────────

class Structure:
    """Body-based swing structure + BOS trend, computed causally per bar.

    Arrays (all aligned to df rows, value = state known at that bar's CLOSE):
      trend      +1 / -1 / 0 (direction of the most recent BOS)
      streak     consecutive BOS in that direction
      bos_count  BOS in the current trend direction since it last flipped
      sw_lo / sw_hi        wick price of the most recent confirmed swing low/high
      sw_lo_body / sw_hi_body  body level of the same swing
      sw_lo_idx / sw_hi_idx    row index of that swing
    plus pivot lists for TP-cap lookups.
    """

    def __init__(self, df: pd.DataFrame, n: int = 2, doji_frac: float = 0.1):
        o, h, l, c = (df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
        N = len(df)
        self.df = df
        self.n = n
        bh = np.maximum(o, c)
        bl = np.minimum(o, c)
        rng = h - l
        doji = (np.abs(c - o) < doji_frac * np.where(rng > 0, rng, 1e-12))
        self.doji = doji

        trend = np.zeros(N, dtype=int)
        streak = np.zeros(N, dtype=int)
        bos_count = np.zeros(N, dtype=int)
        sw_lo = np.full(N, np.nan); sw_hi = np.full(N, np.nan)
        sw_lo_b = np.full(N, np.nan); sw_hi_b = np.full(N, np.nan)
        sw_lo_i = np.full(N, -1); sw_hi_i = np.full(N, -1)

        piv_hi: list[tuple[int, float, float]] = []   # (idx, wick, body)
        piv_lo: list[tuple[int, float, float]] = []

        cur_trend = 0; cur_streak = 0; cur_bos = 0
        last_dir = 0
        hi_lvl = np.nan; hi_wick = np.nan; hi_idx = -1; hi_broken = True
        lo_lvl = np.nan; lo_wick = np.nan; lo_idx = -1; lo_broken = True

        for i in range(N):
            # confirm pivot at j = i - n (needs n bars on the right)
            j = i - n
            if j - n >= 0 and not doji[j]:
                left_h = bh[j - n:j]; right_h = bh[j + 1:i + 1]
                if bh[j] >= left_h.max() and bh[j] > right_h.max():
                    hi_lvl, hi_wick, hi_idx, hi_broken = bh[j], h[j], j, False
                    piv_hi.append((j, h[j], bh[j]))
                left_l = bl[j - n:j]; right_l = bl[j + 1:i + 1]
                if bl[j] <= left_l.min() and bl[j] < right_l.min():
                    lo_lvl, lo_wick, lo_idx, lo_broken = bl[j], l[j], j, False
                    piv_lo.append((j, l[j], bl[j]))

            # BOS on close through the active swing (bodies only)
            if not hi_broken and c[i] > hi_lvl:
                hi_broken = True
                if last_dir == 1:
                    cur_streak += 1
                else:
                    cur_streak = 1
                if cur_trend != 1:
                    cur_bos = 0
                cur_trend = 1; last_dir = 1; cur_bos += 1
            if not lo_broken and c[i] < lo_lvl:
                lo_broken = True
                if last_dir == -1:
                    cur_streak += 1
                else:
                    cur_streak = 1
                if cur_trend != -1:
                    cur_bos = 0
                cur_trend = -1; last_dir = -1; cur_bos += 1

            trend[i] = cur_trend; streak[i] = cur_streak; bos_count[i] = cur_bos
            sw_hi[i], sw_hi_b[i], sw_hi_i[i] = hi_wick, hi_lvl, hi_idx
            sw_lo[i], sw_lo_b[i], sw_lo_i[i] = lo_wick, lo_lvl, lo_idx

        self.trend, self.streak, self.bos_count = trend, streak, bos_count
        self.sw_hi, self.sw_lo = sw_hi, sw_lo
        self.sw_hi_body, self.sw_lo_body = sw_hi_b, sw_lo_b
        self.sw_hi_idx, self.sw_lo_idx = sw_hi_i, sw_lo_i
        self.piv_hi, self.piv_lo = piv_hi, piv_lo
        self.bh, self.bl = bh, bl


def external_trend_at(struct4h: Structure, df4h: pd.DataFrame, t_close: pd.Timestamp) -> int:
    """4H trend as of the last 4H candle that had CLOSED by t_close."""
    closes = df4h.index + pd.Timedelta(minutes=240)
    k = closes.searchsorted(t_close, side="right") - 1
    if k < 0:
        return 0
    return int(struct4h.trend[k])


# ── Setup builder ──────────────────────────────────────────────────────────────

def _confirmed_pivots_before(pivots, i: int, n: int):
    """Pivots whose confirmation bar (idx+n) is <= i."""
    return [p for p in pivots if p[0] + n <= i]


def build_setup(
    symbol: str,
    tf: str,
    df: pd.DataFrame,
    st: Structure,
    i: int,
    ext_trend: int,
    p: NowickParams,
    bull_flags: np.ndarray,
    bear_flags: np.ndarray,
) -> Optional[Setup]:
    """Return a Setup if candle i (just closed) on tf is a valid no-wick play."""
    pip = pip_size(symbol)
    is_bull = bool(bull_flags[i]); is_bear = bool(bear_flags[i])
    if not (is_bull or is_bear):
        return None
    d = 1 if is_bull else -1
    t_open = df.index[i]
    t_close = t_open + pd.Timedelta(minutes=TF_MINUTES[tf])

    if p.use_sessions and not in_session(t_close):
        return None

    # trend + alignment
    if st.trend[i] != d:
        return None
    need = 1 if ext_trend in (d, 0) else 2
    if st.streak[i] < need:
        return None
    if p.max_trend_bos and st.bos_count[i] > p.max_trend_bos:
        return None

    # conflicting no-wicks
    lo = max(0, i - p.conflict_lookback)
    opp = bear_flags if d == 1 else bull_flags
    if opp[lo:i + 1].any():
        return None

    o = float(df["open"].iloc[i])
    level = o                                     # the flat (no-wick) side
    buf = p.sl_buffer_pips * pip

    # stop loss
    if p.sl_mode == "prev_candle":
        k = i - 1
        while k >= 0 and st.doji[k]:
            k -= 1
        if k < 0:
            return None
        sl = (float(df["low"].iloc[k]) - buf) if d == 1 else (float(df["high"].iloc[k]) + buf)
    else:
        sw = st.sw_lo[i] if d == 1 else st.sw_hi[i]
        if np.isnan(sw):
            return None
        sl = (sw - buf) if d == 1 else (sw + buf)

    # pre-entry (Gann box over the current leg, closes/bodies only)
    entry = level
    pre = False
    if p.preentry:
        if d == 1 and st.sw_lo_idx[i] >= 0:
            leg_lo = st.sw_lo_body[i]
            leg_hi = st.bh[st.sw_lo_idx[i]:i + 1].max()
            span = leg_hi - leg_lo
            if span > 0:
                pos = (level - leg_lo) / span
                if pos < 0.5:
                    nxt = next((g for g in GANN_LEVELS if g > pos + 1e-9), None)
                    if nxt is not None and nxt < 1.0:
                        entry = leg_lo + nxt * span; pre = True
        elif d == -1 and st.sw_hi_idx[i] >= 0:
            leg_hi = st.sw_hi_body[i]
            leg_lo = st.bl[st.sw_hi_idx[i]:i + 1].min()
            span = leg_hi - leg_lo
            if span > 0:
                pos = (leg_hi - level) / span
                if pos < 0.5:
                    nxt = next((g for g in GANN_LEVELS if g > pos + 1e-9), None)
                    if nxt is not None and nxt < 1.0:
                        entry = leg_hi - nxt * span; pre = True
        # pre-entry must still be a pullback below the current close
        c = float(df["close"].iloc[i])
        if pre and ((d == 1 and entry >= c) or (d == -1 and entry <= c)):
            entry, pre = level, False

    risk = (entry - sl) * d
    if risk <= 0:
        return None
    if risk < p.min_sl_pips * pip or risk > p.max_sl_pips * pip:
        return None

    tp = entry + d * p.rr * risk
    note = ""
    if p.tp_cap:
        # nearest unbroken opposing structure between entry and TP
        piv = st.piv_hi if d == 1 else st.piv_lo
        cands = []
        closes = df["close"].to_numpy()
        for (pi, wick, body) in _confirmed_pivots_before(piv, i, st.n)[-30:]:
            if pi < i - 200:
                continue
            lvl = wick
            if d == 1 and entry < lvl < tp:
                if (closes[pi + 1:i + 1] > body).any():     # already broken
                    continue
                cands.append(lvl)
            if d == -1 and tp < lvl < entry:
                if (closes[pi + 1:i + 1] < body).any():
                    continue
                cands.append(lvl)
        if cands:
            cap = min(cands) if d == 1 else max(cands)
            cap -= d * 0.5 * pip
            if (cap - entry) * d < p.min_rr_after_cap * risk:
                return None
            tp = cap
            note = "TP capped at structure"

    return Setup(
        symbol=symbol, tf=tf, direction="BUY" if d == 1 else "SELL",
        entry=round(float(entry), price_decimals(symbol)), sl=round(float(sl), price_decimals(symbol)),
        tp=round(float(tp), price_decimals(symbol)),
        created=t_close,
        expires=t_close + pd.Timedelta(minutes=TF_MINUTES[tf] * p.tap_window),
        nowick_level=float(level), preentry=pre, note=note,
        meta={"internal_streak": int(st.streak[i]), "external": ext_trend,
              "trend_bos": int(st.bos_count[i])},
    )


def opposite_nowick_closed(df: pd.DataFrame, i: int, direction: str, tol: float) -> bool:
    """Trade management: did candle i close as a no-wick AGAINST the position?"""
    bull, bear = nowick_flags(df.iloc[i:i + 1], tol)
    return bool(bear[0]) if direction == "BUY" else bool(bull[0])
