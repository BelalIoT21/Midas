"""
tests/test_scalp_signal.py — unit tests for signals/scalp.py

Covers:
  - scan_scalp uses the most recently CLOSED candle (iloc[-1]), since
    fetch_candles() already excludes the forming bar.
  - Volume confirmation gates both the closed-candle and forming-candle paths.
  - scan_scalp_forming fires on a strong intra-bar move without waiting
    for the candle to close.
"""
import pandas as pd
import pytest

from signals.scalp import scan_scalp, scan_scalp_forming, ATR_PERIOD


def _flat_candles(n: int, price: float = 100.0, volume: float = 100.0) -> pd.DataFrame:
    """n quiet candles with tiny range, used as ATR/volume baseline."""
    idx = pd.date_range("2026-01-01", periods=n, freq="1min", tz="UTC")
    rows = []
    for i in range(n):
        rows.append({
            "open": price, "high": price + 0.05, "low": price - 0.05,
            "close": price, "volume": volume,
        })
    return pd.DataFrame(rows, index=idx)


def _append_candle(df: pd.DataFrame, o, h, l, c, v) -> pd.DataFrame:
    next_ts = df.index[-1] + pd.Timedelta(minutes=1)
    row = pd.DataFrame(
        [{"open": o, "high": h, "low": l, "close": c, "volume": v}],
        index=[next_ts],
    )
    return pd.concat([df, row])


def _uptrend_5m(n: int = 4) -> pd.DataFrame:
    idx = pd.date_range("2026-01-01", periods=n, freq="5min", tz="UTC")
    closes = [100.0 + i * 0.5 for i in range(n)]
    rows = [{"open": c, "high": c + 0.1, "low": c - 0.1, "close": c, "volume": 100.0} for c in closes]
    return pd.DataFrame(rows, index=idx)


class TestScanScalpClosedCandle:
    def test_fires_on_strong_confirmed_candle(self):
        df = _flat_candles(ATR_PERIOD + 5)
        # strong bullish candle with volume spike as the LAST row
        df = _append_candle(df, o=100.0, h=101.0, l=99.9, c=100.95, v=300.0)
        sig = scan_scalp(df, _uptrend_5m(), "XAU/USD")
        assert sig is not None
        assert sig.direction == "BUY"
        # must use the last row (index -1), not -2
        assert sig.signal_time == df.index[-1]
        assert sig.entry == 100.95

    def test_rejects_weak_volume(self):
        df = _flat_candles(ATR_PERIOD + 5)
        # strong body/ATR but volume is NOT above average -> should reject
        df = _append_candle(df, o=100.0, h=101.0, l=99.9, c=100.95, v=50.0)
        sig = scan_scalp(df, _uptrend_5m(), "XAU/USD")
        assert sig is None

    def test_rejects_weak_body(self):
        df = _flat_candles(ATR_PERIOD + 5)
        df = _append_candle(df, o=100.0, h=100.06, l=99.98, c=100.02, v=300.0)
        sig = scan_scalp(df, _uptrend_5m(), "XAU/USD")
        assert sig is None

    def test_rejects_against_5m_trend(self):
        df = _flat_candles(ATR_PERIOD + 5)
        df = _append_candle(df, o=100.0, h=101.0, l=99.9, c=100.95, v=300.0)
        downtrend_5m = _uptrend_5m()
        downtrend_5m["close"] = downtrend_5m["close"].iloc[::-1].values
        sig = scan_scalp(df, downtrend_5m, "XAU/USD")
        assert sig is None

    def test_sell_direction_and_sl(self):
        df = _flat_candles(ATR_PERIOD + 5)
        df = _append_candle(df, o=100.0, h=100.1, l=99.0, c=99.05, v=300.0)
        sig = scan_scalp(df, None, "XAU/USD")
        assert sig is not None
        assert sig.direction == "SELL"
        assert sig.sl > sig.entry  # SL above entry for a sell


class TestScanScalpForming:
    def test_fires_on_strong_intra_bar_move_with_volume(self):
        df = _flat_candles(ATR_PERIOD + 5)
        forming = {"open": 100.0, "high": 101.2, "low": 99.95, "close": 101.1, "volume": 400.0}
        sig = scan_scalp_forming(df, forming, _uptrend_5m(), "XAU/USD", bar_age_secs=20)
        assert sig is not None
        assert sig.direction == "BUY"
        assert sig.entry == 101.1

    def test_ignores_bar_too_early(self):
        df = _flat_candles(ATR_PERIOD + 5)
        forming = {"open": 100.0, "high": 101.2, "low": 99.95, "close": 101.1, "volume": 400.0}
        sig = scan_scalp_forming(df, forming, _uptrend_5m(), "XAU/USD", bar_age_secs=5)
        assert sig is None

    def test_rejects_weak_volume_even_with_strong_body(self):
        df = _flat_candles(ATR_PERIOD + 5)
        # body is well beyond the (stricter) forming threshold, but volume is only ~1x avg
        forming = {"open": 100.0, "high": 101.2, "low": 99.95, "close": 101.1, "volume": 110.0}
        sig = scan_scalp_forming(df, forming, _uptrend_5m(), "XAU/USD", bar_age_secs=20)
        assert sig is None

    def test_requires_bigger_body_than_closed_path(self):
        df = _flat_candles(ATR_PERIOD + 5)
        # ATR here is ~0.1: body=0.16 clears the closed-candle bar (1.5x ATR=0.15)
        # but not the stricter forming bar (1.8x ATR=0.18)
        forming = {"open": 100.0, "high": 100.17, "low": 99.98, "close": 100.16, "volume": 400.0}
        sig = scan_scalp_forming(df, forming, _uptrend_5m(), "XAU/USD", bar_age_secs=20)
        assert sig is None
