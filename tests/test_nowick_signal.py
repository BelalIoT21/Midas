"""Unit tests for signals/nowick.py — run with: python -m pytest tests/test_nowick_signal.py"""
import numpy as np
import pandas as pd

from signals.nowick import (
    NowickParams, Structure, build_setup, in_session, nowick_flags, pip_size, price_decimals,
)


def _df(rows, start="2025-03-04 08:00", freq="15min"):
    idx = pd.date_range(start, periods=len(rows), freq=freq, tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def test_nowick_flags():
    df = _df([
        (1.1000, 1.1010, 1.1000, 1.1008),   # bullish, no bottom wick  → bull
        (1.1008, 1.1008, 1.0995, 1.0998),   # bearish, no top wick     → bear
        (1.1000, 1.1010, 1.0990, 1.1005),   # wicks both sides         → none
        (1.1005, 1.1005, 1.1000, 1.1005),   # doji, flat               → none
    ])
    bull, bear = nowick_flags(df, 0.0)
    assert list(bull) == [True, False, False, False]
    assert list(bear) == [False, True, False, False]


def test_pip_and_decimals():
    assert pip_size("USD/JPY") == 0.01 and pip_size("EUR/USD") == 0.0001
    assert price_decimals("GBP/JPY") == 3 and price_decimals("AUD/USD") == 5


def _uptrend(n_legs=3, base=1.1000, step=0.0020):
    """Zig-zag up: higher highs and higher lows, ending with a fresh push."""
    rows, p = [], base
    for _ in range(n_legs):
        for _ in range(4):        # up leg
            rows.append((p, p + 0.0006, p - 0.0001, p + 0.0005)); p += 0.0005
        for _ in range(3):        # pullback
            rows.append((p, p + 0.0001, p - 0.0005, p - 0.0003)); p -= 0.0003
    for _ in range(5):            # breakout leg
        rows.append((p, p + 0.0006, p - 0.0001, p + 0.0005)); p += 0.0005
    return rows


def test_structure_reads_uptrend():
    df = _df(_uptrend())
    st = Structure(df, n=2)
    assert st.trend[-1] == 1
    assert st.streak[-1] >= 1
    assert not np.isnan(st.sw_lo[-1])


def test_bullish_setup_in_uptrend():
    rows = _uptrend()
    last_close = rows[-1][3]
    # bullish no-wick candle at the end
    rows.append((last_close, last_close + 0.0008, last_close, last_close + 0.0007))
    df = _df(rows, start="2025-03-04 03:00")          # London morning, in session
    st = Structure(df, n=2)
    bull, bear = nowick_flags(df, 0.0)
    p = NowickParams(min_sl_pips=1, max_sl_pips=200, preentry=False, tp_cap=False, max_trend_bos=0)
    s = build_setup("EUR/USD", "15min", df, st, len(df) - 1, ext_trend=1, p=p,
                    bull_flags=bull, bear_flags=bear)
    assert s is not None and s.direction == "BUY"
    assert abs(s.entry - last_close) < 1e-9          # limit at the flat bottom (the open)
    assert s.sl < s.entry < s.tp
    assert abs((s.tp - s.entry) - (s.entry - s.sl)) < 1e-5   # 1:1


def test_counter_external_needs_two_bos():
    rows = _uptrend(n_legs=1)
    last_close = rows[-1][3]
    rows.append((last_close, last_close + 0.0008, last_close, last_close + 0.0007))
    df = _df(rows, start="2025-03-04 03:00")
    st = Structure(df, n=2)
    bull, bear = nowick_flags(df, 0.0)
    p = NowickParams(min_sl_pips=1, max_sl_pips=200, preentry=False, tp_cap=False, max_trend_bos=0)
    i = len(df) - 1
    if st.streak[i] < 2:
        assert build_setup("EUR/USD", "15min", df, st, i, -1, p, bull, bear) is None


def test_sessions():
    assert in_session(pd.Timestamp("2025-03-04 08:00", tz="UTC"))       # London (03:00 ET)
    assert not in_session(pd.Timestamp("2025-03-04 13:30", tz="UTC"))   # NY open (08:30 ET)
    assert not in_session(pd.Timestamp("2025-03-04 21:00", tz="UTC"))   # late NY (16:00 ET)
    assert not in_session(pd.Timestamp("2025-03-08 12:00", tz="UTC"))   # Saturday
