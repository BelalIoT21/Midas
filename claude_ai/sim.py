"""
claude_ai/sim.py — the Time Machine, OANDA edition.

Same idea as trader-timemachine: before you risk anything, replay the plan
thousands of times from the instrument's own recent bars and count how often
the target comes first, the stop comes first, or neither by the horizon.

Two answers:
  * bootstrap: N synthetic paths built by resampling real 5-minute bars
    (each bar's move and its high/low wick relative to its open), with the
    sample's drift removed so a two-week trend doesn't masquerade as edge;
  * history: the same entry/stop/target distances replayed from every past
    bar in the sample (what actually happened the last ~2 weeks).

When the stop and the target are both inside one bar, it counts as the stop
(pessimistic, like the original).
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _bars(df: pd.DataFrame) -> np.ndarray:
    o = df["open"].to_numpy(float)
    return np.column_stack([
        np.log(df["close"].to_numpy(float) / o),   # body
        np.log(df["high"].to_numpy(float) / o),    # up-wick from open
        np.log(df["low"].to_numpy(float) / o),     # down-wick from open
    ])


def _walk(rel_paths: np.ndarray, side: int, stop_d: float, tgt_d: float) -> np.ndarray:
    """rel_paths: (n, h, 3) of [close, high, low] as log-distance from entry.
    Returns outcome per path: +1 target first, -1 stop first, 0 neither."""
    if side > 0:
        hit_t = rel_paths[:, :, 1] >= tgt_d
        hit_s = rel_paths[:, :, 2] <= -stop_d
    else:
        hit_t = rel_paths[:, :, 2] <= -tgt_d
        hit_s = rel_paths[:, :, 1] >= stop_d
    h = rel_paths.shape[1]
    first_t = np.where(hit_t.any(1), hit_t.argmax(1), h)
    first_s = np.where(hit_s.any(1), hit_s.argmax(1), h)
    out = np.zeros(len(rel_paths), dtype=int)
    out[first_t < first_s] = 1
    out[(first_s <= first_t) & (first_s < h)] = -1
    return out


def _paths_from_bars(bars: np.ndarray, idx: np.ndarray) -> np.ndarray:
    """idx (n, h) of bar indices → (n, h, 3) close/high/low relative to entry."""
    b = bars[idx]                                   # (n, h, 3)
    opens = np.concatenate([np.zeros((len(idx), 1)), np.cumsum(b[:, :-1, 0], axis=1)], axis=1)
    return np.stack([opens + b[:, :, 0], opens + b[:, :, 1], opens + b[:, :, 2]], axis=2)


def time_machine(df_m5: pd.DataFrame, side: str, entry: float, stop: float, target: float,
                 horizon_bars: int = 288, replays: int = 5000, seed: int = 19) -> dict:
    s = 1 if side.upper() in ("BUY", "LONG") else -1
    stop_d = abs(np.log(stop / entry))
    tgt_d = abs(np.log(target / entry))
    r_mult = tgt_d / stop_d if stop_d else 0.0
    bars = _bars(df_m5.dropna())
    n = len(bars)
    if n < 200 or stop_d == 0:
        return {"ok": False, "why": "not enough 5-minute history"}
    h = min(horizon_bars, n // 2)

    # Bootstrap is drift-neutral (the sample's average move is taken out), so it
    # answers "with this volatility alone"; the history replay keeps the real drift.
    rng = np.random.default_rng(seed)
    neutral = bars - bars[:, :1].mean()
    boot = _walk(_paths_from_bars(neutral, rng.integers(0, n, size=(replays, h))), s, stop_d, tgt_d)

    starts = np.arange(0, n - h)
    hist = _walk(_paths_from_bars(bars, starts[:, None] + np.arange(h)[None, :]), s, stop_d, tgt_d)

    def _stats(o: np.ndarray) -> dict:
        pt, ps, pn = (o == 1).mean(), (o == -1).mean(), (o == 0).mean()
        return {"target": float(pt), "stop": float(ps), "neither": float(pn),
                "exp_r": float(pt * r_mult - ps)}          # 'neither' counted as 0R

    b, hs = _stats(boot), _stats(hist)
    exp = (b["exp_r"] + hs["exp_r"]) / 2
    if exp >= 0.15:
        verdict = "edge"
    elif exp > -0.05:
        verdict = "coin flip"
    else:
        verdict = "against you"
    return {"ok": True, "r_multiple": r_mult, "horizon_hours": h * 5 / 60,
            "bootstrap": b, "history": hs, "history_n": int(len(hist)),
            "exp_r": exp, "verdict": verdict}
