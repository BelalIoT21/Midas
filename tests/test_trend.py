"""Tests for mt4/trend_trader.py — python -m pytest tests/test_trend.py"""
from datetime import datetime, timezone

import numpy as np

from mt4 import trend_trader as tt


def test_signal_long_only():
    up = np.linspace(100, 150, 300)
    down = np.linspace(150, 100, 300)
    assert tt.compute_signal(up, "long")["signal"] == 1.0
    assert tt.compute_signal(down, "long")["signal"] == 0.0
    assert tt.compute_signal(down, "both")["signal"] == -1.0


def test_signal_needs_history():
    assert not tt.compute_signal(np.ones(100), "long")["ok"]


def test_vol_is_annualised():
    rng = np.random.default_rng(0)
    closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 400)))
    v = tt.compute_signal(closes, "long")["vol"]
    assert 0.10 < v < 0.22          # 1%/day ≈ 16%/yr


def test_due_monthly():
    tt.TREND_REBALANCE = "monthly"
    mon = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)      # Tuesday 15:00
    assert tt._due(mon, "2026-11")
    assert not tt._due(mon, "2026-12")
    assert not tt._due(datetime(2026, 12, 5, 15, tzinfo=timezone.utc), "2026-11")   # Saturday
    assert not tt._due(datetime(2026, 12, 1, 9, tzinfo=timezone.utc), "2026-11")    # before 14:00
