"""
mt4/auto_tuner.py — daily self-tuning of per-symbol ORB buffer/trail params.

Runs once/day (scheduled from main.py, after the market's closed for the
day). For each symbol it does a bounded local search — one step up/down per
parameter from wherever it's currently live (mt4/tuned_params.py) — using
the real backtest engine (backtest_orb.py) replayed against real OANDA
history, then walk-forward validates any candidate that looks better:

  - FIT window:     the older part of the lookback (FIT_DAYS)
  - HOLDOUT window:  the most recent part (HOLDOUT_DAYS) — never used to
                      pick the candidate, only to check it

A candidate only goes live if it beats the CURRENT live params on BOTH
windows, by at least a minimum margin. This is exactly the check that would
have rejected every "great on paper, worse right now" combo found manually
sweeping XAU's trail on 2026-08-13 (checkpoint_pct=0.35/pullback_frac=1.00:
+9.11R over a full year, but -4.44R over the most recent 2 months — beats
the fit window, fails holdout). The search only ever moves one step/day per
parameter, so even a validated change ratchets in gradually instead of
jumping to whatever looks best today.

Every run's evidence (not just applied changes) is logged to the
tuning_log table so history is inspectable later even on a no-change day.
"""
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)
UTC = timezone.utc

FIT_DAYS     = 90   # older slice the search is allowed to fit against
HOLDOUT_DAYS = 21   # recent slice it's only ever checked against, never fit

# Per-symbol step size for each parameter — proportional to each symbol's
# own scale (a 0.5pt step means something very different on XAU vs US30).
_STEP = {
    "XAU/USD": {"buffer": 0.5, "checkpoint_pct": 0.05, "pullback_frac": 0.15},
    "NAS100":  {"buffer": 1.0, "checkpoint_pct": 0.05, "pullback_frac": 0.15},
    "US30":    {"buffer": 2.0, "checkpoint_pct": 0.05, "pullback_frac": 0.15},
}
_BOUNDS = {
    "buffer":         (0.5, 60.0),
    "checkpoint_pct": (0.10, 0.60),
    "pullback_frac":  (0.30, 2.50),
}

MIN_FIT_TRADES      = 15    # don't trust a comparison with less data than this
MIN_HOLDOUT_TRADES  = 5
MIN_FIT_MARGIN_R     = 0.5  # candidate must beat current by at least this much net R...
MIN_HOLDOUT_MARGIN_R = 1.0  # ...on both windows, not just be marginally ahead

_DB = None


def _db_path():
    global _DB
    if _DB is None:
        from config import DATA_DIR
        _DB = DATA_DIR / "signals.db"
    return _DB


def _init_db() -> None:
    with sqlite3.connect(_db_path()) as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS tuning_log (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                run_time      REAL    NOT NULL,
                symbol        TEXT    NOT NULL,
                applied       INTEGER NOT NULL,
                current_params   TEXT,
                candidate_params TEXT,
                current_fit_r     REAL,
                candidate_fit_r   REAL,
                current_holdout_r   REAL,
                candidate_holdout_r REAL,
                fit_n     INTEGER,
                holdout_n INTEGER,
                note      TEXT
            )
        """)


def _log_tune(symbol, applied, current, candidate, cur_res, cand_res, note) -> None:
    import json
    with sqlite3.connect(_db_path()) as c:
        c.execute(
            """INSERT INTO tuning_log (
                run_time, symbol, applied, current_params, candidate_params,
                current_fit_r, candidate_fit_r, current_holdout_r, candidate_holdout_r,
                fit_n, holdout_n, note
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                time.time(), symbol, int(applied), json.dumps(current), json.dumps(candidate),
                cur_res["fit_r"], cand_res["fit_r"], cur_res["holdout_r"], cand_res["holdout_r"],
                cur_res["fit_n"], cur_res["holdout_n"], note,
            ),
        )


def _fmt_params(p: dict) -> str:
    return f"buffer={p['buffer']:g} chk={p['checkpoint_pct']:.2f} pbk={p['pullback_frac']:.2f}"


def _candidates(symbol: str, current: dict) -> list[dict]:
    steps = _STEP[symbol]
    cands = [dict(current)]
    for param in ("buffer", "checkpoint_pct", "pullback_frac"):
        lo, hi = _BOUNDS[param]
        for sign in (-1, 1):
            val = round(max(lo, min(hi, current[param] + sign * steps[param])), 4)
            if val == current[param]:
                continue
            c = dict(current)
            c[param] = val
            cands.append(c)
    return cands


def _net_r(trades) -> float:
    return sum(t.pnl_r for t in trades)


def _split_by_day(trades, holdout_cutoff: str):
    fit     = [t for t in trades if t.day < holdout_cutoff]
    holdout = [t for t in trades if t.day >= holdout_cutoff]
    return fit, holdout


def _tune_symbol(bo, symbol: str, df_1m, df_s5, df_daily, holdout_cutoff: str) -> str:
    """Evaluate one symbol's candidates and return a one-line summary of the
    outcome (applied change, or why not) — always, not just on a change, so
    the caller can report every symbol's finding at the end of the run."""
    from mt4 import tuned_params

    current = tuned_params.get(symbol)

    evaluated: dict[tuple, dict] = {}
    for cand in _candidates(symbol, current):
        key = tuple(sorted((k, cand[k]) for k in ("buffer", "checkpoint_pct", "pullback_frac")))
        trades = bo._run_symbol(
            symbol, df_1m, df_s5,
            buffer=cand["buffer"], checkpoint_pct=cand["checkpoint_pct"],
            breakeven_pct=current["breakeven_pct"], pullback_frac=cand["pullback_frac"],
            charge_spread=True, df_daily=df_daily,
        )
        fit, holdout = _split_by_day(trades, holdout_cutoff)
        evaluated[key] = {
            "params": cand, "fit_r": _net_r(fit), "fit_n": len(fit),
            "holdout_r": _net_r(holdout), "holdout_n": len(holdout),
        }

    cur_key = tuple(sorted((k, current[k]) for k in ("buffer", "checkpoint_pct", "pullback_frac")))
    cur_res = evaluated[cur_key]

    if cur_res["fit_n"] < MIN_FIT_TRADES or cur_res["holdout_n"] < MIN_HOLDOUT_TRADES:
        note = f"insufficient data (fit_n={cur_res['fit_n']}, holdout_n={cur_res['holdout_n']})"
        logger.info(f"[auto_tuner] {symbol}: {note}, skipping")
        _log_tune(symbol, False, current, current, cur_res, cur_res, note)
        return f"{symbol}: no change — {note}"

    best_key = max(evaluated, key=lambda k: evaluated[k]["fit_r"])
    best = evaluated[best_key]

    if best_key == cur_key:
        note = "current params already best on fit window"
        logger.info(f"[auto_tuner] {symbol}: {note}")
        _log_tune(symbol, False, current, current, cur_res, cur_res, note)
        return (
            f"{symbol}: no change — current {_fmt_params(current)} already best "
            f"(fit {cur_res['fit_r']:+.2f}R/{cur_res['fit_n']}, holdout {cur_res['holdout_r']:+.2f}R/{cur_res['holdout_n']})"
        )

    beats_fit     = best["fit_r"]     >= cur_res["fit_r"]     + MIN_FIT_MARGIN_R
    beats_holdout = best["holdout_r"] >= cur_res["holdout_r"] + MIN_HOLDOUT_MARGIN_R

    if not (beats_fit and beats_holdout):
        note = (
            f"best fit candidate didn't clear walk-forward gate "
            f"(fit {cur_res['fit_r']:+.2f}R->{best['fit_r']:+.2f}R, "
            f"holdout {cur_res['holdout_r']:+.2f}R->{best['holdout_r']:+.2f}R)"
        )
        logger.info(f"[auto_tuner] {symbol}: {note}")
        _log_tune(symbol, False, current, best["params"], cur_res, best, note)
        return (
            f"{symbol}: no change — best candidate {_fmt_params(best['params'])} {note}"
        )

    tuned_params.update(
        symbol,
        buffer=best["params"]["buffer"],
        checkpoint_pct=best["params"]["checkpoint_pct"],
        pullback_frac=best["params"]["pullback_frac"],
    )
    note = "applied - cleared walk-forward gate on both fit and holdout"
    _log_tune(symbol, True, current, best["params"], cur_res, best, note)
    logger.info(f"[auto_tuner] {symbol}: applied {best['params']}")
    return (
        f"{symbol}: ADJUSTED — {_fmt_params(current)} → {_fmt_params(best['params'])}\n"
        f"    Fit: {cur_res['fit_r']:+.2f}R -> {best['fit_r']:+.2f}R  ({cur_res['fit_n']} trades)  "
        f"Holdout: {cur_res['holdout_r']:+.2f}R -> {best['holdout_r']:+.2f}R  ({cur_res['holdout_n']} trades)"
    )


def run_daily_tuning(notify_fn=None) -> None:
    """Entry point — call once/day from main.py's scheduler. Sends one
    consolidated Telegram message only when there's something to report
    (an applied change or a run failure) — a plain "no change" day for every
    symbol stays silent, since the market's shut on weekends anyway and
    there's nothing new for the tuner to have evaluated."""
    import os
    import backtest_orb as bo
    from data.oanda_candles import fetch_historical_range
    from mt4.scalp_trader import SYMBOLS

    notify_fn = notify_fn or (lambda msg: None)

    if datetime.now(UTC).weekday() >= 5:  # Saturday=5, Sunday=6
        logger.info("[auto_tuner] weekend, skipping run")
        return

    _init_db()

    api_key  = os.getenv("OANDA_API_KEY", "")
    env_flag = "live" if os.getenv("OANDA_PRACTICE", "true").lower() == "false" else "practice"
    if not api_key:
        # No global env key — most deployments run entirely on a per-user
        # account linked via /connect (db.store.oanda_accounts), which never
        # touches OANDA_API_KEY. Fall back to whichever linked account's
        # stored credentials we can find rather than skipping the run.
        from db.store import get_oanda_accounts
        accounts = [a for a in get_oanda_accounts() if a.get("password")]
        if accounts:
            api_key  = accounts[0]["password"]
            env_flag = accounts[0]["server"] or env_flag
    if not api_key:
        logger.warning("[auto_tuner] no OANDA_API_KEY set and no linked account found, skipping today's run")
        notify_fn("\U0001f527 Auto-tuner — skipped today (no OANDA_API_KEY set)")
        return

    end_dt   = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start_dt = end_dt - timedelta(days=FIT_DAYS + HOLDOUT_DAYS)
    daily_start = start_dt - timedelta(days=7)  # margin so day 1 has a prior daily candle
    holdout_cutoff = (end_dt - timedelta(days=HOLDOUT_DAYS)).strftime("%Y-%m-%d")
    cache_dir = Path(bo.__file__).parent / "data" / "cache" / "backtest_range"
    cache_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"[auto_tuner] run starting: fit={start_dt.date()}..{holdout_cutoff}, holdout={holdout_cutoff}..{end_dt.date()}")

    summaries = []
    for sym_cfg in SYMBOLS:
        symbol = sym_cfg["symbol"]
        try:
            df_1m = fetch_historical_range("1min", start_dt, end_dt, symbol, api_key, env_flag)
            df_s5 = bo._build_s5_data(symbol, start_dt, end_dt, api_key, env_flag, cache_dir)
            df_daily = fetch_historical_range("1day", daily_start, end_dt, symbol, api_key, env_flag)
            summaries.append(_tune_symbol(bo, symbol, df_1m, df_s5, df_daily, holdout_cutoff))
        except Exception as e:
            logger.exception(f"[auto_tuner] {symbol}: run failed: {e!r}")
            summaries.append(f"{symbol}: run FAILED — {e!r}")

    if any("ADJUSTED" in s or "FAILED" in s for s in summaries):
        notify_fn("\U0001f527 Auto-tuner — daily findings\n" + "\n".join(summaries))
    else:
        logger.info("[auto_tuner] no changes today, not notifying")
    logger.info("[auto_tuner] run complete")
