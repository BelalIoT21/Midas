"""Tests for the Claude analyst's pure parts — python -m pytest tests/test_claude.py"""
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from claude_ai import engine, sim, skills
from claude_ai.analyst import _extract_json


def _idea(**kw):
    base = {"instrument": "EUR_USD", "side": "BUY", "entry": 1.1000, "stop": 1.0980, "target": 1.1040,
            "setup": "breakout", "timeframe": "1H", "confidence": 3, "reason": "x"}
    return {**base, **kw}


def test_gate_pass_and_reanchor():
    ok, why, idea = engine.check_idea(_idea(), price=1.1002, atr_h1=0.0015, spread=0.0001, blocked=set())
    assert ok, why
    assert idea["entry"] == 1.1002 and abs(idea["rr"] - 0.0038 / 0.0022) < 1e-9


def test_gate_blocks():
    g = lambda **kw: engine.check_idea(_idea(**kw), 1.1000, 0.0015, 0.0001, min_rr=1.5, blocked={"XAU_USD"})
    assert not g(instrument="XAU_USD")[0]
    assert not g(stop=1.1010)[0]                       # stop above price on a long
    assert not g(target=1.1010)[0]                     # 0.5R
    assert not g(stop=1.09998)[0]                      # tighter than 3x spread
    assert not g(entry=1.1050)[0]                      # far from live price
    assert g(side="SELL", stop=1.1020, target=1.0960)[0]


def test_size_units():
    # 10,000 NAV, 0.5% = 50 at risk; 20-pip stop, USD quote, GBP home at 0.8 → 50/(0.0020*0.8)=31,250
    assert engine.size_units(10_000, 0.005, 0.0020, 0.8) == 31_250
    assert engine.size_units(100, 0.005, 5.0, 1.0, min_size=1) == 0.0


def test_market_hours():
    assert not engine.market_open(datetime(2026, 11, 28, 12, tzinfo=timezone.utc))   # Saturday
    assert engine.market_open(datetime(2026, 11, 24, 12, tzinfo=timezone.utc))       # Tuesday


def test_time_machine_symmetric_walk():
    rng = np.random.default_rng(1)
    n = 2000
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))
    open_ = np.r_[100, close[:-1]]
    df = pd.DataFrame({"open": open_, "close": close,
                       "high": np.maximum(open_, close) * 1.0003, "low": np.minimum(open_, close) * 0.9997})
    out = sim.time_machine(df, "BUY", 100, 99, 101, horizon_bars=288, replays=2000)
    assert out["ok"]
    b = out["bootstrap"]
    assert abs(b["target"] + b["stop"] + b["neither"] - 1) < 1e-9
    assert abs(b["target"] - b["stop"]) < 0.1          # 1R vs 1R on a random walk ≈ coin flip


def test_skills_loaded():
    assert "trader-timemachine" in skills.installed()
    assert "closes" in skills.method_text().lower() or "close" in skills.method_text().lower()


def test_extract_json():
    assert _extract_json('sure: {"ideas": [], "note": "quiet"} thanks')["note"] == "quiet"
